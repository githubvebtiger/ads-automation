"""Локальная БД (SQLite) — источник правды по аккаунтам и их состоянию.

Зачем: прямая запись в Google Sheets медленная и с лимитами. Таблица остаётся
местом ВВОДА (люди заносят аккаунты и пометки замен), а вся работа системы идёт
по этой базе — мгновенно и надёжно для 24/7.

Поля accounts:
    name        — уникальное имя профиля (vk-<phone>), первичный ключ
    vk_login, vk_password, proxy — данные для входа (приходят из таблицы)
    cloud_id, profile_id         — идентификаторы профиля (заполняет система)
    status      — последний результат входа/действия
    action      — команда из таблицы: create | delete | replace | '' (пусто)
    sheet       — вкладка-источник (сотрудник)
    updated_at  — ISO-время последнего изменения

Все функции принимают соединение `conn` — это делает их тестируемыми на временной
БД (или :memory:) без побочных эффектов. Поле updated_at можно задавать явно (`now`)
для детерминированных тестов.
"""

import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core import cookie_convert   # единая нормализация логина (_login_key); модуль без зависимостей
from core.paths import ROOT

DB_PATH = Path(os.environ.get("VK_DB_PATH", ROOT / "data" / "ads.db"))

# Поля, которые приходят из таблицы (ввод). Системные (cloud_id/profile_id/status)
# при upsert НЕ затираются — ими управляет сама система.
INPUT_FIELDS = ("vk_login", "vk_password", "proxy", "action", "sheet")

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    name         TEXT PRIMARY KEY,
    vk_login     TEXT,
    vk_password  TEXT,
    vk_id        TEXT,   -- id страницы VK (вписывает выдающий; в копировании идёт последним)
    proxy        TEXT,
    folder       TEXT,   -- желаемая облачная папка (куда класть профиль при создании)
    folder_guess INTEGER DEFAULT 0,  -- 1 = папка угадана по пачке (средняя цифра B), проверить
    cloud_id     TEXT,
    profile_id   TEXT,
    status       TEXT,
    action       TEXT,
    sheet        TEXT,
    request      TEXT,   -- заявка на замену: 'requested' или NULL
    requested_by TEXT,   -- кто запросил замену (username для отображения)
    requested_chat TEXT, -- chat_id заявителя (для финального уведомления)
    reason       TEXT,   -- причина замены: ban_hook | suspicious | other:<текст>|NULL
    attempts     INTEGER DEFAULT 0,  -- число попыток входа (для авто-ретрая с бэк-оффом)
    proxy_guess  INTEGER DEFAULT 0,  -- 1 = прокси взят из пачки (догадка), надо перепроверить
    cookies      TEXT,   -- JSON-массив куков (из Netscape): профиль поднимается залогиненным
    cookies_login TEXT,  -- логин, ЧЬИ это куки (сессия конкретного VK-аккаунта)
    old_login    TEXT,   -- логин заменяемого аккаунта на момент заявки
    old_pw_hash  TEXT,   -- отпечаток его пароля (не сам пароль), см. pw_print
    held_action  TEXT,   -- прерванная команда (пауза, кончились попытки), см. hold_action
    old_profile  TEXT,   -- JSON {proxy, group} старого профиля на время пересоздания
    updated_at   TEXT
);
-- Одна заявка — одно сообщение в Telegram: бот правит его на месте (bot._sync_tickets).
CREATE TABLE IF NOT EXISTS ticket_msgs (
    ticket     TEXT PRIMARY KEY,   -- id заявки (replacements.ticket)
    chat_id    TEXT,               -- чат заявителя
    message_id INTEGER,            -- сообщение с заявкой; NULL — ещё не отправлено
    text       TEXT,               -- что в нём сейчас написано
    closed     INTEGER DEFAULT 0,  -- 1 — все аккаунты завершены, больше не следим
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS roles (
    chat_id TEXT PRIMARY KEY,      -- кому выдан доступ: chat_id ИЛИ @username (добавляется из бота)
    role    TEXT                   -- admin | issuer | user
);
CREATE TABLE IF NOT EXISTS contacts (
    username TEXT PRIMARY KEY,     -- @username (нижний регистр, без «@»)
    chat_id  TEXT                  -- его chat_id (узнаём, когда человек пишет боту)
);
CREATE TABLE IF NOT EXISTS names (
    chat_id TEXT PRIMARY KEY,      -- отображаемое имя из ТГ-профиля (Имя Фамилия)
    name    TEXT
);
CREATE TABLE IF NOT EXISTS nicks (
    chat_id TEXT PRIMARY KEY,      -- ник сотрудника в антике (для матчинга его папок по имени)
    nick    TEXT
);
CREATE TABLE IF NOT EXISTS replacements (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT,           -- профиль, который меняют
    requested_by   TEXT,           -- кто запросил (для отображения)
    requested_chat TEXT,           -- chat_id заявителя
    reason         TEXT,           -- причина: ban_hook | suspicious | other:<текст>|NULL
    ticket         TEXT,           -- id пачки: один на все имена ОДНОЙ заявки
    req_pos        INTEGER,        -- место имени в заявке (как вписали), с 0
    requested_at   TEXT,           -- когда запрошена
    fulfilled_at   TEXT,           -- когда выданы креды
    finished_at    TEXT,           -- когда завершилась (вход/отмена); NULL пока идёт
    result         TEXT,           -- итог: logged_in / already_logged_in / cancelled
    updated_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_repl_name ON replacements(name);
CREATE TABLE IF NOT EXISTS account_log (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    name   TEXT,            -- аккаунт
    ts     TEXT,            -- когда
    kind   TEXT,            -- status | request | fulfilled | cancelled | deleted | note
    detail TEXT             -- значение (для status — сам статус)
);
CREATE INDEX IF NOT EXISTS idx_log_name ON account_log(name);
CREATE TABLE IF NOT EXISTS notifications (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id    TEXT,            -- кому отправить
    text       TEXT,            -- текст сообщения
    created_at TEXT,            -- когда поставлено в очередь
    sent_at    TEXT,            -- когда отправлено ботом; NULL = ещё не отправлено
    taken_at   TEXT,            -- когда взято в отправку (защита от дублей при рестарте)
    attempts   INTEGER DEFAULT 0,   -- сколько раз пробовали отправить
    last_error TEXT              -- последняя ошибка отправки (для разбора)
);
CREATE INDEX IF NOT EXISTS idx_notif_unsent ON notifications(sent_at);
-- Настройки, которые меняются из панели без рестарта (темп и расписание входов).
-- Значение — строка (JSON или число), разбирает тот, кто читает.
CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value      TEXT,
    updated_at TEXT,
    updated_by TEXT
);
-- Телеграм-аккаунты: группы (они же пачки) и клиенты внутри них. Сами файлы
-- (session/json) лежат на диске — здесь только учёт и принадлежность сотруднику.
CREATE TABLE IF NOT EXISTS tg_groups (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    number     INTEGER,         -- номер группы = второе число в имени клиента
    title      TEXT,            -- название пачки (необязательно): «Рилликс», «Эссенс»
    owner      TEXT,            -- НИК сотрудника (как в названиях папок); NULL = ничья
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS tg_clients (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id   INTEGER,
    name       TEXT,            -- полное наименование: «1.2.3 Имя клиента»
    status     TEXT,            -- ready | error
    error      TEXT,            -- текст проблемы (чего не хватает)
    created_at TEXT,
    updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_tgclient_name ON tg_clients(group_id, name COLLATE NOCASE);
-- Фоновые задачи над Telegram-аккаунтами (проверка сессий, настройка и т.п.).
-- Задача — это список аккаунтов и что с ними сделать; исполняет её поток внутри
-- веб-приложения, по одному аккаунту за раз. Секреты (пароль 2FA) сюда не пишем.
CREATE TABLE IF NOT EXISTS tg_jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,   -- check | ...
    status      TEXT NOT NULL,   -- queued | running | done | cancelled | interrupted | halted
    params      TEXT,            -- JSON с настройками задачи (без секретов)
    cancel      INTEGER NOT NULL DEFAULT 0,   -- просьба остановиться после текущего аккаунта
    created_by  TEXT,
    created_at  TEXT,
    started_at  TEXT,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS tg_job_items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      INTEGER NOT NULL,
    client_id   INTEGER,
    name        TEXT,            -- имя аккаунта на момент постановки (аккаунт могут удалить)
    status      TEXT NOT NULL,   -- queued | running | ok | failed | skipped
    result      TEXT,            -- JSON: что получилось или почему нет
    started_at  TEXT,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_tgjobitem_job ON tg_job_items(job_id);
-- Правка профилей VK (имя, пол, дата рождения, город, фото): очередь по аккаунту.
-- Строка — один аккаунт одной отправки из панели (batch). Исполняет vk_edit.runner
-- в веб-приложении, строго по одному. Последняя строка аккаунта — его итог в списке.
CREATE TABLE IF NOT EXISTS vk_edits (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch       TEXT NOT NULL,   -- одна отправка: её же имя у папки с фото
    name        TEXT NOT NULL,   -- аккаунт (accounts.name)
    params      TEXT,            -- JSON: что поменять (first, last, sex, bday, city, photo)
    status      TEXT NOT NULL,   -- queued | running | ok | partial | failed | skipped | cancelled
    result      TEXT,            -- JSON: что вышло (done, failed, pending, message, stage)
    created_by  TEXT,
    created_at  TEXT,
    started_at  TEXT,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_vkedit_name ON vk_edits(name);
CREATE INDEX IF NOT EXISTS idx_vkedit_status ON vk_edits(status);
-- Ключи ИИ-агентов (подключение MCP, см. agent_mcp.py). Сам ключ не храним — только
-- отпечаток: показываем его один раз при выпуске.
CREATE TABLE IF NOT EXISTS agent_keys (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    label       TEXT NOT NULL,   -- как назвал админ: «Grok»
    key_hash    TEXT NOT NULL UNIQUE,
    hint        TEXT,            -- последние 4 знака ключа: узнать его в списке
    role        TEXT NOT NULL,   -- с какими правами работает (issuer)
    created_by  TEXT,
    created_at  TEXT,
    last_used_at TEXT,
    revoked_at  TEXT
);
"""

# Колонки tg_clients, добавленные позже: итог последней проверки сессии.
_LATER_COLUMNS_TGCLIENT = (
    ("check_state", "TEXT"),   # alive | dead | banned | flood | network | config | error
    ("check_text", "TEXT"),    # пояснение человеческим языком
    ("checked_at", "TEXT"),
    ("tg_info", "TEXT"),       # JSON: user_id, username, имя — что вернул Telegram
)

# Колонки tg_job_items, добавленные позже: что сделать именно с этим аккаунтом
# (какое имя, какой username, какой аватар). Секретов здесь нет — см. tg_jobs.
_LATER_COLUMNS_TGJOBITEM = (
    ("params", "TEXT"),
)

# Колонки notifications, добавленные позже — миграция старых БД.
_LATER_COLUMNS_NOTIF = (
    ("taken_at", "TEXT"),
    ("attempts", "INTEGER DEFAULT 0"),
    ("last_error", "TEXT"),
)
# Сколько раз пробуем отправить уведомление, прежде чем бросить (сетевые сбои/429).
NOTIFY_MAX_ATTEMPTS = 5
# Сколько минут держим «взятое в отправку», прежде чем считать зависшим (рестарт бота).
NOTIFY_TAKEN_STALE_MIN = 5

# Колонки, добавленные позже (имя, тип) — для миграции старых БД.
_LATER_COLUMNS = (
    ("request", "TEXT"),
    ("requested_by", "TEXT"),
    ("requested_chat", "TEXT"),
    ("attempts", "INTEGER DEFAULT 0"),
    ("proxy_guess", "INTEGER DEFAULT 0"),
    ("folder", "TEXT"),
    ("folder_guess", "INTEGER DEFAULT 0"),
    ("reason", "TEXT"),
    ("action", "TEXT"),          # в самых старых БД колонки может не быть
    ("vk_id", "TEXT"),
    ("new_profile", "INTEGER DEFAULT 0"),   # 1 = профиля в антике ещё нет, создаём с нуля
    ("cookies", "TEXT"),                    # JSON-массив куков для входа без пароля
    ("vk_login", "TEXT"),                   # были всегда; на совсем древних схемах — нет
    ("vk_password", "TEXT"),
    ("cookies_login", "TEXT"),              # чей логин у загруженных куков
    ("old_login", "TEXT"),                  # логин заменяемого аккаунта на момент заявки
    ("old_pw_hash", "TEXT"),                # отпечаток его пароля (pw_print)
    ("held_action", "TEXT"),                # прерванная команда, см. hold_action
    ("old_profile", "TEXT"),                # прокси и папка старого профиля на время пересоздания
)

# Колонки, добавленные позже в таблицу replacements (для миграции старых БД).
_LATER_COLUMNS_REPL = (
    ("reason", "TEXT"),
    ("ticket", "TEXT"),
    ("req_pos", "INTEGER"),
)

# Статусы «профиль пересоздан/создан, но ещё не залогинен» (кандидаты на вход).
NEEDS_LOGIN_STATUSES = ("created", "replaced",
                        "created_no_cloud_id", "replaced_no_cloud_id")

# Уведомление заявителю о замене БЕЗ заявки (заявки ведёт одно сообщение, ticket_msgs).
NOTIFY_DONE = "✅ Замена готова: {name}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_ticket() -> str:
    """Новый id заявки (пачки). Один на все имена одной заявки — по нему интерфейс
    и группирует строки, поэтому он должен быть уникальным для КАЖДОГО нажатия
    «Запросить замену», а не выводиться из времени."""
    return uuid.uuid4().hex[:12]


@contextmanager
def connect(db_path=None, timeout: float = 30):
    """Открывает соединение, гарантирует схему, коммитит при выходе.

    WAL + busy_timeout — чтобы два процесса (вход + бот) не падали с
    'database is locked', а ждали освобождения. При исключении — откат.
    """
    path = Path(db_path or DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=timeout)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    try:
        init(conn)
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init(conn) -> None:
    conn.executescript(SCHEMA)
    # миграция: добить колонки, которых нет в старой БД
    cols = {r[1] for r in conn.execute("PRAGMA table_info(accounts)").fetchall()}
    for col, coltype in _LATER_COLUMNS:
        if col not in cols:
            conn.execute(f"ALTER TABLE accounts ADD COLUMN {col} {coltype}")
    # Разметка владельцев куков, загруженных до появления cookies_login, — один раз
    # (флаг в settings, а не скан таблицы на каждом подключении). Коммитим сразу вместе
    # с флагом: откат первой транзакции после деплоя не должен её терять.
    if not conn.execute("SELECT 1 FROM settings WHERE key=?",
                        (_COOKIES_OWNER_MIGRATION,)).fetchone():
        _backfill_cookies_login(conn)
        conn.execute("INSERT OR REPLACE INTO settings(key, value, updated_at, updated_by) "
                     "VALUES(?, '1', ?, 'migration')", (_COOKIES_OWNER_MIGRATION, _now()))
        conn.commit()
    rcols = {r[1] for r in conn.execute("PRAGMA table_info(replacements)").fetchall()}
    for col, coltype in _LATER_COLUMNS_REPL:
        if col not in rcols:
            conn.execute(f"ALTER TABLE replacements ADD COLUMN {col} {coltype}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_repl_ticket ON replacements(ticket)")
    ncols = {r[1] for r in conn.execute("PRAGMA table_info(notifications)").fetchall()}
    for col, coltype in _LATER_COLUMNS_NOTIF:
        if col not in ncols:
            conn.execute(f"ALTER TABLE notifications ADD COLUMN {col} {coltype}")
    gcols = {r[1] for r in conn.execute("PRAGMA table_info(tg_groups)").fetchall()}
    if "title" not in gcols:          # название пачки добавлено позже номера
        conn.execute("ALTER TABLE tg_groups ADD COLUMN title TEXT")
    if "owner" not in gcols:          # владельцем стал НИК вместо chat_id
        conn.execute("ALTER TABLE tg_groups ADD COLUMN owner TEXT")
        conn.execute("DROP INDEX IF EXISTS idx_tggroup_owner")   # индекс был на chat_id
    # Индекс создаём ЗДЕСЬ, а не в SCHEMA: на старой базе колонки owner ещё нет в
    # момент executescript, и CREATE INDEX по ней упал бы раньше миграции.
    # Номер уникален в пределах сотрудника: у разных владельцев группа 2 своя.
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_tggroup_owner "
                 "ON tg_groups(owner, number)")
    ccols = {r[1] for r in conn.execute("PRAGMA table_info(tg_clients)").fetchall()}
    for col, coltype in _LATER_COLUMNS_TGCLIENT:
        if col not in ccols:
            conn.execute(f"ALTER TABLE tg_clients ADD COLUMN {col} {coltype}")
    jcols = {r[1] for r in conn.execute("PRAGMA table_info(tg_job_items)").fetchall()}
    for col, coltype in _LATER_COLUMNS_TGJOBITEM:
        if col not in jcols:
            conn.execute(f"ALTER TABLE tg_job_items ADD COLUMN {col} {coltype}")


def upsert_account(conn, account: dict, now: str | None = None) -> None:
    """Вставляет/обновляет аккаунт по name. Обновляет только поля ввода
    (INPUT_FIELDS); cloud_id/profile_id/status сохраняются (ими владеет система)."""
    now = now or _now()
    name = account["name"]
    values = {f: account.get(f) for f in INPUT_FIELDS}
    # пустую команду храним как NULL — единое представление «нет действия»
    values["action"] = (values.get("action") or "").strip() or None
    conn.execute(
        """
        INSERT INTO accounts (name, vk_login, vk_password, proxy, action, sheet, updated_at)
        VALUES (:name, :vk_login, :vk_password, :proxy, :action, :sheet, :updated_at)
        ON CONFLICT(name) DO UPDATE SET
            vk_login    = excluded.vk_login,
            vk_password = excluded.vk_password,
            proxy       = excluded.proxy,
            action      = excluded.action,
            attempts    = CASE WHEN excluded.action IS NULL THEN attempts ELSE 0 END,
            sheet       = excluded.sheet,
            updated_at  = excluded.updated_at
        """,
        {"name": name, "updated_at": now, **values},
    )


def list_accounts(conn) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM accounts ORDER BY name").fetchall()]


def get_account(conn, name: str) -> dict | None:
    row = conn.execute("SELECT * FROM accounts WHERE name = ?", (name,)).fetchone()
    return dict(row) if row else None


def get_setting(conn, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row and row["value"] is not None else default


def setting_updated_at(conn, key: str) -> str:
    """Когда настройку последний раз записывали (ISO-время) или '' — если ни разу."""
    row = conn.execute("SELECT updated_at FROM settings WHERE key=?", (key,)).fetchone()
    return (row["updated_at"] if row else "") or ""


def set_setting(conn, key: str, value: str, by: str = "", now: str | None = None) -> None:
    conn.execute(
        "INSERT INTO settings(key, value, updated_at, updated_by) VALUES(?,?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
        "updated_at=excluded.updated_at, updated_by=excluded.updated_by",
        (key, value, now or _now(), by or ""))


def pending_actions(conn) -> list[dict]:
    """Аккаунты с непустой командой action (очередь на create/delete/replace)."""
    rows = conn.execute(
        "SELECT * FROM accounts WHERE action IS NOT NULL AND action != '' ORDER BY name"
    ).fetchall()
    return by_request(conn, [dict(r) for r in rows])


def _set_field(conn, name: str, field: str, value, now: str | None = None) -> None:
    if field not in ("cloud_id", "profile_id", "status", "action"):
        raise ValueError(f"Поле '{field}' нельзя обновлять этой функцией.")
    conn.execute(
        f"UPDATE accounts SET {field} = ?, updated_at = ? WHERE name = ?",
        (value, now or _now(), name),
    )


AGENT_KEY_PREFIX = "ak_"


def _agent_key_hash(key: str) -> str:
    return hashlib.sha256((key or "").strip().encode("utf-8")).hexdigest()


def agent_key_create(conn, label: str, created_by: str, role: str = "issuer",
                     now: str | None = None) -> tuple[int, str]:
    """Новый ключ агента: (id, ключ). Ключ виден только здесь — в базе отпечаток."""
    import secrets
    key = AGENT_KEY_PREFIX + secrets.token_urlsafe(32)
    cur = conn.execute(
        "INSERT INTO agent_keys(label, key_hash, hint, role, created_by, created_at) "
        "VALUES(?,?,?,?,?,?)",
        ((label or "").strip()[:60] or "агент", _agent_key_hash(key), key[-4:], role,
         str(created_by or ""), now or _now()))
    return cur.lastrowid, key


def agent_key_check(conn, key: str, now: str | None = None) -> dict | None:
    """Действующий ключ → его запись (и отметка «пользовались»), иначе None."""
    key = (key or "").strip()
    if not key.startswith(AGENT_KEY_PREFIX):
        return None
    row = conn.execute("SELECT * FROM agent_keys WHERE key_hash=? AND revoked_at IS NULL",
                       (_agent_key_hash(key),)).fetchone()
    if not row:
        return None
    conn.execute("UPDATE agent_keys SET last_used_at=? WHERE id=?", (now or _now(), row["id"]))
    return dict(row)


def agent_keys(conn) -> list[dict]:
    """Действующие ключи, новые сверху (без отпечатков)."""
    rows = conn.execute("SELECT id, label, hint, role, created_by, created_at, last_used_at "
                        "FROM agent_keys WHERE revoked_at IS NULL ORDER BY id DESC").fetchall()
    return [dict(r) for r in rows]


def agent_key_revoke(conn, key_id: int, now: str | None = None) -> bool:
    cur = conn.execute("UPDATE agent_keys SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                       (now or _now(), int(key_id)))
    return bool(cur.rowcount)


def log_event(conn, name: str, kind: str, detail: str = "", now: str | None = None) -> None:
    """Пишет событие в per-account лог (для дровера «что происходило с аккаунтом»)."""
    name = (name or "").strip()
    if not name:
        return
    conn.execute("INSERT INTO account_log(name, ts, kind, detail) VALUES(?,?,?,?)",
                 (name, now or _now(), kind, detail or ""))


def account_log(conn, name: str, limit: int = 200) -> list[dict]:
    """Лог событий аккаунта, новые сверху."""
    rows = conn.execute(
        "SELECT ts, kind, detail FROM account_log WHERE name=? ORDER BY id DESC LIMIT ?",
        ((name or "").strip(), limit)).fetchall()
    return [dict(r) for r in rows]


# --- очередь уведомлений (outbox) --------------------------------------------
# webapp/worker не умеют слать в Telegram — кладут сюда, бот раз в N секунд
# разгребает (см. _job_notify в bot.py) и отправляет.

def enqueue_notify(conn, chat_id, text: str, now: str | None = None) -> None:
    """Ставит уведомление в очередь на отправку. Пустой chat_id/text игнорируется."""
    chat_id = str(chat_id or "").strip()
    text = (text or "").strip()
    if not chat_id or not text:
        return
    conn.execute(
        "INSERT INTO notifications(chat_id, text, created_at) VALUES(?,?,?)",
        (chat_id, text, now or _now()))


def take_unsent(conn, limit: int = 50, now: str | None = None) -> list[dict]:
    """АТОМАРНО забирает пачку неотправленных в работу (ставит taken_at) и возвращает её.

    taken_at — защита от дублей: если бот упал между отправкой и пометкой, запись не
    заберётся сразу заново. Зависшие (taken_at старше NOTIFY_TAKEN_STALE_MIN) снова
    попадают в выборку, чтобы уведомление не потерялось насовсем. Исчерпавшие попытки
    (attempts >= NOTIFY_MAX_ATTEMPTS) не берём."""
    now = now or _now()
    stale = (datetime.fromisoformat(now) - timedelta(minutes=NOTIFY_TAKEN_STALE_MIN)
             ).isoformat(timespec="seconds")
    rows = conn.execute(
        "SELECT id, chat_id, text, attempts FROM notifications "
        "WHERE sent_at IS NULL AND COALESCE(attempts,0) < ? "
        "AND (taken_at IS NULL OR taken_at < ?) ORDER BY id LIMIT ?",
        (NOTIFY_MAX_ATTEMPTS, stale, limit)).fetchall()
    items = [dict(r) for r in rows]
    if items:
        conn.executemany("UPDATE notifications SET taken_at=? WHERE id=?",
                         [(now, i["id"]) for i in items])
    return items


def mark_sent(conn, ids, now: str | None = None) -> None:
    """Помечает уведомления как успешно отправленные."""
    ids = [int(i) for i in (ids or [])]
    if not ids:
        return
    now = now or _now()
    conn.executemany("UPDATE notifications SET sent_at=?, last_error=NULL WHERE id=?",
                     [(now, i) for i in ids])


def mark_failed(conn, ids, error: str = "", now: str | None = None,
                exhaust: bool = False) -> None:
    """Отправка не удалась: +1 попытка, освобождаем запись для следующего прохода.
    Когда попытки исчерпаны — take_unsent её больше не возьмёт (не долбим Telegram).
    exhaust=True — ошибка безнадёжна (бот заблокирован): закрываем сразу, без повторов."""
    ids = [int(i) for i in (ids or [])]
    if not ids:
        return
    err = (error or "")[:200]
    attempts = NOTIFY_MAX_ATTEMPTS if exhaust else None
    if attempts is None:
        conn.executemany(
            "UPDATE notifications SET attempts=COALESCE(attempts,0)+1, taken_at=NULL, "
            "last_error=? WHERE id=?", [(err, i) for i in ids])
    else:
        conn.executemany(
            "UPDATE notifications SET attempts=?, taken_at=NULL, last_error=? WHERE id=?",
            [(attempts, err, i) for i in ids])


def purge_notifications(conn, keep_days: int = 14, now: str | None = None) -> int:
    """Чистит отправленные и окончательно провалившиеся уведомления старше keep_days —
    иначе таблица растёт вечно (в каждой замене несколько сообщений)."""
    now = now or _now()
    horizon = (datetime.fromisoformat(now) - timedelta(days=keep_days)
               ).isoformat(timespec="seconds")
    cur = conn.execute(
        "DELETE FROM notifications WHERE COALESCE(sent_at, created_at) < ? "
        "AND (sent_at IS NOT NULL OR COALESCE(attempts,0) >= ?)",
        (horizon, NOTIFY_MAX_ATTEMPTS))
    return cur.rowcount


# --- одно сообщение на заявку --------------------------------------------------

def ticket_msg_watch(conn, ticket: str, chat_id, now: str | None = None) -> None:
    """Вести сообщение этой заявки: бот пришлёт его, а дальше правит при смене статусов.
    Закрытую заявку, в которой снова что-то поменялось, открывает заново."""
    if ticket and str(chat_id or "").strip():
        conn.execute("INSERT INTO ticket_msgs(ticket, chat_id, updated_at) VALUES(?,?,?) "
                     "ON CONFLICT(ticket) DO UPDATE SET closed=0",
                     (ticket, str(chat_id).strip(), now or _now()))


def ticket_msgs_open(conn) -> list[dict]:
    """Незакрытые сообщения заявок; rows — аккаунты каждой в том порядке, как их вписали.
    status — статус аккаунта сейчас, None — записи об аккаунте уже нет."""
    msgs = {r["ticket"]: {**dict(r), "rows": []} for r in conn.execute(
        "SELECT * FROM ticket_msgs WHERE closed=0 ORDER BY rowid")}
    for r in conn.execute(
            "SELECT r.ticket, r.name, r.requested_at, r.fulfilled_at, r.finished_at, r.result, "
            "CASE WHEN a.name IS NULL THEN NULL ELSE COALESCE(a.status, '') END AS status, a.action "
            "FROM ticket_msgs m JOIN replacements r ON r.ticket=m.ticket "
            "LEFT JOIN accounts a ON a.name=r.name "
            "WHERE m.closed=0 ORDER BY r.req_pos IS NULL, r.req_pos, r.id"):
        if r["ticket"] in msgs:
            msgs[r["ticket"]]["rows"].append(dict(r))
    return list(msgs.values())


def ticket_msg_save(conn, ticket: str, message_id, text: str, closed: bool,
                    now: str | None = None) -> None:
    conn.execute("UPDATE ticket_msgs SET message_id=?, text=?, closed=?, updated_at=? "
                 "WHERE ticket=?", (message_id, text, int(closed), now or _now(), ticket))


def set_status(conn, name: str, status: str, now: str | None = None) -> None:
    prev = conn.execute(
        "SELECT status, requested_chat FROM accounts WHERE name=?", (name,)).fetchone()
    _set_field(conn, name, "status", status, now)
    changed = not prev or (prev["status"] or "") != (status or "")
    if changed:                                          # логируем только смену
        log_event(conn, name, "status", status or "", now)
    if status in ("logged_in", "already_logged_in"):     # успешный вход завершает замену
        # профиль вошёл — значит он уже создан, подсказка «новый, нужны прокси и папка»
        # своё отработала
        conn.execute("UPDATE accounts SET new_profile=0 WHERE name=?", (name,))
        # уведомляем ТОЛЬКО если замена была открыта (т.е. вход завершает реальную заявку).
        # Иначе любой повторный вход/ретрай через месяц снова дёргал бы сотрудника —
        # requested_chat в строке остаётся навсегда и сам по себе не признак заявки.
        was_open = _repl_open(conn, name)
        repl_finish(conn, name, status, now)
        if was_open and prev and (prev["requested_chat"] or ""):
            if was_open["ticket"]:       # статус сменится в сообщении самой заявки
                ticket_msg_watch(conn, was_open["ticket"], prev["requested_chat"], now)
            else:
                enqueue_notify(conn, prev["requested_chat"],
                               NOTIFY_DONE.format(name=name), now)


def set_cloud_id(conn, name: str, cloud_id: str, now: str | None = None) -> None:
    _set_field(conn, name, "cloud_id", cloud_id, now)


def set_proxy(conn, name: str, proxy: str, guess: bool = False,
              now: str | None = None) -> None:
    """Сохраняет прокси аккаунта (host:port:login:pass). guess=True — прокси взят из
    пачки по догадке (ставим флаг proxy_guess=1, чтобы подсветить «проверь»); ручная
    установка сбрасывает флаг (0 = подтверждён человеком)."""
    conn.execute(
        "UPDATE accounts SET proxy = ?, proxy_guess = ?, updated_at = ? WHERE name = ?",
        ((proxy or "").strip(), 1 if guess else 0, now or _now(), name),
    )


def pause_account(conn, name: str, now: str | None = None) -> bool:
    """«Стоп»: снимает аккаунт с автоматики — ставит status='paused' и откладывает
    команду из очереди (hold_action: «Продолжить» вернёт в неё же). Логин-воркер и авто-ретрай его больше не берут
    (paused нет ни в NEEDS_LOGIN_STATUSES, ни в RETRY_COOLDOWN_MIN). Не трогаем
    уже завершённые/удалённые — там останавливать нечего. Возвращает True, если
    статус сменился."""
    row = conn.execute("SELECT status FROM accounts WHERE name=?", (name,)).fetchone()
    if not row:
        return False
    st = row["status"] or ""
    if st in ("logged_in", "already_logged_in", "deleted", "cancelled", "paused"):
        return False
    now = now or _now()
    hold_action(conn, name, now)
    conn.execute("UPDATE accounts SET status='paused' WHERE name=?", (name,))
    log_event(conn, name, "status", "paused", now)
    return True


def known_profile_ids(conn) -> set[str]:
    """id и cloud_id профилей, которые панель помнит за живыми аккаунтами."""
    out = set()
    for r in conn.execute("SELECT profile_id, cloud_id FROM accounts "
                          "WHERE COALESCE(status,'')<>'deleted'"):
        out.update(str(v) for v in (r[0], r[1]) if v)
    return out


def set_folder(conn, name: str, folder: str, guess: bool = False,
               now: str | None = None) -> None:
    """Желаемая облачная папка аккаунта — куда положить профиль при (пере)создании.
    Пустая строка сбрасывает выбор (тогда берётся папка старого профиля / дефолт).
    guess=True — папка угадана по пачке (ставим folder_guess=1, чтобы подсветить
    «проверь»); ручной выбор сбрасывает флаг (0 = подтверждён человеком)."""
    conn.execute(
        "UPDATE accounts SET folder = ?, folder_guess = ?, updated_at = ? WHERE name = ?",
        ((folder or "").strip(), 1 if guess else 0, now or _now(), name),
    )
    # старый профиль уже удалён, новый не создался (old_profile), а папку выбрали
    # сейчас — она главнее той, что запомнили
    kept = old_profile(get_account(conn, name) or {})
    if kept.get("group"):
        remember_old_profile(conn, name, kept.get("id") or "", kept.get("proxy"), "",
                             kept.get("dups") or ())


# Запись журнала «перенос в антике не прошёл»: выбор оператора записан, а профиль
# остался в старой папке. Пока это последнее событие папки — выбор из панели главнее
# папки живого профиля (сверка его не трогает, пересоздание кладёт в выбранную).
FOLDER_UNMOVED = "перенос в антике не прошёл"


def last_folder_events(conn) -> dict:
    """{имя: (ts, kind, detail)} — последнее событие папки (назначение из панели,
    сверка, неудачный перенос) по каждому аккаунту. Одним запросом."""
    out = {}
    for r in conn.execute("SELECT name, ts, kind, detail FROM account_log "
                          "WHERE kind IN ('folder', 'folder_sync') ORDER BY id"):
        out[r[0]] = (r[1], r[2], r[3] or "")
    return out


def folder_move_pending(conn, name: str) -> bool:
    """Выбор папки из панели ещё не применён в антике (последнее событие — неудачный
    перенос)."""
    r = conn.execute("SELECT detail FROM account_log WHERE name=? AND kind IN "
                     "('folder', 'folder_sync') ORDER BY id DESC LIMIT 1", (name,)).fetchone()
    return bool(r) and (r[0] or "").startswith(FOLDER_UNMOVED)


def set_profile_id(conn, name: str, profile_id: str, now: str | None = None) -> None:
    _set_field(conn, name, "profile_id", profile_id, now)


def set_vk_id(conn, name: str, vk_id: str, now: str | None = None) -> None:
    """id страницы VK у аккаунта. Его вписывает выдающий (автоматически мы его
    ниоткуда не получаем), а копируют и выдающий, и заявитель. Пустая строка —
    сброс."""
    conn.execute("UPDATE accounts SET vk_id=?, updated_at=? WHERE name=?",
                 ((vk_id or "").strip(), now or _now(), name))


# Владелец куков неизвестен: в профиль такие не подкладываем (см. cookies_usable).
UNKNOWN_COOKIES_LOGIN = "?"
# v2: первая версия считала чужими и куки, загруженные выдающим за минуты ДО выдачи
# (обычный порядок работы), — пересматриваем помеченные ею «неизвестен».
_COOKIES_OWNER_MIGRATION = "migration_cookies_owner_v2"
# Куки, пролежавшие дольше этого до выдачи логина, — скорее всего от прежнего
# аккаунта, а не загружены под выдачу (на проде разрыв — минуты, редко час).
_COOKIES_BEFORE_ISSUE_MAX = timedelta(hours=3)


def _backfill_cookies_login(conn) -> None:
    """Миграция: чьи куки, загруженные до появления cookies_login. Обычный порядок
    работы: заявка → выдающий вписывает новый логин и грузит куки НОВОГО аккаунта →
    выдача (часто в ту же минуту). Поэтому доверяем (куки текущего логина), если куки
    загружены ПОСЛЕ последней заявки/отмены/снятия с доски и не пролежали до выдачи
    логина дольше _COOKIES_BEFORE_ISSUE_MAX (и логин после них выдавали не больше
    одного раза; снятие с доски логин не меняет). Загруженные ДО заявки — от заменяемого
    аккаунта; без записи в журнале, у строки без логина и у заявок, ждущих выдачи, —
    владелец «неизвестен»: иначе после выдачи они открыли бы новый профиль в старом
    аккаунте. Смену логина через таблицу/«добавить» журнал не пишет — её миграция не
    видит. Пересматривает и «неизвестен» от первой версии миграции."""
    rows = conn.execute("SELECT name, vk_login, request, status FROM accounts "
                        "WHERE cookies IS NOT NULL AND cookies != '' "
                        "AND (cookies_login IS NULL OR cookies_login=?)",
                        (UNKNOWN_COOKIES_LOGIN,)).fetchall()
    for row in rows:
        r = {"name": row[0], "vk_login": row[1], "request": row[2], "status": row[3]}
        name = r["name"]
        last_ck = conn.execute(
            "SELECT MAX(ts) FROM account_log WHERE name=? AND kind='cookies' "
            "AND detail NOT LIKE 'куки сняты%' AND detail NOT LIKE 'куки протухли%'",
            (name,)).fetchone()[0]
        last_req = conn.execute(
            "SELECT MAX(ts) FROM account_log WHERE name=? AND kind IN "
            "('request', 'cancelled')", (name,)).fetchone()[0]
        issues_after = conn.execute(
            "SELECT COUNT(*), MAX(ts) FROM account_log WHERE name=? AND kind='fulfilled' "
            "AND ts > ?", (name, last_ck or "")).fetchone()
        trusted = (bool(last_ck) and (not last_req or last_ck > last_req)
                   and not is_pending(r) and issues_after[0] <= 1
                   and bool(cookie_convert._login_key(r.get("vk_login") or "")))
        if trusted and issues_after[1]:
            try:
                waited = (datetime.fromisoformat(issues_after[1])
                          - datetime.fromisoformat(last_ck))
                trusted = waited <= _COOKIES_BEFORE_ISSUE_MAX
            except (ValueError, TypeError):      # битая/разнородная метка — не доверяем
                trusted = False
        # WHERE повторяет условие выборки: владельца, записанного за это время другим
        # процессом (загрузка куков, выдача), не трогаем
        conn.execute("UPDATE accounts SET cookies_login=? WHERE name=? AND vk_login IS ? "
                     "AND (cookies_login IS NULL OR cookies_login=?)",
                     (r["vk_login"] if trusted else UNKNOWN_COOKIES_LOGIN, name,
                      r["vk_login"], UNKNOWN_COOKIES_LOGIN))


def set_cookies(conn, name: str, cookies_json: str | None, now: str | None = None,
                login: str | None = None) -> None:
    """Куки аккаунта (JSON-строка из cookie_convert). При создании профиля они
    кладутся в него, и он открывается уже залогиненным. Пусто/None — сброс.

    login — ЧЕЙ это логин (из имени файла/строки выгрузки). Запоминаем его: куки —
    сессия конкретного VK-аккаунта, и после выдачи строке нового логина старые куки
    открыли бы профиль в СТАРОМ аккаунте (см. cookies_usable). Не передан (файл по
    имени аккаунта, ручная вставка) — куки текущего логина строки. У заявки без
    нового логина это логин заменяемого аккаунта: пока заявка ждёт, такие куки не
    используются, после выдачи — тоже (логин сменился), а после отмены — снова в деле.
    Логина в строке нет или заявка подана до появления old_login — владелец
    «неизвестен». Ничего не удаляем."""
    if not cookies_json:
        conn.execute("UPDATE accounts SET cookies=NULL, cookies_login=NULL, updated_at=? "
                     "WHERE name=?", (now or _now(), name))
        return
    owner = (login or "").strip() or None
    if owner is None:
        row = get_account(conn, name) or {}
        cur = (row.get("vk_login") or "").strip()
        if not cookie_convert._login_key(cur) or (is_pending(row)
                                                  and row.get("old_login") is None):
            owner = UNKNOWN_COOKIES_LOGIN
        else:
            owner = cur
    conn.execute("UPDATE accounts SET cookies=?, cookies_login=?, updated_at=? WHERE name=?",
                 (cookies_json, owner, now or _now(), name))


def is_pending(row: dict) -> bool:
    """Ждёт выдачи: request='requested' ИЛИ status='requested' (строки из импорта)."""
    return (row.get("request") or "") == "requested" or (row.get("status") or "") == "requested"


def cookies_usable(row: dict) -> bool:
    """Можно ли подкладывать куки строки в профиль: это куки ЕЁ текущего логина.
      * куки чужого логина (строке выдали новые креды) — нет: профиль открылся бы в
        старом, часто забаненном аккаунте, и бот поставил бы «готов»;
      * заявка, ждущая выдачи, — только куки, загруженные под НОВЫЙ логин (не под
        логин заменяемого аккаунта, old_login; '' — старого логина не было). У заявки,
        поданной до появления old_login (NULL), старого логина не знаем — пока она ждёт,
        куки не считаем (после выдачи решит совпадение логина).
    Владелец неизвестен (NULL или «?») — тоже нет. Куки при этом не удаляются:
    отменили заявку без черновика — они снова в деле."""
    if not (row.get("cookies") or "").strip():
        return False
    key = cookie_convert._login_key
    owner = row.get("cookies_login")
    if owner is None or owner == UNKNOWN_COOKIES_LOGIN:
        return False
    owner_key = key(owner)
    if not owner_key or owner_key != key(row.get("vk_login") or ""):
        return False
    if is_pending(row):
        if row.get("old_login") is None:
            return False
        old = key(row.get("old_login"))
        return not old or owner_key != old
    return True


def cookies_to_inject(acc: dict) -> list | None:
    """Куки, которые можно положить в профиль аккаунта, или None. Строка из базы
    (есть cookies_login) — только куки её текущего логина (cookies_usable); словарь
    из accounts.json (без колонок базы) — как есть. Битый JSON — None."""
    raw = (acc.get("cookies") or "").strip()
    if not raw:
        return None
    if "cookies_login" in acc and not cookies_usable(acc):
        return None
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return parsed or None


def drop_dead_cookies(conn, acc: dict, result: str, now: str | None = None) -> bool:
    """Снимает куки аккаунта после входа, если они доказанно мёртвые: VK по их куке
    сессии увёл с ленты на вход (main.login_account ставит acc["cookies_dead"]), а
    затем вход прошёл (паролем или по сессии VK ID) — в профиле свежая сессия. Иначе
    каждый следующий вход снова подкладывал бы мёртвую куку поверх неё. При неудачном
    входе куки не трогаем (по ним ещё может разбираться оператор), загруженные за время
    входа — тоже."""
    if not acc.get("cookies_dead") or result not in ("logged_in", "already_logged_in"):
        return False
    cur = get_account(conn, acc["name"])
    if not cur or (cur.get("cookies") or "") != (acc.get("cookies") or ""):
        return False
    set_cookies(conn, acc["name"], None, now)
    log_event(conn, acc["name"], "cookies",
              "куки протухли (VK не пустил по ним), вход прошёл заново — куки сняты", now)
    return True


def clear_action(conn, name: str, now: str | None = None) -> None:
    """Команда выполнена (или бессмысленна): снимаем её и всё, что помнили на случай сбоя."""
    conn.execute("UPDATE accounts SET action=NULL, held_action=NULL, old_profile=NULL, "
                 "updated_at=? WHERE name=?", (now or _now(), name))


def hold_action(conn, name: str, now: str | None = None) -> None:
    """Снять команду с очереди, НЕ выполнив её (пауза, кончились попытки), но помнить.
    В антике ещё старый профиль — а то и чужой, — поэтому вход с новыми данными до
    выполнения команды закрыт (accounts_needing_login), а «Повторить»/«Продолжить»
    возвращают в неё же (resume_action)."""
    conn.execute("UPDATE accounts SET held_action=COALESCE(NULLIF(action,''), held_action), "
                 "action=NULL, updated_at=? WHERE name=?", (now or _now(), name))


def resume_action(conn, name: str, now: str | None = None) -> bool:
    """Вернуть в очередь невыполненную команду (замену, создание, удаление) и обнулить
    попытки. False — незаконченной команды нет, можно повторять вход."""
    row = conn.execute("SELECT status, action, held_action FROM accounts WHERE name=?",
                       (name,)).fetchone()
    if not row:
        return False
    action = ((row["action"] or "").strip() or (row["held_action"] or "").strip()
              or ("replace" if row["status"] == "profile_conflict" else ""))
    if not action:
        return False
    conn.execute("UPDATE accounts SET action=?, held_action=NULL WHERE name=?", (action, name))
    set_status(conn, name, "fulfilled", now)
    reset_attempts(conn, name, now)
    return True


def remember_old_profile(conn, name: str, pid: str, proxy: str | None, group: str | None,
                         dups=()) -> None:
    """Прокси и папка старого профиля — в базу до его удаления. Они есть только в нём:
    сорвись процесс между удалением и созданием, новый профиль вышел бы без прокси (на
    реальном IP сервера) и не в той папке. dups — id его дублей, удаляемых вместе с ним:
    по ним следующий проход отличит их от профиля, который создал человек. Стирает
    clear_action. Запомненные «чужие» одноимённые профили (remember_spared) сохраняет."""
    spared = old_profile(get_account(conn, name) or {}).get("spared") or []
    conn.execute("UPDATE accounts SET old_profile=? WHERE name=?",
                 (json.dumps({"id": pid, "proxy": proxy or "", "group": group or "", "dups": list(dups),
                              **({"spared": spared} if spared else {})},
                             ensure_ascii=False), name))


def remember_spared(conn, name: str, ids) -> None:
    """id одноимённых профилей из чужих папок, которые замена решила не трогать. Сорвись
    она после удаления своего профиля, следующий проход увидел бы только чужой — и
    удалил бы его как единственный. Живёт до clear_action, как и old_profile."""
    data = old_profile(get_account(conn, name) or {})
    data["spared"] = sorted({*(str(i) for i in data.get("spared") or []), *(str(i) for i in ids if i)})
    conn.execute("UPDATE accounts SET old_profile=? WHERE name=?",
                 (json.dumps(data, ensure_ascii=False), name))


def old_profile(row: dict) -> dict:
    """Что помним о старом профиле, удалённом прошлым, сорвавшимся проходом ({} — ничего)."""
    try:
        data = json.loads(row.get("old_profile") or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def increment_attempts(conn, name: str, now: str | None = None) -> int | None:
    """+1 к счётчику попыток. Возвращает новое значение (None, если строки нет) —
    чтобы вызывающий мог остановиться после N неудач."""
    conn.execute(
        "UPDATE accounts SET attempts=COALESCE(attempts,0)+1, updated_at=? WHERE name=?",
        (now or _now(), name),
    )
    row = conn.execute("SELECT attempts FROM accounts WHERE name=?", (name,)).fetchone()
    return int(row["attempts"] or 0) if row else None


def reset_attempts(conn, name: str, now: str | None = None) -> None:
    conn.execute(
        "UPDATE accounts SET attempts=0, updated_at=? WHERE name=?",
        (now or _now(), name),
    )


# --- конвейер замен (заявки) --------------------------------------------------

def owner_chat(conn, name: str) -> str:
    """chat_id заявителя, за которым закреплён аккаунт ('' если строки нет/ничей).
    Нужен, чтобы сотрудник не мог перехватить чужой профиль заявкой по имени."""
    row = conn.execute("SELECT requested_chat FROM accounts WHERE name=?",
                       ((name or "").strip(),)).fetchone()
    return str(row["requested_chat"] or "") if row else ""


def pw_print(name: str, password: str) -> str:
    """Отпечаток пароля аккаунта: по нему сайт узнаёт, что в строке заявки остался
    пароль заменяемого аккаунта, не храня и не отдавая сам пароль второй раз. С именем
    аккаунта — чтобы одинаковые пароли разных аккаунтов давали разные отпечатки. Та же
    формула — в webapp/index.html (pwPrint). Пустой пароль — пустой отпечаток."""
    password = (password or "").strip()
    if not password:
        return ""
    return hashlib.sha256(((name or "").strip() + "\n" + password).encode("utf-8")).hexdigest()[:24]


def is_blank(a: dict) -> bool:
    """Пустая запись-дубль: заявку на неё отменили, а за ней ничего нет — ни профиля, ни
    логина, ни куков, ни начатого дела. Сам по себе статус «заявка отменена» пустоты не
    значит: он бывает и у живого аккаунта."""
    return (a.get("status") or "") in ("", "cancelled") and not any(
        str(a.get(k) or "").strip() for k in
        ("profile_id", "cloud_id", "vk_login", "vk_password", "vk_id", "cookies",
         "request", "action", "held_action", "old_profile"))


def known_names(conn, names) -> dict:
    """{имя, как вписали: имя, как оно записано в панели}. Лишний пробел и регистр — тот же
    аккаунт: иначе заявка на «2.2.1 Иван» заводила вторую запись рядом с «2.2.1  Иван»
    (2026-12). Из нескольких подходящих — живая и непустая, затем совпавшая буква в букву.
    Нет ни одной — имя новое: сразу без лишних пробелов и слитного номера."""
    from core.undetectable import clean_name, norm_name
    names = [str(n or "").strip() for n in names]
    want, found = {norm_name(n) for n in names if n}, {}
    if want:
        for a in list_accounts(conn):
            if norm_name(a["name"]) in want:
                found.setdefault(norm_name(a["name"]), []).append(a)
    return {n: min(found[norm_name(n)], key=lambda a: (is_removed(a), is_blank(a), a["name"] != n))["name"]
            if found.get(norm_name(n)) else clean_name(n) for n in names}


def rename_account(conn, old: str, new: str, now: str | None = None) -> None:
    """Меняет имя аккаунта вместе с его историей: журнал, замены, правки VK. Можно ли —
    решает вызывающий (antik_names): имя свободно, по аккаунту ничего не идёт."""
    a = get_account(conn, old)
    if not a:
        raise ValueError(f"аккаунта «{old}» нет")
    conn.execute("UPDATE accounts SET name=?, updated_at=? WHERE name=?", (new, now or _now(), old))
    # в отпечаток входит имя: пароль в строке ещё прежний — считаем заново, чтобы сайт
    # и дальше узнавал его; уже другой — отпечаток с ним и так не совпадёт
    if a.get("old_pw_hash") and a["old_pw_hash"] == pw_print(old, a.get("vk_password")):
        conn.execute("UPDATE accounts SET old_pw_hash=? WHERE name=?",
                     (pw_print(new, a.get("vk_password")), new))
    for table in ("replacements", "account_log", "vk_edits"):
        conn.execute(f"UPDATE {table} SET name=? WHERE name=?", (new, old))
    # Списки, о которых админам уже писали: профиля нет в антике (orphan_names), один логин у
    # двух аккаунтов (dup_logins). С прежним именем следующая сверка сочла бы запись новой и
    # написала бы ещё раз. Время сверки (updated_at) не трогаем.
    for key in ("orphan_names", "dup_logins"):
        try:
            seen = json.loads(get_setting(conn, key, "") or "null")
        except ValueError:
            continue
        swap = lambda names: sorted({new if n == old else n for n in names})  # noqa: E731
        if isinstance(seen, list) and old in seen:
            seen = swap(seen)
        elif isinstance(seen, dict) and any(old in v for v in seen.values()):
            seen = {k: swap(v) for k, v in seen.items()}
        else:
            continue
        conn.execute("UPDATE settings SET value=? WHERE key=?",
                     (json.dumps(seen, ensure_ascii=False), key))


def request_replacement(conn, name: str, requested_by: str | None = None,
                        requested_chat: str | None = None, now: str | None = None,
                        reason: str | None = None, ticket: str | None = None,
                        pos: int | None = None) -> bool:
    """Сотрудник просит замену профиля по имени. Создаёт строку, если её нет.
    Пустое имя игнорируется (возвращает False). requested_chat — chat_id для уведомления.
    reason — причина замены (ban_hook | suspicious | other:<текст>).
    ticket — id пачки: одинаковый у всех имён ОДНОЙ заявки, по нему фронт и группирует
    строки. Без него две заявки, поданные в одну минуту, слипались в одну.
    pos — место имени в заявке: в этом порядке сайт и показывает заявку, чтобы список,
    вставленный в том же порядке, лёг на те же строки."""
    name = (name or "").strip()
    if not name:
        return False
    now = now or _now()
    reason = (reason or "").strip() or None
    conn.execute("INSERT OR IGNORE INTO accounts (name, updated_at) VALUES (?, ?)", (name, now))
    cur = conn.execute("SELECT vk_password FROM accounts WHERE name=?", (name,)).fetchone()
    old_pw = pw_print(name, cur["vk_password"] if cur else "")
    # action=NULL: заявка только ставит в очередь на выдачу; незавершённая команда
    # (напр. replace от прошлого раза) не должна молча пересоздать живой профиль.
    # old_login — логин заменяемого аккаунта: его куки к заявке не относятся (см.
    # cookies_usable). Повторная заявка на ждущую строку его не трогает — там может
    # быть уже вписанный черновик нового логина.
    conn.execute(
        "UPDATE accounts SET request='requested', requested_by=?, requested_chat=?, "
        "reason=?, status='requested', action=NULL, held_action=NULL, "
        "old_pw_hash=CASE WHEN request='requested' OR status='requested' "
        "THEN old_pw_hash ELSE ? END, "
        "old_login=CASE WHEN request='requested' OR status='requested' "
        "THEN old_login ELSE COALESCE(vk_login, '') END, updated_at=? WHERE name=?",
        (requested_by, requested_chat, reason, old_pw, now, name),
    )
    repl_start(conn, name, requested_by, requested_chat, now, reason, ticket, pos)
    ticket_msg_watch(conn, ticket, requested_chat, now)
    log_event(conn, name, "request", requested_by or "", now)
    return True


def set_new_profile(conn, names, flag: bool = True, now: str | None = None) -> list[str]:
    """Помечает аккаунты как НОВЫЕ: профиля в антике нет, при выдаче он создастся с
    нуля. Заявитель подтверждает это сам — автоматически «нет в антике» не отличить
    от опечатки в имени. Возвращает имена, у которых пометка встала."""
    done = []
    for n in names:
        n = (n or "").strip()
        if not n:
            continue
        cur = conn.execute("UPDATE accounts SET new_profile=?, updated_at=? WHERE name=?",
                           (1 if flag else 0, now or _now(), n))
        if cur.rowcount:
            log_event(conn, n, "note", "помечен как новый профиль — создастся при выдаче" if flag
                      else "пометка «новый профиль» снята", now)
            done.append(n)
    return done


def cancel_request(conn, name: str, now: str | None = None) -> int:
    """Отменяет ПЕНДИНГ-заявку на замену (снимает request, ставит status='cancelled').
    Аккаунт и его профиль не трогает. Возвращает 1, если заявка была, иначе 0."""
    cur = conn.execute(
        "UPDATE accounts SET request=NULL, status='cancelled', updated_at=? "
        "WHERE name=? AND (request='requested' OR status='requested')",
        (now or _now(), name),
    )
    if cur.rowcount:
        repl_finish(conn, name, "cancelled", now)
        log_event(conn, name, "cancelled", "", now)
    return cur.rowcount


def delete_request(conn, name: str, now: str | None = None) -> str | None:
    """«Удалить заявку» (для ошибочных/мусорных заявок, напр. из-за опечатки).

    Срабатывает на пендинг-заявке — по request='requested' ИЛИ status='requested'
    (панель показывает «ждёт выдачи» по status; бывают аккаунты со status без
    request — импорт/сид — их тоже надо уметь удалять):
      * если за именем НЕТ реального профиля (нет cloud_id/profile_id) — строку
        удаляем целиком вместе с её открытой записью журнала (чистим мусор);
      * если профиль реальный — заявку только ОТМЕНЯЕМ (профиль не трогаем).
    Возвращает 'deleted' | 'cancelled' | None (если это не пендинг-заявка)."""
    name = (name or "").strip()
    if not name:
        return None
    row = conn.execute(
        "SELECT cloud_id, profile_id FROM accounts "
        "WHERE name=? AND (request='requested' OR status='requested')",
        (name,)).fetchone()
    if not row:
        return None
    if not (row["cloud_id"] or row["profile_id"]):
        # чистая заявка без профиля — удаляем строку и её незавершённый журнал
        conn.execute("DELETE FROM replacements WHERE name=? AND finished_at IS NULL", (name,))
        conn.execute("DELETE FROM accounts WHERE name=?", (name,))
        log_event(conn, name, "deleted", "", now)
        return "deleted"
    cancel_request(conn, name, now)
    return "cancelled"


def remove_from_board(conn, name: str, now: str | None = None) -> str | None:
    """«Удалить заявку» из панели при ЛЮБОМ статусе (не только пендинг):
      * нет реального профиля (мусорная строка) → удаляем строку и журнал целиком;
      * реальный профиль → снимаем привязку к заявителю (request/requested_by/
        requested_chat=NULL), закрываем открытую запись журнала; аккаунт, креды и
        профиль остаются (видны на «Аккаунтах»). Статус 'requested' сбрасываем,
        прочие (ok/failed/…) не трогаем.
    Возвращает 'deleted' | 'unlinked' | None (если аккаунта нет)."""
    name = (name or "").strip()
    if not name:
        return None
    row = conn.execute(
        "SELECT cloud_id, profile_id FROM accounts WHERE name=?", (name,)).fetchone()
    if not row:
        return None
    now = now or _now()
    if not (row["cloud_id"] or row["profile_id"]):
        conn.execute("DELETE FROM replacements WHERE name=?", (name,))
        conn.execute("DELETE FROM accounts WHERE name=?", (name,))
        log_event(conn, name, "deleted", "снята заявка", now)
        return "deleted"
    conn.execute(
        "UPDATE accounts SET request=NULL, requested_by=NULL, requested_chat=NULL, "
        "status=CASE WHEN status='requested' THEN NULL ELSE status END, updated_at=? "
        "WHERE name=?", (now, name))
    repl_finish(conn, name, "removed", now)
    log_event(conn, name, "unlinked", "снят с доски заявок", now)
    return "unlinked"


def pending_requests(conn) -> list[dict]:
    """Заявки на замену, ожидающие выдачи кредов (request='requested').
    Пустые имена не показываем (мусорные строки)."""
    rows = conn.execute(
        "SELECT * FROM accounts WHERE request='requested' AND TRIM(name) != '' ORDER BY name"
    ).fetchall()
    return [dict(r) for r in rows]


def set_role(conn, chat_id: str, role: str) -> None:
    """Назначает роль (admin/issuer/user) chat_id (добавление доступа из бота)."""
    conn.execute(
        "INSERT INTO roles(chat_id, role) VALUES(?, ?) "
        "ON CONFLICT(chat_id) DO UPDATE SET role=excluded.role",
        (str(chat_id), role),
    )


def remove_role(conn, chat_id: str) -> int:
    """Снимает доступ chat_id. Возвращает число удалённых строк."""
    return conn.execute("DELETE FROM roles WHERE chat_id=?", (str(chat_id),)).rowcount


def list_roles(conn) -> list[dict]:
    return [dict(r) for r in
            conn.execute("SELECT chat_id, role FROM roles ORDER BY role, chat_id").fetchall()]


def set_contact(conn, username: str, chat_id: str) -> None:
    """Запоминает @username → chat_id (узнаём, когда человек пишет боту).
    Нужно, чтобы доставлять уведомления тем, кому доступ выдан по @username."""
    conn.execute(
        "INSERT INTO contacts(username, chat_id) VALUES(?, ?) "
        "ON CONFLICT(username) DO UPDATE SET chat_id=excluded.chat_id",
        (str(username), str(chat_id)),
    )


def get_contact_chat_id(conn, username: str) -> str | None:
    row = conn.execute(
        "SELECT chat_id FROM contacts WHERE username=?", (str(username),)).fetchone()
    return row["chat_id"] if row else None


def usernames_for_chat_id(conn, chat_id: str) -> list[str]:
    """Все @username, привязанные к этому chat_id (обратный поиск по contacts)."""
    rows = conn.execute(
        "SELECT username FROM contacts WHERE chat_id=?", (str(chat_id),)).fetchall()
    return [r["username"] for r in rows]


def list_contacts(conn) -> dict[str, str]:
    """Все привязки {username: chat_id}."""
    return {r["username"]: r["chat_id"]
            for r in conn.execute("SELECT username, chat_id FROM contacts").fetchall()}


def set_name(conn, chat_id, name: str) -> None:
    """Запоминает отображаемое имя из ТГ-профиля по chat_id (для показа вместо @ника).
    Только для отображения — на выдачу доступа/роли не влияет."""
    name = (name or "").strip()
    if not name:
        return
    conn.execute(
        "INSERT INTO names(chat_id, name) VALUES(?, ?) "
        "ON CONFLICT(chat_id) DO UPDATE SET name=excluded.name",
        (str(chat_id), name),
    )


def get_name(conn, chat_id) -> str | None:
    row = conn.execute("SELECT name FROM names WHERE chat_id=?", (str(chat_id),)).fetchone()
    return row["name"] if row else None


def list_names(conn) -> dict[str, str]:
    """Все имена {chat_id: name}."""
    return {r["chat_id"]: r["name"]
            for r in conn.execute("SELECT chat_id, name FROM names").fetchall()}


def set_nick(conn, chat_id, nick: str) -> None:
    """Задаёт ник сотрудника в антике (по нему матчим его папки). Пустой — сбрасывает."""
    nick = (nick or "").strip()
    if not nick:
        conn.execute("DELETE FROM nicks WHERE chat_id=?", (str(chat_id),))
        return
    conn.execute(
        "INSERT INTO nicks(chat_id, nick) VALUES(?, ?) "
        "ON CONFLICT(chat_id) DO UPDATE SET nick=excluded.nick",
        (str(chat_id), nick),
    )


def get_nick(conn, chat_id) -> str | None:
    row = conn.execute("SELECT nick FROM nicks WHERE chat_id=?", (str(chat_id),)).fetchone()
    return row["nick"] if row else None


def delete_account(conn, name: str) -> int:
    """Удаляет строку аккаунта из БД (из очереди/учёта). Профиль в Undetectable
    НЕ трогает. Возвращает число удалённых строк (0/1)."""
    return conn.execute("DELETE FROM accounts WHERE name=?", (name,)).rowcount


def accounts_for_requester(conn, chat_id: str) -> list[dict]:
    """Аккаунты, замену которых запрашивал этот chat_id (для «Мои заявки»)."""
    rows = conn.execute(
        "SELECT * FROM accounts WHERE requested_chat=? ORDER BY updated_at DESC",
        (str(chat_id),),
    ).fetchall()
    return [dict(r) for r in rows]


class LoginTakenError(Exception):
    """Логин уже выдан ДРУГОМУ аккаунту. Один VK-аккаунт в двух строках = два профиля
    логинятся в него параллельно (VK видит две сессии), а куки по логину ложатся в обе
    копии. Поэтому повторную выдачу того же логина запрещаем."""

    def __init__(self, login: str, owners: list[str]):
        self.login = login
        self.owners = list(owners)
        super().__init__(f"логин {login} уже выдан: {', '.join(self.owners)}")


def is_removed(row: dict) -> bool:
    """Аккаунт снят с учёта: status=deleted и его НЕ добавляют заново (action=create —
    так восстанавливает «добавить»/импорт). Восстанавливаемая строка — живая: логин
    держит, куки ей нужны, осколком не считается. Хвост старой замены (replace) у
    удалённой строки восстановлением не считаем. Одно правило для выдачи логинов,
    сверки осколков и загрузки куков."""
    status = (row.get("status") or "").strip().lower()
    action = (row.get("action") or "").strip().lower()
    return status == "deleted" and action != "create"


def _holds_login(status, request, action=None) -> bool:
    """Держит ли строка свой логин «за собой». НЕ держат: снятые с учёта аккаунты
    (is_removed) и пендинг-заявки — там в vk_login старый, уже мёртвый логин или
    черновик выдающего, а не выданный живой аккаунт. Иначе черновик или удалённая
    строка блокировали бы законную выдачу и давали ложные «дубли» в сверке. «Ждёт
    выдачи» — как и везде в коде: request='requested' ИЛИ status='requested'."""
    if is_removed({"status": status, "action": action}):
        return False
    return (status or "") != "requested" and (request or "") != "requested"


class LoginIndex:
    """Снимок «кто какой логин держит». Строим ОДИН раз на пачку (одно чтение таблицы)
    и обновляем после каждой записи — без пересканирования таблицы на каждую строку
    (иначе импорт тысяч строк стоил бы O(N²) под блокировкой записи).

    Нормализация логина — cookie_convert._login_key: одна на весь код (и для дублей, и
    для сопоставления куков). Имена — ровно как в базе (без обрезки): «A» и «A » —
    разные строки, и снимок должен совпадать с тем, что реально пишется."""

    def __init__(self, conn, antik=None):
        """antik — снимок антика (worker.AntikSnapshot): строка, чей профиль удалён в
        антике (осколок), логин НЕ держит — профиля нет, вход по ней невозможен, мешать
        выдаче живому аккаунту она не должна. Решаем по строке, прочитанной здесь же
        (под блокировкой записи у вызывающего), а не по заранее собранному списку."""
        self._row: dict[str, tuple[str, bool]] = {}      # имя -> (ключ логина, держит ли)
        self._by_key: dict[str, set[str]] = {}           # ключ -> имена держателей
        for r in conn.execute("SELECT name, vk_login, status, request, action, profile_id, "
                              "cloud_id, held_action FROM accounts"):
            name = r[0] or ""
            holds = _holds_login(r[2], r[3], r[4])
            if holds and antik is not None and antik.is_orphan(
                    {"name": name, "action": r[4] or r[7], "profile_id": r[5], "cloud_id": r[6]}):
                holds = False
            self._set(name, cookie_convert._login_key(r[1]), holds)

    def _set(self, name: str, key: str, holds: bool) -> None:
        old = self._row.get(name)
        if old and old[1] and old[0]:
            self._by_key.get(old[0], set()).discard(name)
        self._row[name] = (key, holds)
        if holds and key:
            self._by_key.setdefault(key, set()).add(name)

    def owners(self, vk_login, exclude_name=None) -> list[str]:
        """Имена ДРУГИХ аккаунтов, которые держат этот логин."""
        key = cookie_convert._login_key(vk_login)
        if not key:
            return []
        return sorted(self._by_key.get(key, set()) - {exclude_name or ""})

    def new_duplicate_owners(self, name, vk_login) -> list[str]:
        """Кто уже держит этот логин — если запись его аккаунту name СОЗДАСТ новый
        дубль. Пусто — писать можно: логин свободен, или name уже держал именно его
        (старый дубль в данных этим не множим, а править/удалять такую строку не
        мешаем — иначе её нельзя было бы даже снять через таблицу)."""
        others = self.owners(vk_login, exclude_name=name)
        if not others:
            return []
        cur = self._row.get(name or "")
        if cur and cur[1] and cur[0] == cookie_convert._login_key(vk_login):
            return []
        return others

    def record(self, name, vk_login) -> None:
        """Строку записали — обновить снимок. Записанная строка всегда держит логин:
        выдача снимает заявку, а «добавить»/импорт пишут её с action=create — даже
        удалённая или ждущая выдачи после этого станет живой."""
        self._set(name or "", cookie_convert._login_key(vk_login), True)

    def release(self, name, vk_login) -> None:
        """Строку записали, но логин она НЕ держит (ставят на удаление): в снимке у неё
        новый логин без «владения», старый тоже освобождён."""
        self._set(name or "", cookie_convert._login_key(vk_login), False)

    def duplicates(self) -> dict[str, list[str]]:
        return {k: sorted(v) for k, v in self._by_key.items() if len(v) > 1}


def lock_writes(conn) -> None:
    """Взять блокировку записи ДО проверки на дубль (BEGIN IMMEDIATE): второй процесс
    (бот/панель) подождёт и прочитает уже свежие данные, а не выдаст тот же логин
    параллельно. Если транзакция уже открыта — блокировка уже наша, повторно не берём.
    Держится до commit: вызывающий не должен ходить в сеть до коммита."""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


def duplicate_logins(conn, antik=None) -> dict[str, list[str]]:
    """Логины, которые держат несколько аккаунтов: {логин: [имена]}. Для сверки.
    antik — снимок антика: осколки (профиль удалён) в дубли не входят."""
    return LoginIndex(conn, antik).duplicates()


def _ensure_login_free(conn, name: str, vk_login: str, idx: LoginIndex | None = None) -> None:
    """LoginTakenError, если запись логина аккаунту name создаст дубль. idx — общий
    снимок пачки (иначе строим на один раз)."""
    lock_writes(conn)
    owners = (idx or LoginIndex(conn)).new_duplicate_owners(name, vk_login)
    if owners:
        raise LoginTakenError(vk_login, owners)


def upsert_accounts_checked(conn, accounts: list[dict], now: str | None = None,
                            skipped: list | None = None, antik=None) -> int:
    """upsert пачки аккаунтов (бот «добавить», импорт из таблицы) с защитой от дублей
    логина. Строку, чей логин уже держит ДРУГОЙ аккаунт, не пишем — она уходит в
    skipped как (имя, [владельцы]); строку, которая уже держала этот логин, обновлять
    можно. Строки без имени пропускаем. Возвращает число записанных.

    Записанная строка в снимке сразу считается держателем логина: даже удалённая или
    ждущая выдачи — раз её пишут (обычно с action=create), она станет живой, и вторая
    строка с тем же логином в той же пачке должна получить отказ. antik — снимок
    антика (см. LoginIndex). Строку с action=delete не проверяем: удаление дубля не
    создаёт, а без этого лишнюю копию нельзя было бы снять через таблицу."""
    lock_writes(conn)
    idx = LoginIndex(conn, antik)
    n = 0
    known = known_names(conn, [a.get("name") for a in accounts])
    for a in accounts:
        name = a.get("name") or ""
        if not name.strip():
            continue
        if not get_account(conn, name):      # точной записи нет: та же с другими пробелами или новая
            name = known[name.strip()]
            a = {**a, "name": name}
        deleting = (a.get("action") or "").strip().lower() == "delete"
        owners = [] if deleting else idx.new_duplicate_owners(name, a.get("vk_login"))
        if owners:
            if skipped is not None:
                skipped.append((name, owners))
            continue
        upsert_account(conn, a, now=now)
        if deleting:                         # строка на удаление логин не держит
            idx.release(name, a.get("vk_login"))
        else:
            idx.record(name, a.get("vk_login"))
        n += 1
    return n


def fulfill_request(conn, name: str, vk_login: str, vk_password: str,
                    now: str | None = None, idx: LoginIndex | None = None) -> int:
    """Выдающий вписывает новые креды под заявку: ставит логин/пароль и action='replace',
    снимает заявку. Возвращает 1, если заявка была (и обновлена), иначе 0.
    LoginTakenError — логин уже выдан другому аккаунту (ничего не меняем).
    Сначала проверяем, что заявка есть: опечатка в имени должна давать «заявка не
    найдена», а не «логин занят». idx — общий снимок логинов на пачку выдач (строй
    один раз под lock_writes): без него на каждую строку читается вся таблица."""
    now = now or _now()
    if not conn.execute("SELECT 1 FROM accounts WHERE name=? AND request='requested'",
                        (name,)).fetchone():
        return 0
    _ensure_login_free(conn, name, vk_login, idx)
    cur = conn.execute(
        "UPDATE accounts SET vk_login=?, vk_password=?, action='replace', attempts=0, "
        "request=NULL, status='fulfilled', updated_at=? WHERE name=? AND request='requested'",
        (vk_login, vk_password, now, name),
    )
    if cur.rowcount:
        if idx is not None:
            idx.record(name, vk_login)
        repl_fulfilled(conn, name, now)
        log_event(conn, name, "fulfilled", "креды выданы", now)
        # уведомление «взято в работу» намеренно НЕ шлём (по просьбе — лишний шум)
    return cur.rowcount


def queue_replacement(conn, name: str, vk_login: str, vk_password: str,
                      now: str | None = None, idx: LoginIndex | None = None) -> bool:
    """Прямая пакетная замена: вписывает креды и ставит action='replace' СРАЗУ,
    без требования заранее созданной заявки (в отличие от fulfill_request).
    Создаёт строку, если её нет. Существующие requested_by/requested_chat не трогает
    — если заявка была, сотрудник получит уведомление как обычно.
    Пустое имя игнорируется (возвращает False).
    LoginTakenError — логин уже выдан другому аккаунту (строку не создаём/не меняем).
    idx — общий снимок логинов на пачку (см. fulfill_request)."""
    name = (name or "").strip()
    if not name:
        return False
    now = now or _now()
    _ensure_login_free(conn, name, vk_login, idx)
    conn.execute("INSERT OR IGNORE INTO accounts (name, updated_at) VALUES (?, ?)", (name, now))
    conn.execute(
        "UPDATE accounts SET vk_login=?, vk_password=?, action='replace', attempts=0, "
        "request=NULL, status='fulfilled', updated_at=? WHERE name=?",
        (vk_login, vk_password, now, name),
    )
    if idx is not None:
        idx.record(name, vk_login)
    repl_fulfilled(conn, name, now)
    log_event(conn, name, "fulfilled", "пакетная замена", now)
    # уведомление «взято в работу» намеренно НЕ шлём (по просьбе — лишний шум)
    return True


def save_draft(conn, name: str, login: str, password: str, clear: bool = False) -> int:
    """Черновик кредов для ПЕНДИНГ-заявки (request='requested'): пишет vk_login/
    vk_password, НЕ запуская выдачу (action не трогаем, updated_at не меняем —
    чтобы не шуметь). Нужно, чтобы введённое одним выдающим видели все и оно не
    терялось при закрытии вкладки. Возвращает 1, если заявка была (и обновлена).

    Ограничение request='requested' — защита: черновик не перезапишет креды у
    аккаунтов вне заявки (выданных/в работе).

    Пустое поле НЕ затирает уже сохранённое (COALESCE): если пришёл только логин
    (мид-тайпинг без ':'), ранее введённый пароль не потеряется. clear=True — поле
    стёрли целиком: иначе стёртый логин возвращался и уходил на выдачу. Данные самого
    заменяемого аккаунта (логин ещё прежний) и тогда не трогаем: заявку могут отменить,
    а его пароль больше нигде не хранится. Вернёт 0 — не стёрли."""
    login = (login or "").strip()
    password = (password or "").strip()
    if clear and not login and not password:
        return conn.execute("UPDATE accounts SET vk_login='', vk_password='' "
                            "WHERE name=? AND request='requested' AND old_login IS NOT NULL "
                            "AND COALESCE(vk_login, '') != old_login", (name,)).rowcount
    return conn.execute(
        "UPDATE accounts SET "
        "vk_login    = CASE WHEN ?='' THEN vk_login    ELSE ? END, "
        "vk_password = CASE WHEN ?='' THEN vk_password ELSE ? END "
        "WHERE name=? AND request='requested'",
        (login, login, password, password, name),
    ).rowcount


# --- журнал замен (одна запись на замену) ------------------------------------

def _repl_open(conn, name: str):
    """Открытая (незавершённая) замена профиля или None."""
    return conn.execute(
        "SELECT * FROM replacements WHERE name=? AND finished_at IS NULL ORDER BY id DESC LIMIT 1",
        (name,)).fetchone()


def repl_start(conn, name: str, requested_by=None, requested_chat=None,
               now: str | None = None, reason=None, ticket=None, pos=None) -> None:
    """Открывает запись замены (заявка). Если открытая уже есть — не плодим дубли,
    но АКТУАЛИЗИРУЕМ её под новую заявку.

    Открытой запись остаётся и когда прошлая замена не дошла до входа (капча, неверный
    пароль и т.п. не закрывают журнал). Без обновления новая причина/заявитель терялись
    бы, и статистика банов считала бы старую причину."""
    now = now or _now()
    open_row = _repl_open(conn, name)
    if open_row:
        if open_row["fulfilled_at"]:
            # прошлую уже выдавали — закрываем как вытесненную и открываем новую,
            # иначе две разные замены слиплись бы в одну запись
            conn.execute(
                "UPDATE replacements SET finished_at=?, result='superseded', updated_at=? "
                "WHERE id=?", (now, now, open_row["id"]))
        else:
            # ticket перезаписываем НОВЫМ (не COALESCE): аккаунт перезапросили —
            # значит он переехал в свежую заявку, там его и надо показывать. Место —
            # тоже из новой заявки (прежнее относилось к старой)
            conn.execute(
                "UPDATE replacements SET requested_by=COALESCE(?, requested_by), "
                "requested_chat=COALESCE(?, requested_chat), reason=COALESCE(?, reason), "
                "ticket=COALESCE(?, ticket), req_pos=CASE WHEN ? IS NULL THEN req_pos ELSE ? END, "
                "requested_at=?, updated_at=? WHERE id=?",
                (requested_by, requested_chat, reason, ticket, ticket, pos, now, now, open_row["id"]))
            return
    conn.execute(
        "INSERT INTO replacements(name, requested_by, requested_chat, reason, ticket, req_pos, "
        "requested_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
        (name, requested_by, requested_chat, reason, ticket, pos, now, now))


def repl_fulfilled(conn, name: str, now: str | None = None) -> None:
    """Отмечает выдачу кредов. Если открытой замены нет (проактивная пачка без
    заявки) — создаёт запись сразу с выдачей."""
    now = now or _now()
    r = _repl_open(conn, name)
    if not r:
        conn.execute(
            "INSERT INTO replacements(name, requested_at, fulfilled_at, updated_at) "
            "VALUES(?,?,?,?)", (name, now, now, now))
        return
    conn.execute(
        "UPDATE replacements SET fulfilled_at=COALESCE(fulfilled_at, ?), updated_at=? WHERE id=?",
        (now, now, r["id"]))


def repl_finish(conn, name: str, result: str, now: str | None = None) -> None:
    """Завершает открытую замену (успешный вход или отмена)."""
    r = _repl_open(conn, name)
    if not r:
        return
    now = now or _now()
    conn.execute(
        "UPDATE replacements SET finished_at=?, result=?, updated_at=? WHERE id=?",
        (now, result, now, r["id"]))


def displaced_request(conn, name: str) -> dict | None:
    """Выданная, но не законченная заявка, которую вытеснила новая (ещё не выданная или уже
    отменённая), — если её логин и пароль до сих пор в строке аккаунта. None — вернуть нечего."""
    for r in conn.execute("SELECT * FROM replacements WHERE name=? ORDER BY id DESC", (name,)):
        if not r["fulfilled_at"] and (not r["finished_at"] or r["result"] == "cancelled"):
            continue                            # новые заявки поверх старой
        if r["result"] != "superseded":
            return None
        a = get_account(conn, name) or {}
        login, pwd = (a.get("vk_login") or "").strip(), (a.get("vk_password") or "").strip()
        same = login and pwd and login == (a.get("old_login") or "").strip() and \
            (a.get("old_pw_hash") or "") in ("", pw_print(name, pwd))
        return dict(r) if same else None        # вписали другие данные — это уже новая выдача
    return None


def restart_displaced(conn, name: str, now: str | None = None,
                      idx: "LoginIndex | None" = None) -> bool:
    """Вернуть заявку из displaced_request вместо новой: новая закрывается отменой, прежняя
    снова открыта, и замена идёт с её логином и паролем. Активной остаётся одна."""
    old = displaced_request(conn, name)
    if not old:
        return False
    now = now or _now()
    a = get_account(conn, name)
    _ensure_login_free(conn, name, a["vk_login"], idx)      # отказ — до любых записей
    repl_finish(conn, name, "cancelled", now)
    # время заявки — новое: последней у аккаунта считается заявка с самым поздним (время в
    # базе — до секунды, поэтому строго позже новой, даже если её оформили только что)
    top = conn.execute("SELECT MAX(requested_at) FROM replacements WHERE name=?", (name,)).fetchone()[0]
    at = max(now, (datetime.fromisoformat(top) + timedelta(seconds=1)).isoformat(timespec="seconds"))
    conn.execute("UPDATE replacements SET requested_at=?, fulfilled_at=?, finished_at=NULL, "
                 "result=NULL, updated_at=? WHERE id=?", (at, now, now, old["id"]))
    conn.execute("UPDATE accounts SET requested_by=?, requested_chat=?, reason=?, held_action=NULL "
                 "WHERE name=?", (old["requested_by"], old["requested_chat"], old["reason"], name))
    ticket_msg_watch(conn, old["ticket"], old["requested_chat"], now)
    return queue_replacement(conn, name, a["vk_login"], a["vk_password"], now, idx)


def reopen_cancelled(conn, name: str, now: str | None = None) -> dict | None:
    """Отменённую заявку — снова в ожидание выдачи: тот же сотрудник, причина и номер заявки.
    Возвращает её запись; None — последняя заявка аккаунта не отменённая."""
    r = conn.execute("SELECT * FROM replacements WHERE name=? ORDER BY id DESC LIMIT 1",
                     (name,)).fetchone()
    a = get_account(conn, name) or {}
    if not r or r["result"] != "cancelled" or a.get("status") != "cancelled":
        return None
    now = now or _now()
    conn.execute("UPDATE replacements SET requested_at=?, finished_at=NULL, result=NULL, "
                 "updated_at=? WHERE id=?", (now, now, r["id"]))
    conn.execute("UPDATE accounts SET request='requested', status='requested', action=NULL, "
                 "held_action=NULL, requested_by=?, requested_chat=?, reason=?, updated_at=? "
                 "WHERE name=?", (r["requested_by"], r["requested_chat"], r["reason"], now, name))
    ticket_msg_watch(conn, r["ticket"], r["requested_chat"], now)
    log_event(conn, name, "request", r["requested_by"] or "", now)
    return dict(r)


def replacements_for(conn, name: str) -> list[dict]:
    """История замен профиля, свежие сверху (по одной записи на замену)."""
    return [dict(r) for r in conn.execute(
        "SELECT * FROM replacements WHERE name=? ORDER BY id DESC", (name,)).fetchall()]


def latest_requests(conn) -> dict:
    """{имя: {"at": время, "ticket": id пачки}} по ПОСЛЕДНЕЙ заявке профиля.

    ticket — то, по чему фронт группирует строки в заявки. У старых записей его нет
    (None) — там группировка откатывается на время с точностью до минуты."""
    rows = conn.execute(
        "SELECT name, requested_at, ticket, req_pos FROM replacements "
        "WHERE requested_at IS NOT NULL ORDER BY requested_at, id").fetchall()
    # порядок по возрастанию → последняя запись имени затирает предыдущие
    return {r["name"]: {"at": r["requested_at"], "ticket": r["ticket"], "pos": r["req_pos"]}
            for r in rows}


def latest_requested_at(conn) -> dict:
    """{имя: время последней заявки} из журнала."""
    return {n: v["at"] for n, v in latest_requests(conn).items()}


def count_fulfilled_since(conn, since_iso: str) -> int:
    """Сколько замен ВЫДАНО (креды вписаны) начиная с since_iso — по fulfilled_at,
    независимо от итога входа. Именно момент выдачи, а не завершения логина."""
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM replacements "
        "WHERE fulfilled_at IS NOT NULL AND fulfilled_at >= ?",
        (since_iso,)).fetchone()
    return row["c"]


def reasons_since(conn, since_iso: str | None = None) -> list[dict]:
    """Разбивка замен по причине (для статистики банов). Опц. фильтр по requested_at.
    Возвращает [{reason, count}] (больше сверху); reason=None → «без причины»."""
    if since_iso:
        rows = conn.execute(
            "SELECT reason, COUNT(*) AS count FROM replacements "
            "WHERE requested_at IS NOT NULL AND requested_at >= ? "
            "GROUP BY reason ORDER BY count DESC", (since_iso,)).fetchall()
    else:
        rows = conn.execute(
            "SELECT reason, COUNT(*) AS count FROM replacements "
            "GROUP BY reason ORDER BY count DESC").fetchall()
    return [{"reason": r["reason"], "count": r["count"]} for r in rows]


def count_requested_since(conn, since_iso: str) -> int:
    """Сколько замен ЗАПРОШЕНО начиная с since_iso (по requested_at)."""
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM replacements "
        "WHERE requested_at IS NOT NULL AND requested_at >= ?", (since_iso,)).fetchone()
    return row["c"]


def replacements_folders(conn, since_iso: str | None = None) -> list[dict]:
    """Замены вместе с ПАПКОЙ аккаунта — для статистики по клиентам.

    Клиента определяет папка (в имени «A.B.C» номер B — это пачка, а папка у пачки
    своя на каждого клиента), поэтому джойним журнал замен с аккаунтами.

    Папка берётся ТЕКУЩАЯ: в журнале замен её нет. Если аккаунт потом переехал в
    папку другого клиента, его прошлые замены посчитаются на новом — для отчёта
    «сколько меняем по клиентам» это приемлемо, полная история потребовала бы
    хранить папку в самой записи замены."""
    q = ("SELECT COALESCE(a.folder, '') AS folder, r.requested_at AS requested_at, "
         "r.fulfilled_at AS fulfilled_at, r.result AS result "
         "FROM replacements r LEFT JOIN accounts a ON a.name = r.name "
         "WHERE r.requested_at IS NOT NULL")
    args: tuple = ()
    if since_iso:
        q += " AND r.requested_at >= ?"
        args = (since_iso,)
    return [dict(r) for r in conn.execute(q, args).fetchall()]


def load_by_requester(conn) -> list[dict]:
    """Число замен по каждому заявителю (для «нагрузка по сотрудникам»), больше сверху."""
    return [dict(r) for r in conn.execute(
        "SELECT requested_chat AS chat, COUNT(*) AS count, MAX(requested_by) AS by_ "
        "FROM replacements WHERE requested_chat IS NOT NULL AND requested_chat != '' "
        "GROUP BY requested_chat ORDER BY count DESC").fetchall()]


def accounts_needing_login(conn) -> list[dict]:
    """Профили, пересозданные/созданные, но ещё не залогиненные (кандидаты на вход)."""
    placeholders = ",".join("?" * len(NEEDS_LOGIN_STATUSES))
    rows = conn.execute(
        f"SELECT * FROM accounts WHERE status IN ({placeholders}) "
        f"AND (action IS NULL OR action='') "
        # замена прервана на полпути — профиль ещё старый или чужой, входить в него нельзя
        f"AND (held_action IS NULL OR held_action='') "
        f"AND vk_login IS NOT NULL AND vk_login != '' "      # без кредов не логиним
        f"AND vk_password IS NOT NULL AND vk_password != '' "
        f"ORDER BY updated_at",
        NEEDS_LOGIN_STATUSES,
    ).fetchall()
    return by_request(conn, [dict(r) for r in rows])


def by_request(conn, accounts: list[dict]) -> list[dict]:
    """Очередь строго по заявкам: раньше подали заявку — раньше вся она и обрабатывается,
    внутри заявки — в том порядке, как имена вписали (как на сайте). Повтор после сбоя
    возвращается на своё место в заявке, а не в хвост. Выдали без заявки — место по
    времени выдачи; журнала нет вовсе — после всех, в прежнем порядке."""
    if len(accounts) < 2:
        return accounts
    place, began = {}, {}
    for r in conn.execute("SELECT id, name, requested_at, ticket, req_pos FROM replacements "
                          "WHERE requested_at IS NOT NULL ORDER BY requested_at, id"):
        key = r["ticket"] or f"#{r['id']}"
        began.setdefault(key, (r["requested_at"], r["id"]))     # начало заявки — первая её строка
        place[r["name"]] = (key, r["req_pos"] if r["req_pos"] is not None else 10**9, r["id"])
    last = (("~",), 0, 0)                                        # «~» больше любой даты
    def key(a):
        p = place.get(a["name"])
        return (began[p[0]], p[1], p[2]) if p else last
    return sorted(accounts, key=key)


# --- Телеграм: группы и клиенты ----------------------------------------------
# Файлы (session/json) живут на диске, здесь только учёт: чья группа, какие в ней
# клиенты и всё ли у клиента на месте. Путь к файлам собирает tg_store по этим же
# данным — из браузера путь не приходит никогда.

def tg_add_group(conn, number: int, owner=None, title: str = "",
                 now: str | None = None) -> int:
    """Заводит группу. Вернёт id. Дубль номера у ТОГО ЖЕ сотрудника — ValueError.

    title — название пачки, необязательное: оно для людей, а сопоставление
    аккаунтов с группой идёт по номеру."""
    now = now or _now()
    who = tg_norm_owner(owner)
    if tg_find_group(conn, int(number), who):
        raise ValueError(f"группа {number} у этого сотрудника уже есть")
    cur = conn.execute(
        "INSERT INTO tg_groups(number, title, owner, created_at) VALUES(?,?,?,?)",
        (int(number), (title or "").strip() or None, who, now))
    conn.commit()
    return int(cur.lastrowid)


def tg_set_title(conn, group_id: int, title: str) -> None:
    """Переименовывает пачку. Папку на диске двигает вызывающий (tg_store)."""
    conn.execute("UPDATE tg_groups SET title=? WHERE id=?",
                 ((title or "").strip() or None, int(group_id)))
    conn.commit()


def tg_norm_owner(owner) -> str | None:
    """Ник владельца в едином виде: строчными, без «@». Пусто → None (ничья пачка).

    Сравнение с названиями папок идёт без учёта регистра («Рилликс 4» ↔ «рилликс»),
    поэтому храним уже нормализованным — иначе «Рилликс» и «рилликс» стали бы
    двумя разными владельцами."""
    w = ("" if owner is None else str(owner)).strip().lstrip("@").lower()
    return w or None


def tg_find_group(conn, number: int, owner=None) -> dict | None:
    """Группа с таким номером у этого сотрудника (owner=None — ничья группа)."""
    who = tg_norm_owner(owner)
    row = conn.execute(
        "SELECT * FROM tg_groups WHERE number=? AND owner IS ?", (int(number), who)).fetchone()
    return dict(row) if row else None


def tg_get_group(conn, group_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM tg_groups WHERE id=?", (int(group_id),)).fetchone()
    return dict(row) if row else None


# Итоги проверки, при которых аккаунт считается проблемным (страница делит так же).
TG_CHECK_BAD = ("dead", "banned", "config", "files", "network", "flood", "error")


def tg_groups(conn, owner=None) -> list[dict]:
    """Группы: все, либо только этого сотрудника (по нику). С числом клиентов и
    числом проблемных среди них: файлы не в порядке или проверка сессии не прошла."""
    bad = ",".join("'%s'" % s for s in TG_CHECK_BAD)
    sql = ("SELECT g.*, (SELECT COUNT(*) FROM tg_clients c WHERE c.group_id=g.id) AS clients, "
           "(SELECT COUNT(*) FROM tg_clients c WHERE c.group_id=g.id "
           f" AND (c.status!='ready' OR c.check_state IN ({bad}) "
           # спамблок — тоже проблема: писать с аккаунта нельзя (tg_info — JSON от json.dumps)
           """ OR (c.check_state='alive' AND c.tg_info LIKE '%"spam": "limited"%'))) AS problems """
           "FROM tg_groups g")
    args: tuple = ()
    who = tg_norm_owner(owner)
    if who:
        sql += " WHERE g.owner=?"
        args = (who,)
    sql += " ORDER BY g.owner IS NULL DESC, g.number"
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def tg_assign_group(conn, group_id: int, owner, now: str | None = None) -> dict:
    """Меняет владельца группы (ник). Занятый номер у нового — ValueError.
    Файлы двигает вызывающий (tg_store): БД не знает про диск."""
    g = tg_get_group(conn, group_id)
    if not g:
        raise ValueError("группа не найдена")
    who = tg_norm_owner(owner)
    if who == g["owner"]:
        return g
    if who is not None and tg_find_group(conn, g["number"], who):
        raise ValueError(f"у сотрудника уже есть группа {g['number']}")
    conn.execute("UPDATE tg_groups SET owner=? WHERE id=?", (who, int(group_id)))
    conn.commit()
    return tg_get_group(conn, group_id)


def tg_delete_group(conn, group_id: int) -> None:
    """Удаляет группу вместе с записями клиентов. Файлы удаляет вызывающий."""
    conn.execute("DELETE FROM tg_clients WHERE group_id=?", (int(group_id),))
    conn.execute("DELETE FROM tg_groups WHERE id=?", (int(group_id),))
    conn.commit()


def tg_upsert_client(conn, group_id: int, name: str, status: str = "ready",
                     error: str = "", now: str | None = None,
                     reset_check: bool = False) -> int:
    """Заводит клиента или обновляет его состояние. Вернёт id.

    reset_check — забыть итог прошлой проверки сессии: файл сессии заменили, и
    «жива, проверено вчера» относилось бы уже не к нему."""
    now = now or _now()
    name = (name or "").strip()
    # Сравниваем без учёта регистра: на диске Windows «Васич» и «ВасИч» — одна и та
    # же папка, и вторая загрузка молча затёрла бы файлы первой, оставив в базе
    # два «разных» аккаунта. Сравнение в Python, а не через lower() в SQL: тот
    # понимает только латиницу. Имя при этом обновляем на присланное.
    key = name.casefold()
    row = next((r for r in conn.execute(
        "SELECT id, name FROM tg_clients WHERE group_id=?", (int(group_id),))
        if (r["name"] or "").casefold() == key), None)
    if row:
        conn.execute("UPDATE tg_clients SET name=?, status=?, error=?, updated_at=? WHERE id=?",
                     (name, status, error or None, now, row["id"]))
        if reset_check:
            conn.execute("UPDATE tg_clients SET check_state=NULL, check_text=NULL, "
                         "checked_at=NULL, tg_info=NULL WHERE id=?", (row["id"],))
        conn.commit()
        return int(row["id"])
    cur = conn.execute(
        "INSERT INTO tg_clients(group_id, name, status, error, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?)", (int(group_id), name, status, error or None, now, now))
    conn.commit()
    return int(cur.lastrowid)


def tg_clients(conn, group_id: int) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM tg_clients WHERE group_id=? ORDER BY name", (int(group_id),)).fetchall()]


def tg_get_client(conn, client_id: int) -> dict | None:
    """Клиент вместе с номером группы и её владельцем — этого хватает и для
    проверки прав, и для сборки пути к файлам."""
    row = conn.execute(
        "SELECT c.*, g.number AS group_number, g.owner AS group_owner, "
        "       g.title AS group_title "
        "FROM tg_clients c JOIN tg_groups g ON g.id=c.group_id WHERE c.id=?",
        (int(client_id),)).fetchone()
    return dict(row) if row else None


def tg_all_clients(conn) -> list[dict]:
    """Аккаунты всех групп — в том же виде, что tg_get_client."""
    return [dict(r) for r in conn.execute(
        "SELECT c.*, g.number AS group_number, g.owner AS group_owner, "
        "       g.title AS group_title "
        "FROM tg_clients c JOIN tg_groups g ON g.id=c.group_id ORDER BY c.name").fetchall()]


def tg_move_client(conn, client_id: int, group_id: int) -> None:
    """Переписывает аккаунт в другую группу. Файлы двигает вызывающий (tg_store)."""
    conn.execute("UPDATE tg_clients SET group_id=?, updated_at=? WHERE id=?",
                 (int(group_id), _now(), int(client_id)))
    conn.commit()


def tg_delete_client(conn, client_id: int) -> None:
    conn.execute("DELETE FROM tg_clients WHERE id=?", (int(client_id),))
    conn.commit()


def tg_set_check(conn, client_id: int, state: str, text: str = "", info: dict | None = None,
                 now: str | None = None) -> None:
    """Запоминает итог проверки сессии. info — что вернул Telegram (без телефона).
    Спамблок спрашивает только проверка, вход в антике знает только своя задача:
    чего в info нет, то у аккаунта остаётся прежним; что есть (хоть None) — заменяется."""
    if info:
        if "spam" in info:
            info = {**info, "spam_at": now or _now()}
        row = conn.execute("SELECT tg_info FROM tg_clients WHERE id=?", (int(client_id),)).fetchone()
        try:
            old = json.loads(row[0]) if row and row[0] else {}
        except ValueError:
            old = {}
        if isinstance(old, dict):
            info = {**old, **info}
    conn.execute(
        "UPDATE tg_clients SET check_state=?, check_text=?, checked_at=?, "
        "tg_info=COALESCE(?, tg_info) WHERE id=?",
        (state, text or None, now or _now(),
         json.dumps(info, ensure_ascii=False) if info else None, int(client_id)))
    conn.commit()


def tg_merge_info(conn, client_id: int, info: dict) -> None:
    """Дописывает в tg_info аккаунта (None — убрать ключ), не трогая итог проверки:
    неудачный вход в антике ничего не говорит о самой сессии."""
    row = conn.execute("SELECT tg_info FROM tg_clients WHERE id=?", (int(client_id),)).fetchone()
    if not row:
        return
    try:
        old = json.loads(row[0]) if row[0] else {}
    except ValueError:
        old = {}
    new = dict(old) if isinstance(old, dict) else {}
    for key, value in info.items():
        if value is None:
            new.pop(key, None)
        else:
            new[key] = value
    conn.execute("UPDATE tg_clients SET tg_info=? WHERE id=?",
                 (json.dumps(new, ensure_ascii=False), int(client_id)))
    conn.commit()


def tg_antik_failed(conn, client_id: int, result: dict, now: str | None = None) -> None:
    """Вход в антике не удался — помним у аккаунта, чтобы в списке не висело старое
    «вошёл». untouched — до подтверждения QR (аккаунт не тронут); иначе исход
    неизвестен: Telegram мог вход и принять."""
    tg_merge_info(conn, client_id, {"antik_fail": {
        "at": now or _now(),
        "message": str((result or {}).get("message") or "ошибка")[:300],
        "untouched": (result or {}).get("stage") == "preflight"}})


# --- Телеграм: фоновые задачи ---------------------------------------------------
# Постановка и учёт. Исполняет задачи tg_jobs.Runner — БД не знает, что именно
# делается с аккаунтом, она хранит очередь и итог по каждому.

TG_JOB_ACTIVE = ("queued", "running")


def _tg_job_view(row) -> dict:
    d = dict(row)
    try:
        d["params"] = json.loads(d.get("params") or "{}")
    except ValueError:
        d["params"] = {}
    return d


def _tg_item_view(row) -> dict:
    d = dict(row)
    for key in ("result", "params"):
        try:
            d[key] = json.loads(d.get(key) or "{}")
        except ValueError:
            d[key] = {}
    return d


def tg_job_create(conn, kind: str, items: list[tuple], params: dict | None = None,
                  by: str = "", now: str | None = None) -> int:
    """Ставит задачу в очередь. items — [(id аккаунта, имя)] или, если у каждого
    аккаунта своё задание, [(id, имя, {…})]. Вернёт id задачи."""
    if not items:
        raise ValueError("в задаче нет аккаунтов")
    now = now or _now()
    cur = conn.execute(
        "INSERT INTO tg_jobs(kind, status, params, created_by, created_at) VALUES(?,?,?,?,?)",
        (kind, "queued", json.dumps(params or {}, ensure_ascii=False), str(by or ""), now))
    job_id = int(cur.lastrowid)
    conn.executemany(
        "INSERT INTO tg_job_items(job_id, client_id, name, status, params) "
        "VALUES(?,?,?,'queued',?)",
        [(job_id, int(it[0]), it[1],
          json.dumps(it[2], ensure_ascii=False) if len(it) > 2 and it[2] else None)
         for it in items])
    conn.commit()
    return job_id


def tg_job_get(conn, job_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM tg_jobs WHERE id=?", (int(job_id),)).fetchone()
    if not row:
        return None
    job = _tg_job_view(row)
    job["counts"] = {r["status"]: r["n"] for r in conn.execute(
        "SELECT status, COUNT(*) AS n FROM tg_job_items WHERE job_id=? GROUP BY status",
        (int(job_id),))}
    job["total"] = sum(job["counts"].values())
    # Проверка прошла, но @SpamBot сказал «ограничен»: в полосе это не «в порядке».
    job["spam"] = conn.execute(
        "SELECT COUNT(*) FROM tg_job_items WHERE job_id=? AND status='ok' AND result LIKE ?",
        (int(job_id), '%"spam": "limited"%')).fetchone()[0]
    if job["total"] == 1:
        # задача на один аккаунт: итог — прямо в полосе, без «подробнее»
        it = _tg_item_view(conn.execute(
            "SELECT name, status, result FROM tg_job_items WHERE job_id=?", (int(job_id),)).fetchone())
        r = it.get("result") or {}
        job["single"] = {"name": it.get("name") or "", "status": it.get("status"),
                         "result": {k: r[k] for k in ("state", "stage", "message", "already",
                                                      "created", "note", "spam", "spam_until",
                                                      "username") if k in r}}
    return job


def tg_jobs_recent(conn, limit: int = 20) -> list[dict]:
    """Последние задачи, новые сверху, со счётчиками по аккаунтам."""
    ids = [r["id"] for r in conn.execute(
        "SELECT id FROM tg_jobs ORDER BY id DESC LIMIT ?", (int(limit),))]
    return [tg_job_get(conn, i) for i in ids]


def tg_job_items(conn, job_id: int) -> list[dict]:
    return [_tg_item_view(r) for r in conn.execute(
        "SELECT * FROM tg_job_items WHERE job_id=? ORDER BY id", (int(job_id),))]


def tg_job_next(conn) -> dict | None:
    """Самая старая задача в очереди — задачи идут строго по одной."""
    row = conn.execute(
        "SELECT * FROM tg_jobs WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
    return _tg_job_view(row) if row else None


def tg_job_start(conn, job_id: int, now: str | None = None) -> bool:
    """queued → running. False, если задачу успели отменить."""
    cur = conn.execute("UPDATE tg_jobs SET status='running', started_at=? "
                       "WHERE id=? AND status='queued'", (now or _now(), int(job_id)))
    conn.commit()
    return cur.rowcount == 1


def tg_job_finish(conn, job_id: int, status: str, now: str | None = None,
                  reason: str = "") -> None:
    """Закрывает задачу, не оставляя в ней ничего «в работе» и «в очереди».

    Что не успели начать — пропущено, с причиной (reason — своя причина вместо
    обычной: например, из-за какого аккаунта задачу остановили). Аккаунт,
    оставшийся «в работе» (исполнитель упал или сайт остановили посреди операции),
    помечается отдельно: по нему исход НЕИЗВЕСТЕН — операция могла и пройти, и
    человек должен это видеть.
    """
    now = now or _now()
    kind = conn.execute("SELECT kind FROM tg_jobs WHERE id=?", (int(job_id),)).fetchone()
    if kind and kind[0] == "antik":
        for r in conn.execute("SELECT client_id FROM tg_job_items WHERE job_id=? AND "
                              "status='running'", (int(job_id),)).fetchall():
            if r[0] is not None:
                tg_antik_failed(conn, r[0], {"message": "вход оборвался — исход неизвестен, "
                                                        "проверьте профиль"}, now)
    reason = reason or {"cancelled": "задача отменена",
                        "interrupted": "задача прервана до этого аккаунта",
                        "halted": "задача остановлена до этого аккаунта",
                        }.get(status, "не выполнялось")
    conn.execute(
        "UPDATE tg_job_items SET status='failed', result=?, finished_at=? "
        "WHERE job_id=? AND status='running'",
        (json.dumps({"state": "interrupted",
                     "message": "операция оборвалась — исход неизвестен, проверьте аккаунт"},
                    ensure_ascii=False), now, int(job_id)))
    conn.execute(
        "UPDATE tg_job_items SET status='skipped', result=?, finished_at=? "
        "WHERE job_id=? AND status='queued'",
        (json.dumps({"message": reason}, ensure_ascii=False), now, int(job_id)))
    conn.execute("UPDATE tg_jobs SET status=?, finished_at=? WHERE id=?",
                 (status, now, int(job_id)))
    conn.commit()


def tg_job_cancel(conn, job_id: int, now: str | None = None) -> str:
    """Отмена. Задача в очереди отменяется сразу; идущая — после текущего аккаунта
    (операцию над аккаунтом посередине не рвём). Вернёт новое состояние или ""."""
    # Обе правки — условные UPDATE, а не «прочитал статус, потом записал»: между
    # чтением и записью исполнитель мог взять задачу в работу, и мы бы ответили
    # «отменена» про задачу, которая спокойно дошла бы до конца.
    cur = conn.execute("UPDATE tg_jobs SET status='cancelled' WHERE id=? AND status='queued'",
                       (int(job_id),))
    if cur.rowcount == 1:
        tg_job_finish(conn, job_id, "cancelled", now)
        return "cancelled"
    cur = conn.execute("UPDATE tg_jobs SET cancel=1 WHERE id=? AND status='running'",
                       (int(job_id),))
    conn.commit()
    return "cancelling" if cur.rowcount == 1 else ""


def tg_job_cancel_requested(conn, job_id: int) -> bool:
    row = conn.execute("SELECT cancel FROM tg_jobs WHERE id=?", (int(job_id),)).fetchone()
    return bool(row and row["cancel"])


def tg_job_item_start(conn, item_id: int, now: str | None = None) -> None:
    conn.execute("UPDATE tg_job_items SET status='running', started_at=? WHERE id=?",
                 (now or _now(), int(item_id)))
    conn.commit()


def tg_job_item_finish(conn, item_id: int, status: str, result: dict | None = None,
                       now: str | None = None) -> None:
    conn.execute("UPDATE tg_job_items SET status=?, result=?, finished_at=? WHERE id=?",
                 (status, json.dumps(result or {}, ensure_ascii=False), now or _now(),
                  int(item_id)))
    conn.commit()


def tg_jobs_recover(conn, now: str | None = None) -> int:
    """После перезапуска сайта: задачи, оставшиеся «идущими», исполнять уже некому.

    Помечаем их прерванными, а аккаунт, на котором оборвалось, — отдельно: по нему
    исход НЕИЗВЕСТЕН (операция могла и пройти), и человек должен это видеть."""
    now = now or _now()
    ids = [r["id"] for r in conn.execute("SELECT id FROM tg_jobs WHERE status='running'")]
    for job_id in ids:
        tg_job_finish(conn, job_id, "interrupted", now)
    return len(ids)


def tg_busy_clients(conn, group_id: int | None = None) -> set[int]:
    """Аккаунты, над которыми идёт или ждёт очереди задача. Пока они заняты, их
    файлы нельзя двигать, заменять и удалять."""
    sql = ("SELECT DISTINCT i.client_id FROM tg_job_items i JOIN tg_jobs j ON j.id=i.job_id "
           "WHERE j.status IN ('queued','running') AND i.status IN ('queued','running')")
    args: tuple = ()
    if group_id is not None:
        sql += " AND i.client_id IN (SELECT id FROM tg_clients WHERE group_id=?)"
        args = (int(group_id),)
    return {int(r[0]) for r in conn.execute(sql, args) if r[0] is not None}


# --- Правка профилей VK ---------------------------------------------------------
# Очередь и итоги (таблица vk_edits). Исполняет vk_edit.runner; БД не знает, как
# именно правят страницу.

VK_EDIT_LIVE = ("queued", "running")


def _vk_edit_view(row) -> dict:
    d = dict(row)
    for k in ("params", "result"):
        try:
            d[k] = json.loads(d.get(k) or "{}")
        except ValueError:
            d[k] = {}
    return d


def vk_edit_add(conn, batch: str, items: list[tuple[str, dict]], by: str = "",
                now: str | None = None) -> list[int]:
    """Ставит в очередь: items — [(имя аккаунта, что поменять)]."""
    now = now or _now()
    ids = []
    for name, params in items:
        cur = conn.execute(
            "INSERT INTO vk_edits(batch, name, params, status, created_by, created_at) "
            "VALUES(?,?,?,'queued',?,?)",
            (batch, name, json.dumps(params, ensure_ascii=False), by, now))
        ids.append(cur.lastrowid)
    return ids


def vk_edit_busy(conn) -> set[str]:
    """Аккаунты, у которых правка ждёт очереди или идёт."""
    return {r[0] for r in conn.execute(
        "SELECT DISTINCT name FROM vk_edits WHERE status IN ('queued','running')")}


def vk_edit_next(conn) -> dict | None:
    row = conn.execute("SELECT * FROM vk_edits WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
    return _vk_edit_view(row) if row else None


def vk_edit_queue(conn) -> list[dict]:
    """Вся очередь по порядку: {id, name, proxy} — прокси аккаунта сейчас."""
    return [dict(r) for r in conn.execute(
        "SELECT e.id AS id, e.name AS name, COALESCE(a.proxy,'') AS proxy FROM vk_edits e "
        "LEFT JOIN accounts a ON a.name=e.name WHERE e.status='queued' ORDER BY e.id")]


def vk_edit_get(conn, edit_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM vk_edits WHERE id=?", (int(edit_id),)).fetchone()
    return _vk_edit_view(row) if row else None


def vk_edit_start(conn, edit_id: int, now: str | None = None) -> bool:
    """queued → running. False — строку успели отменить."""
    cur = conn.execute("UPDATE vk_edits SET status='running', started_at=? "
                       "WHERE id=? AND status='queued'", (now or _now(), int(edit_id)))
    return cur.rowcount == 1


def vk_edit_finish(conn, edit_id: int, status: str, result: dict,
                   now: str | None = None) -> None:
    conn.execute("UPDATE vk_edits SET status=?, result=?, finished_at=? WHERE id=?",
                 (status, json.dumps(result, ensure_ascii=False), now or _now(), int(edit_id)))


def vk_edit_cancel(conn, names=None, batch: str | None = None, message: str = "отменено",
                   now: str | None = None, by: str | None = None) -> list[str]:
    """Снимает с очереди ещё не начатые правки: по именам, по отправке или все;
    by — только поставленные этим автором. Идущую не рвём — она закончится сама.
    Вернёт имена снятых."""
    sql, args = "SELECT id, name FROM vk_edits WHERE status='queued'", []
    if by is not None:
        sql += " AND created_by=?"
        args.append(by)
    if names is not None:
        names = list(names)
        if not names:
            return []
        sql += f" AND name IN ({','.join('?' * len(names))})"
        args += names
    if batch is not None:
        sql += " AND batch=?"
        args.append(batch)
    rows = conn.execute(sql, args).fetchall()
    res = json.dumps({"message": message, "stage": "preflight"}, ensure_ascii=False)
    for r in rows:
        conn.execute("UPDATE vk_edits SET status='cancelled', result=?, finished_at=? "
                     "WHERE id=? AND status='queued'", (res, now or _now(), r["id"]))
    return [r["name"] for r in rows]


def vk_edit_latest(conn) -> dict[str, dict]:
    """Последняя правка каждого аккаунта: {имя: строка}."""
    rows = conn.execute("SELECT * FROM vk_edits WHERE id IN "
                        "(SELECT MAX(id) FROM vk_edits GROUP BY name)").fetchall()
    return {r["name"]: _vk_edit_view(r) for r in rows}


def vk_edit_recover(conn, now: str | None = None) -> int:
    """После перезапуска сайта: правку, оставшуюся «идущей», исполнять уже некому.
    Исход по ней НЕИЗВЕСТЕН (часть полей могла сохраниться) — так и пишем.
    Очередь не трогаем: её исполнитель продолжит."""
    res = json.dumps({"message": "правка оборвалась (перезапуск сайта) — исход неизвестен, "
                                 "проверьте профиль", "stage": "steps"}, ensure_ascii=False)
    cur = conn.execute("UPDATE vk_edits SET status='failed', result=?, finished_at=? "
                       "WHERE status='running'", (res, now or _now()))
    return cur.rowcount


def vk_edit_live_batches(conn) -> set[str]:
    """Отправки, у которых ещё есть что делать: их фото нужны."""
    return {r[0] for r in conn.execute(
        "SELECT DISTINCT batch FROM vk_edits WHERE status IN ('queued','running')")}
