"""Telegram-бот системы (v1: мониторинг).

Команды:
  /start, /whoami — показать свой chat_id (чтобы добавить в админы/сотрудники)
  /status         — (только админ) сводка по аккаунтам из БД

Конфигурация (секреты — вне репозитория):
  TELEGRAM_BOT_TOKEN  — токен бота (или файл telegram-token.txt в папке проекта)
  TELEGRAM_ADMINS     — chat_id админов через запятую

Зависимость python-telegram-bot импортируется ЛЕНИВО внутри main(), чтобы чистую
логику (роли, сводка) можно было тестировать без установленного пакета.
"""

import asyncio
import json
import logging
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from core.paths import ROOT

# UTF-8 вывод на Windows (cp1251 иначе роняет кириллицу/эмодзи в логах).
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

LOG_FILE = ROOT / "logs" / "bot.log"
LOG_TAIL_LINES = int(os.environ.get("VK_LOG_TAIL_LINES", "50"))
log = logging.getLogger("vkbot")


# Редакция секретов в логах: лог пересылается админу кнопкой «🪵 Логи», поэтому
# в него не должны попадать пароли/креды прокси (даже если кто-то залогирует acc).
_SECRET_PATTERNS = [
    # ip:port:user:pass → прячем user:pass (host:port оставляем для диагностики)
    (re.compile(r"(\d{1,3}(?:\.\d{1,3}){3}:\d+):\S+:\S+"), r"\1:***:***"),
    # type://user:pass@host  → прячем user:pass
    (re.compile(r"(\w+://)[^:/@\s]+:[^@/\s]+@"), r"\1***:***@"),
    # 'vk_password': '...'  и  vk_password=...
    (re.compile(r"('vk_password'\s*:\s*')[^']*(')"), r"\1***\2"),
    (re.compile(r"(vk_password=)\S+"), r"\1***"),
]


class _RedactFilter(logging.Filter):
    """Вырезает похожие на секреты подстроки из текста лог-записи."""
    def filter(self, record) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        red = msg
        for pat, repl in _SECRET_PATTERNS:
            red = pat.sub(repl, red)
        if red != msg:
            record.msg = red
            record.args = ()
        return True


def _setup_logging() -> None:
    """Лог в файл (с ротацией) + в консоль. Чтобы админ видел и мог переслать."""
    if log.handlers:
        return
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    redact = _RedactFilter()
    fh = RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    fh.addFilter(redact)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    sh.addFilter(redact)
    log.addHandler(fh)
    log.addHandler(sh)


def _read_log_tail(n: int) -> list[str] | None:
    try:
        return LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
    except OSError:
        return None


async def _safe_reply(message, text, **kwargs):
    """reply_text, устойчивый к битой Markdown-разметке.

    Динамические данные (юзернейм с «_», слово вроде chat_id, имя профиля)
    могут сломать парсер сущностей Telegram и уронить хэндлер
    («Can't parse entities»). Если такое случилось — повторяем без разметки:
    лучше прислать сырой текст, чем не прислать ничего.
    """
    try:
        return await message.reply_text(text, **kwargs)
    except Exception as e:  # telegram.error.BadRequest и подобные
        if kwargs.get("parse_mode") and "parse" in str(e).lower():
            kwargs = {k: v for k, v in kwargs.items() if k != "parse_mode"}
            return await message.reply_text(text, **kwargs)
        raise

from profiles import antik_names
from core import db
from vk import login_schedule
from profiles import manual_hold
from profiles import profile_slots
from panel import webauth
from service import worker

# Фоновый воркер (сек / параллельность).
RECREATE_INTERVAL = int(os.environ.get("VK_RECREATE_INTERVAL", "120"))   # пересоздание профилей
# Как часто джоб входа ПРОВЕРЯЕТ, можно ли войти. Сам темп входов и расписание —
# в login_schedule (меняются из панели без рестарта), здесь только частота опроса.
LOGIN_TICK = int(os.environ.get("VK_LOGIN_TICK", "10"))
RETRY_INTERVAL = int(os.environ.get("VK_RETRY_INTERVAL", "600"))         # авто-ретрай failed/flood
LEFTOVER_AGE = 1200      # окно не из нашей базы метёлка закрывает не раньше (сек)
SWEEP_INTERVAL = int(os.environ.get("VK_SWEEP_INTERVAL", "600"))         # метёлка зависших профилей (0=выкл)
NOTIFY_INTERVAL = int(os.environ.get("VK_NOTIFY_INTERVAL", "20"))        # разгребание очереди уведомлений
ORPHAN_INTERVAL = int(os.environ.get("VK_ORPHAN_INTERVAL", "21600"))     # сверка осколков (профиль удалён в антике), 6ч (0=выкл)
DUP_INTERVAL = int(os.environ.get("VK_DUP_INTERVAL", "21600"))           # сверка дублей логинов, 6ч (0=выкл)
NOTIFY_KEEP_DAYS = int(os.environ.get("VK_NOTIFY_KEEP_DAYS", "14"))      # сколько дней держим отправленные
# Уборка диска (housekeeping.run) раз в сутки и проверка места раз в час: место на VPS
# кончалось дважды — база переставала открываться, у сотрудников пропадал доступ.
HOUSEKEEP_INTERVAL = int(os.environ.get("VK_HOUSEKEEP_INTERVAL", "86400"))   # 0=выкл
DISK_CHECK_INTERVAL = int(os.environ.get("VK_DISK_CHECK_INTERVAL", "3600"))  # 0=выкл
DISK_ALERT_GB = float(os.environ.get("VK_DISK_ALERT_GB", "15"))
DISK_ALERT_EVERY_SEC = 12 * 3600               # пинг о месте — не чаще раза в 12 часов
DISK_ALERT_KEY = "disk_alert_at"
HOUSEKEEP_LOW_DISK_EVERY_SEC = 6 * 3600        # полная уборка «по нехватке» — не чаще
_DISK_STATE = {"alert_at": 0.0, "housekeep_at": 0.0,   # запасная память: база при полном диске не пишет
               "running": False}                        # уборка идёт или ждёт блокировку
_BG_TASKS: set = set()      # сильные ссылки на фоновые задачи: loop держит их лишь слабо
# Публичный HTTPS-адрес Mini App (из Cloudflare Tunnel). Пусто = веб-интерфейс выключен.
WEBAPP_URL = os.environ.get("VK_WEBAPP_URL", "").strip()
# Адрес ТЕСТОВОЙ копии сайта (второй uvicorn на другом порту за тем же Caddy).
# Пусто = команды /testsite нет смысла показывать. Кнопку Mini App на него НЕ вешаем:
# в меню должен быть один боевой вход, иначе люди начнут работать в копии.
TEST_WEBAPP_URL = os.environ.get("VK_TEST_WEBAPP_URL", "").strip()
# Профили независимы (свой аккаунт+прокси) — общего лимита VK нет; ограничивают
# только время входа и RAM/CPU VPS: каждый параллельный вход это ещё один Chrome.
# Значение читается ЗДЕСЬ: задача планировщика запускает `python bot.py` напрямую,
# без ops\run-bot.ps1, поэтому правка обёртки на прод не влияет.
# Пока держим 1: в логе flood_control приходил парами из одной волны, и хочется
# исключить влияние параллельности, прежде чем возвращать 2.
# Проверять прокси при добавлении аккаунтов (мёртвые отклоняются сразу).
CHECK_PROXY_ON_ADD = os.environ.get("VK_CHECK_PROXY_ON_ADD", "1") == "1"
# Сколько заявок показывать кнопками «Выдать»; больше — только список + пачка.
REQUESTS_BUTTONS_MAX = int(os.environ.get("VK_REQUESTS_BUTTONS_MAX", "5"))

TOKEN_FILE = ROOT / "telegram-token.txt"
ADMINS_FILE = ROOT / "telegram-admins.txt"
ISSUERS_FILE = ROOT / "telegram-issuers.txt"
USERS_FILE = ROOT / "telegram-users.txt"


def load_token(explicit: str | None = None) -> str:
    """Токен: явный аргумент → TELEGRAM_BOT_TOKEN → telegram-token.txt."""
    if explicit:
        return explicit.strip()
    env = os.environ.get("TELEGRAM_BOT_TOKEN")
    if env:
        return env.strip()
    if TOKEN_FILE.exists():
        return TOKEN_FILE.read_text(encoding="utf-8").strip()
    raise RuntimeError(
        "Нет токена бота: задай TELEGRAM_BOT_TOKEN или положи telegram-token.txt в папку проекта."
    )


def _load_ids(env_name: str, file_path: Path, explicit: str | None = None) -> set[int]:
    """Множество chat_id: явный аргумент → env → файл. Разделители — ,/;/перенос строки."""
    if explicit is None:
        explicit = os.environ.get(env_name)
        if not explicit and file_path.exists():
            explicit = file_path.read_text(encoding="utf-8")
    raw = explicit or ""
    ids = set()
    for part in raw.replace(";", ",").replace("\n", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            ids.add(int(part))
    return ids


def admin_ids(env_value: str | None = None) -> set[int]:
    return _load_ids("TELEGRAM_ADMINS", ADMINS_FILE, env_value)


def issuer_ids(env_value: str | None = None) -> set[int]:
    return _load_ids("TELEGRAM_ISSUERS", ISSUERS_FILE, env_value)


def user_ids(env_value: str | None = None) -> set[int]:
    return _load_ids("TELEGRAM_USERS", USERS_FILE, env_value)


def is_admin(chat_id, admins: set[int]) -> bool:
    return int(chat_id) in admins


# --- роли, добавленные из бота (хранятся в БД, мержатся с файлами/env) ---------
# Доступ можно выдать по @username ИЛИ по chat_id. Username хранится в нижнем
# регистре без «@». При обращении человека сопоставляем и chat_id, и его username.

# Username должен начинаться с буквы — это исключает коллизию «@12345» с chat_id
# (Telegram-юзернеймы не бывают чисто числовыми), т.е. пространства id и username
# не пересекаются.
_USERNAME_RE = re.compile(r"^@?[A-Za-z][A-Za-z0-9_]{2,31}$")


def _norm_subject(s) -> str:
    """Нормализует «кого»: @Ivan → ivan, ' 123 ' → 123 (для сравнения/хранения)."""
    return ("" if s is None else str(s)).strip().lstrip("@").lower()


def _is_numeric(s: str) -> bool:
    return s.lstrip("-").isdigit()


def _looks_like_subject(s: str) -> bool:
    """Похоже ли на chat_id или @username (для разбора ввода)."""
    s = s.strip()
    return _is_numeric(s.lstrip("@")) or bool(_USERNAME_RE.match(s))


def _subjects(chat_id, username=None) -> set[str]:
    """Множество идентификаторов человека: его chat_id и (если есть) @username."""
    out = {str(chat_id)}
    if username:
        out.add(_norm_subject(username))
    return out


# Кэш ролей: _role() зовётся на КАЖДОЕ сообщение/колбэк. Без кэша это открывало
# бы БД (с миграцией) каждый раз на event-loop. TTL короткий; при изменении ролей
# кэш сбрасывается явно (_roles_cache_clear). Значение НЕ мутируем у вызывающих.
ROLES_CACHE_TTL = float(os.environ.get("VK_ROLES_CACHE_TTL", "5"))
_ROLES_CACHE = {"data": None, "ts": 0.0}


def _roles_cache_clear() -> None:
    _ROLES_CACHE["data"] = None


def _roles_and_contacts() -> tuple[dict[str, set[str]], dict[str, str]]:
    """(роли, привязки contacts) из БД одним проходом, с кэшем на ROLES_CACHE_TTL.
    Значения НЕ мутируем у вызывающих."""
    import time
    cached = _ROLES_CACHE["data"]
    if cached is not None and (time.monotonic() - _ROLES_CACHE["ts"]) < ROLES_CACHE_TTL:
        return cached
    roles = {"admin": set(), "issuer": set(), "user": set()}
    contacts: dict[str, str] = {}
    try:
        with db.connect() as conn:
            for r in db.list_roles(conn):
                if r["role"] in roles:
                    roles[r["role"]].add(_norm_subject(r["chat_id"]))
            contacts = db.list_contacts(conn)
    except Exception:
        pass
    _ROLES_CACHE["data"] = (roles, contacts)
    _ROLES_CACHE["ts"] = time.monotonic()
    return roles, contacts


def _db_roles() -> dict[str, set[str]]:
    """Роли из БД: {role: {subject, ...}}, где subject — chat_id или username."""
    return _roles_and_contacts()[0]


def _username_ok(uname: str, chat_id, contacts: dict[str, str]) -> bool:
    """Можно ли выдать доступ по @username этому chat_id. Защита от перехвата
    освобождённого юзернейма: если username уже привязан (contacts) к ДРУГОМУ
    chat_id — не выдаём. Нет привязки — выдаём (первый, кто напишет)."""
    bound = contacts.get(uname)
    return bound is None or str(bound) == str(chat_id)


def _resolve_ids(subjects: set[str]) -> set[int]:
    """Превращает множество subject (chat_id/username) в числовые chat_id:
    числовые — напрямую, username — через справочник contacts (если человек уже
    писал боту). По username, которого ещё нет в contacts, слать некому."""
    ids = {int(s) for s in subjects if _is_numeric(s)}
    unames = [s for s in subjects if not _is_numeric(s)]
    if unames:
        try:
            with db.connect() as conn:
                for u in unames:
                    cid = db.get_contact_chat_id(conn, u)
                    if cid and _is_numeric(str(cid)):
                        ids.add(int(cid))
        except Exception:
            pass
    return ids


def _db_role_ids(role: str) -> set[int]:
    """Числовые chat_id данной роли из БД (для рассылки уведомлений)."""
    return _resolve_ids(_db_roles()[role])


def owner_ids() -> set[int]:
    """Главные админы — из файла/env. Защищены: их нельзя снять из бота."""
    return admin_ids()


def _admin_all() -> set[int]:
    return admin_ids() | _db_role_ids("admin")


def _staff_ids() -> set[int]:
    """Кому слать оповещения о новых заявках: все админы + выдающие (по chat_id)."""
    return (admin_ids() | _db_role_ids("admin")
            | issuer_ids() | _db_role_ids("issuer"))


def _remember_contact(chat_id, username, name=None) -> None:
    """Запоминает @username → chat_id (когда человек пишет боту). Чтобы доходили
    уведомления тем, кому доступ выдан по @username. Заодно сохраняет имя из
    ТГ-профиля (name) по chat_id — только для отображения вместо @ника.

    Анти-перехват: если username уже привязан к ДРУГОМУ chat_id и при этом имеет
    роль — НЕ перепривязываем (иначе захвативший освобождённый юзернейм перетянул
    бы доступ на себя). Иначе обновляем привязку."""
    if name:                                       # имя пишем независимо от @username
        try:
            with db.connect() as conn:
                db.set_name(conn, chat_id, name)
        except Exception:
            pass
    if not username:
        return
    uname = _norm_subject(username)
    cid = str(chat_id)
    roles, contacts = _roles_and_contacts()    # из кэша — без БД в типичном случае
    bound = contacts.get(uname)
    if bound == cid:
        return                                 # уже привязан верно — ничего не делаем
    if bound and bound != cid and any(uname in roles[r] for r in ("admin", "issuer", "user")):
        log.warning("contacts: @%s уже привязан к другому chat_id и имеет роль — "
                    "не перепривязываю (анти-перехват)", uname)
        return
    try:
        with db.connect() as conn:
            db.set_contact(conn, uname, cid)
        _roles_cache_clear()                   # привязки кэшируются вместе с ролями
    except Exception:
        pass


def _revoke_all(conn, subj: str) -> None:
    """Полностью отзывает доступ человека: снимает роль и по chat_id, и по всем
    его @username (через справочник contacts) — в обе стороны, чтобы не осталось
    параллельной выдачи на другой идентификатор."""
    db.remove_role(conn, subj)
    if _is_numeric(subj):                       # сняли по chat_id → убрать и username-строки
        for u in db.usernames_for_chat_id(conn, subj):
            db.remove_role(conn, u)
    else:                                       # сняли по username → убрать и его chat_id-строку
        cid = db.get_contact_chat_id(conn, subj)
        if cid:
            db.remove_role(conn, str(cid))


def _apply_role_changes(pairs, owners: set[str]):
    """Применяет пары (subject, role) из ввода админа. Защищает владельцев
    (их нельзя ни снять, ни понизить из бота) и полностью отзывает доступ при
    off. Возвращает (applied:list[str], protected:list[str]) для отчёта."""
    applied, protected = [], []
    with db.connect() as conn:
        for subj, r in pairs:
            show = _fmt_subject(subj)
            if subj in owners:                  # главного админа из бота не трогаем
                protected.append(show)
                continue
            if r == "off":
                _revoke_all(conn, subj)
                applied.append(f"{show}: доступ убран")
            else:
                db.set_role(conn, subj, r)
                applied.append(f"{show}: {r}")
    if applied:
        _roles_cache_clear()    # роли изменились — сбросить кэш, чтобы доступ применился сразу
    return applied, protected


def role_of(chat_id, admins: set[int], issuers: set[int], users: set[int]) -> str | None:
    """Роль по приоритету: admin → issuer → user → None (нет доступа)."""
    cid = int(chat_id)
    if cid in admins:
        return "admin"
    if cid in issuers:
        return "issuer"
    if cid in users:
        return "user"
    return None


def summarize(accounts: list[dict]) -> str:
    """Текстовая сводка по аккаунтам из БД (для /status)."""
    total = len(accounts)
    by_status = Counter((a.get("status") or "—") for a in accounts)
    pending = sum(1 for a in accounts if (a.get("action") or "").strip())
    lines = [f"📊 Всего аккаунтов: {total}", f"⏳ В очереди замен: {pending}", "", "По статусу:"]
    for st, n in by_status.most_common():
        lines.append(f"  {status_label(st)}: {n}")
    return "\n".join(lines)


# Человеко-понятные ярлыки статусов (для сотрудника/сводок).
STATUS_LABELS = {
    "requested": "⏳ ждёт выдачи",
    "fulfilled": "⏳ в очереди на вход",
    "created": "⏳ вход в очереди",
    "replaced": "⏳ вход в очереди",
    "created_no_cloud_id": "⏳ вход в очереди",
    "replaced_no_cloud_id": "⏳ вход в очереди",
    "logged_in": "✅ готов",
    "already_logged_in": "✅ готов",
    "needs_2fa": "📲 нужен код из SMS",
    "captcha": "🧩 капча",
    "no_account": "🚫 аккаунт не найден",
    "no_profile": "🧩 нет профиля — укажите прокси",
    "profile_conflict": "🔀 проверьте профиль в антике",
    "profile_locked": "🔒 заблокирован — снять в антике",
    "wrong_password": "🔑 неверный пароль",
    "password_locked": "🔒 лимит входов по паролю — нужны куки",
    "auth_forbidden": "🚫 запрещён вход через VK ID",
    "vk_blocked": "⛔ страница заблокирована VK",
    "bad_proxy": "🔌 прокси не работает",
    "flood_control": "⏳ лимит VK, ждёт",
    "retry_exhausted": "⛔ попытки входа кончились",
    "failed": "❌ не вышло",
    "paused": "⏸ остановлен",
    "deleted": "🗑 удалён",
    "cancelled": "🚫 заявка отменена",
}


def status_label(status: str | None) -> str:
    s = (status or "—")
    if s.startswith("error"):
        return "⚠️ ошибка"
    return STATUS_LABELS.get(s, s)


def _status_class(status: str | None) -> str:
    """Грубая категория статуса для сводок: ok / wait / problem / deleted."""
    s = status or ""
    if s in ("logged_in", "already_logged_in"):
        return "ok"
    if (s in ("failed", "captcha", "needs_2fa", "no_account", "wrong_password",
              "bad_proxy", "paused", "no_profile", "profile_conflict", "profile_locked",
              "retry_exhausted", "password_locked", "auth_forbidden", "vk_blocked")
            or s.startswith("error")):
        return "problem"        # needs_2fa/captcha/paused ждут ручного действия — это «проблема», не «ждёт»
    if s in ("deleted", "cancelled"):
        return "deleted"        # не считаем в сводках готово/ждёт/проблема
    return "wait"


# Причины замены (для заявок и статистики банов). Формат хранения в БД:
# код (`ban_hook`/`suspicious`) либо `other:<произвольный текст>`.
REASON_LABELS = {
    "ban_hook": "🪝 Бан за хук",
    "suspicious": "⚠️ Подозрительная активность",
    "other": "✍️ Другое",
}
REASON_CODES = ("ban_hook", "suspicious", "other")
# Свободный текст причины («Другое») ограничен: длинный текст ломает уведомление в
# Telegram (лимит 4096) и раздувает разбивку в статистике.
REASON_TEXT_MAX = 200


def reason_label(reason: str | None) -> str:
    """Человеко-понятная причина замены (или '' если не задана)."""
    r = (reason or "").strip()
    if not r:
        return ""
    if r.startswith("other:"):
        txt = r[len("other:"):].strip()
        return ("✍️ " + txt) if txt else REASON_LABELS["other"]
    return REASON_LABELS.get(r, r)


def my_requests_text(accounts: list[dict]) -> str:
    """Список заявок сотрудника со статусами (для «Мои заявки»)."""
    if not accounts:
        return "У вас пока нет заявок. Оформить замену — кнопка «🌐 Открыть сайт»."
    lines = ["📋 Ваши заявки:"]
    for a in accounts:
        lines.append(f"• {a['name']} — {status_label(a.get('status'))}")
    return "\n".join(lines)


def summarize_by_employee(accounts: list[dict]) -> str:
    """Сводка по сотрудникам (вкладка/источник sheet): готово/ждёт/проблема."""
    groups: dict[str, dict] = {}
    for a in accounts:
        if _status_class(a.get("status")) == "deleted":
            continue
        emp = a.get("sheet") or "—"
        c = groups.setdefault(emp, {"ok": 0, "wait": 0, "problem": 0})
        c[_status_class(a.get("status"))] += 1
    if not groups:
        return "Аккаунтов нет."
    total = {"ok": 0, "wait": 0, "problem": 0}
    lines = ["👥 По сотрудникам (✅ готово / ⏳ ждёт / ⚠️ проблема):"]
    for emp in sorted(groups):
        c = groups[emp]
        for k in total:
            total[k] += c[k]
        lines.append(f"• {emp}: ✅{c['ok']} / ⏳{c['wait']} / ⚠️{c['problem']}")
    lines.append(f"Итого: ✅{total['ok']} / ⏳{total['wait']} / ⚠️{total['problem']}")
    return "\n".join(lines)


def parse_accounts(text: str, sheet: str | None = None) -> list[dict]:
    """Разбирает текст в аккаунты для добавления (action=create).

    Понимает два формата строки:
        логин:пароль ip:порт:proxy_user:proxy_pass   (пробел между кредами и прокси)
        логин:пароль:ip:порт:proxy_user:proxy_pass   (всё через двоеточие)
    Прокси опционален; распознаётся по «хост(с точкой):порт(цифры)». Логин — телефон;
    имя профиля = vk-<логин без +>. Нераспознанные строки пропускаются.
    """
    accounts = []
    for line in text.splitlines():
        tokens = [t for t in line.replace("\t", " ").split() if t and t != ":"]
        if not tokens:
            continue
        cred = tokens[0]
        # прокси отдельным токеном (формат с пробелом)
        proxy = tokens[-1] if len(tokens) >= 2 and ":" in tokens[-1] else ""

        fields = cred.split(":")
        if len(fields) < 2:
            continue
        login, password = fields[0].strip(), fields[1].strip()
        # прокси «приклеен» к кредам через двоеточие: логин:пароль:host:port[:user:pass]
        if not proxy and len(fields) >= 4 and "." in fields[2] and fields[3].isdigit():
            proxy = ":".join(fields[2:]).strip()
        if not login or not password:
            continue
        vk_login = login if login.startswith("+") else "+" + login
        acc = {"name": "vk-" + login.lstrip("+"), "vk_login": vk_login,
               "vk_password": password, "proxy": proxy, "action": "create"}
        if sheet:
            acc["sheet"] = sheet
        accounts.append(acc)
    return accounts


def _cap_list(items: list[str], limit: int = 15, sep: str = "; ") -> str:
    """Список для сообщения в Telegram: не больше limit пунктов, остальное — «… и ещё N».
    Сообщение в TG ограничено 4096 символами: длинный список ронял бы весь ответ, и
    человек не узнал бы даже о том, что выдалось."""
    shown = sep.join(items[:limit])
    return shown + (f" … и ещё {len(items) - limit}" if len(items) > limit else "")


def save_accounts(conn, accounts: list[dict], now=None, skipped: list | None = None,
                  antik=None) -> int:
    """Сохраняет аккаунты в БД (upsert, у каждого action=create). Возвращает число
    сохранённых. Аккаунт, чей логин уже стоит у ДРУГОГО аккаунта, не сохраняем (один
    VK-аккаунт не должен жить в двух строках) — он уходит в skipped как (имя, [владельцы]).
    Строку, которая уже держала этот логин, обновлять можно (новый дубль не создаётся)."""
    return db.upsert_accounts_checked(conn, accounts, now=now, skipped=skipped, antik=antik)


def parse_request_names(text: str) -> list[str]:
    """Имена профилей из сообщения: КАЖДАЯ СТРОКА — одно имя.

    Имя профиля может содержать пробелы (напр. «1.1.1 Виктор Антонович»), поэтому
    режем ТОЛЬКО по переносам строк, а не по пробелам. Пустые строки отбрасываем,
    повторы убираем, порядок сохраняем."""
    out = []
    for line in (text or "").splitlines():
        name = line.strip()
        if name and name not in out:
            out.append(name)
    return out


def _cb_fits(data: str) -> bool:
    """callback_data в Telegram ограничен 64 байтами (UTF-8) — иначе сборка
    инлайн-клавиатуры падает с BadRequest."""
    return len(data.encode("utf-8")) <= 64


def parse_subjects(text: str) -> list[str]:
    """Список нормализованных subject (@username/chat_id) из текста — БЕЗ роли
    (роль выбрана кнопкой). Сохраняет порядок, убирает дубли и мусор."""
    out = []
    for tok in text.replace(",", " ").split():
        if _looks_like_subject(tok):
            s = _norm_subject(tok)
            if s and s not in out:
                out.append(s)
    return out


def _vk_login_form(login: str) -> str:
    """Телефон → с '+'; email/прочее — как есть."""
    return login if login.startswith("+") else ("+" + login if login.isdigit() else login)


def parse_credential(text: str) -> dict | None:
    """Одна пара логин/пароль (имя профиля не нужно — оно из заявки).

    Терпимо к пробелам вокруг ':' — принимает `логин:пароль`, `логин : пароль`,
    а также `имя логин:пароль` (имя/мусор перед логином игнорируется).
    Возвращает {vk_login, vk_password} или None."""
    s = (text or "").replace("\t", " ")
    if ":" not in s:
        return None
    before, after = s.split(":", 1)
    before_toks, after_toks = before.split(), after.split()
    if not before_toks or not after_toks:
        return None
    login = before_toks[-1]          # последнее слово до ':' = логин
    password = after_toks[0]         # первое слово после ':' = пароль
    return {"vk_login": _vk_login_form(login), "vk_password": password}


def parse_fulfillments(text: str) -> list[dict]:
    """Выдача кредов: строки вида `имя_профиля логин:пароль` (пробелы вокруг ':' ок).
    Возвращает [{name, vk_login, vk_password}]. Нераспознанные строки пропускает.

    Имя профиля может содержать пробелы, поэтому имя — это ВСЁ до логина: логин это
    последнее слово перед ':', пароль — первое слово после ':', остальное слева = имя."""
    items = []
    for line in text.splitlines():
        s = line.strip()
        if ":" not in s:
            continue
        before, after = s.split(":", 1)
        before_toks, after_toks = before.split(), after.split()
        if len(before_toks) < 2 or not after_toks:   # нужны имя + логин перед ':'
            continue
        login, password = before_toks[-1], after_toks[0]
        name = " ".join(before_toks[:-1])
        if name:
            items.append({"name": name, "vk_login": _vk_login_form(login),
                          "vk_password": password})
    return items


VALID_ROLES = ("admin", "issuer", "user", "off")


def parse_role_lines(text: str) -> list[tuple]:
    """Пары `@username|<chat_id> admin|issuer|user|off` (через пробел/запятую/
    строки) → [(subject:str, role:str)]. subject нормализован (@Ivan→ivan).
    off — снять доступ. Мусор пропускается."""
    toks = text.replace(",", " ").split()
    out = []
    i = 0
    while i < len(toks):
        subj = toks[i]
        # bare-слово, совпадающее с ролью («admin admin», «off off»), субъектом не
        # считаем — чтобы не выдать роль случайно; нужен явный «@admin admin».
        bare_role_word = (not subj.startswith("@")) and subj.lower() in VALID_ROLES
        if (i + 1 < len(toks) and toks[i + 1].lower() in VALID_ROLES
                and _looks_like_subject(subj) and not bare_role_word):
            out.append((_norm_subject(subj), toks[i + 1].lower()))
            i += 2
        else:
            i += 1
    return out


# --- кнопки меню (по ролям) ---------------------------------------------------

BTN_STATUS = "📊 Статус"
BTN_APPLY = "🔄 Применить замены"
BTN_REQUEST = "🔁 Запросить замену"
BTN_REQUESTS = "📥 Заявки"
BTN_ADD = "➕ Добавить аккаунты"
BTN_DELETE = "🗑 Убрать из очереди"
BTN_MY_REQUESTS = "📋 Мои заявки"
BTN_BY_EMPLOYEE = "👥 Сотрудники"
BTN_RETRY = "♻️ Повторить вход"
BTN_CHECK_PROXY = "🔌 Проверить прокси"
BTN_LOG = "🪵 Логи"
BTN_CANCEL_REQ = "🚫 Отменить заявки"
BTN_ROLES = "🔑 Доступы"
BTN_SITE = "🌐 Открыть сайт"
BTN_TESTSITE = "🧪 Тестовая копия"

_CANCEL = "\n\n(для отмены — /cancel)"
REQUEST_HINT = ("Пришлите имена профилей, которым нужна замена — "
                "ПО ОДНОМУ ИМЕНИ В СТРОКЕ (имя может быть с пробелами). Например:\n"
                "`1.1.1 Виктор Антонович`\n`1.1.2 Виктор Дмитриевич`" + _CANCEL)
FULFILL_HINT = ("Выдайте креды строками `имя_профиля логин:пароль` (имя может быть "
                "с пробелами). Например:\n"
                "`1.1.1 Виктор Антонович 79990000000:newPass`" + _CANCEL)
ADD_HINT = ("Пришлите аккаунты строками `логин:пароль ip:порт:proxy_user:proxy_pass`. Например:\n"
            "`79990000000:pass 1.2.3.4:11223:user:pw`\n"
            "Профили создадутся и залогинятся фоном (имя профиля = vk-<логин>)." + _CANCEL)
DELETE_HINT = ("Пришлите имена аккаунтов — по одному в строке, чтобы убрать их из очереди.\n"
               "Удалится только запись в базе — профиль в Undetectable останется.\n"
               "Слово `все` — убрать все аккаунты, добавленные через бота." + _CANCEL)


def _role(chat_id, username=None) -> str | None:
    """Роль по приоритету admin → issuer → user. Сопоставляем chat_id (надёжно) и
    @username. По username выдаём только если привязка contacts не противоречит —
    защита от перехвата освобождённого юзернейма (_username_ok)."""
    cid = str(chat_id)
    uname = _norm_subject(username) if username else None
    dbr, contacts = _roles_and_contacts()
    file = {"admin": {str(i) for i in admin_ids()},
            "issuer": {str(i) for i in issuer_ids()},
            "user": {str(i) for i in user_ids()}}

    def has(role: str) -> bool:
        members = file[role] | dbr[role]
        if cid in members:                         # по chat_id — всегда
            return True
        if uname and uname in members:             # по username — с проверкой привязки
            return _username_ok(uname, cid, contacts)
        return False

    for role in ("admin", "issuer", "user"):
        if has(role):
            return role
    return None


def _menu_markup(role: str | None):
    from telegram import ReplyKeyboardMarkup
    if role == "admin":
        rows = [[BTN_STATUS, BTN_BY_EMPLOYEE], [BTN_ADD, BTN_DELETE],
                [BTN_REQUESTS, BTN_CANCEL_REQ], [BTN_REQUEST, BTN_RETRY],
                [BTN_CHECK_PROXY, BTN_APPLY], [BTN_LOG, BTN_ROLES]]
    elif role == "issuer":
        rows = [[BTN_REQUESTS]]
    elif role == "user":
        rows = [[BTN_MY_REQUESTS]]     # заявки теперь на сайте; в боте — только «мои заявки»
    else:
        rows = [["/whoami"]]
    # Если задан адрес сайта — первыми делаем кнопки открытия веб-интерфейса.
    # «Открыть сайт» — автологин в обычном браузере (удобно на ПК/Desktop);
    # «Открыть приложение» — Mini App прямо в Telegram (удобно на телефоне).
    if WEBAPP_URL and role in ("admin", "issuer", "user"):   # сотрудник теперь тоже подаёт заявки на сайте
        rows = [[BTN_SITE]] + rows
    # Тестовая копия — отдельной кнопкой в самом низу, чтобы не путалась с боевыми.
    # Появляется только когда задан VK_TEST_WEBAPP_URL: убрали переменную — кнопки нет.
    if TEST_WEBAPP_URL and role in ("admin", "issuer", "user"):
        rows = rows + [[BTN_TESTSITE]]
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def _web_login_link(chat_id, username, base: str | None = None) -> str | None:
    """Одноразовая ссылка-автологин на сайт: бот подписывает (chat_id, username)
    общим с веб-приложением секретом. Человек жмёт — браузер открывается уже
    залогиненным (без номера/виджета). Токен живёт недолго (проверка на стороне
    веба, VK_WEBAPP_LINK_MAX_AGE). None, если адрес сайта не задан.

    base — другой адрес того же приложения (тестовая копия). Подпись общая, потому
    что секрет выводится из токена бота: одна и та же ссылка подошла бы обеим
    копиям, меняется только домен."""
    target = (base or WEBAPP_URL or "").strip()
    if not target:
        return None
    from urllib.parse import urlsplit, quote
    secret = webauth.session_secret(load_token(), os.environ.get("VK_WEBAPP_SECRET"))
    tok = webauth.make_session({"chat_id": int(chat_id), "username": username or None}, secret)
    p = urlsplit(target)
    return f"{p.scheme}://{p.netloc}/auth/tg?s={quote(tok)}"


async def cmd_site(update, context):
    """Даёт кнопку-ссылку автологина на сайт (открыть в браузере, в т.ч. Desktop)."""
    chat_id = update.effective_chat.id
    username = update.effective_user.username
    await asyncio.to_thread(_remember_contact, chat_id, username, update.effective_user.full_name)
    role = _role(chat_id, username)
    if not role:
        await update.message.reply_text("Доступ не настроен — сообщите админу свой @username.")
        return
    # сайт доступен всем ролям: сотрудник подаёт заявки там же (выдача — у админа/выдающего)
    link = await asyncio.to_thread(_web_login_link, chat_id, username)
    if not link:
        await update.message.reply_text("Сайт не настроен (не задан VK_WEBAPP_URL).",
                                        reply_markup=_menu_markup(role))
        return
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🌐 Открыть сайт", url=link)]])
    await update.message.reply_text(
        "Ссылка для входа на сайт (действует 5 минут, без номера и пароля):",
        reply_markup=kb)


async def cmd_testsite(update, context):
    """Ссылка на ТЕСТОВУЮ копию сайта — чтобы смотреть новое, не трогая боевое.

    Отдельной командой, а не кнопкой в меню: тестовая копия живёт не всегда, и
    случайно попавший туда человек работал бы впустую — его действия в боевую базу
    не попадут. Поэтому вход сюда только осознанный."""
    chat_id = update.effective_chat.id
    username = update.effective_user.username
    await asyncio.to_thread(_remember_contact, chat_id, username, update.effective_user.full_name)
    role = _role(chat_id, username)
    if not role:
        await update.message.reply_text("Доступ не настроен — сообщите админу свой @username.")
        return
    if not TEST_WEBAPP_URL:
        await update.message.reply_text(
            "Тестовая копия не настроена (не задан VK_TEST_WEBAPP_URL).",
            reply_markup=_menu_markup(role))
        return
    link = await asyncio.to_thread(_web_login_link, chat_id, username, TEST_WEBAPP_URL)
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🧪 Открыть тестовую копию", url=link)]])
    await update.message.reply_text(
        "Тестовая копия сайта (ссылка действует 5 минут).\n\n"
        "Это отдельная база — заявки и правки отсюда в рабочую систему НЕ попадут, "
        "а рабочие изменения не видны здесь. Копия может быть выключена.",
        reply_markup=kb)


# --- Telegram-хендлеры (тонкая обёртка над чистой логикой) ---------------------

HELP_TEXT = {
    "admin": ("Вы админ — доступно всё.\n\n"
              "Как идёт замена:\n"
              "сотрудник запросил → выдающий дал креды → бот сам пересоздаёт профиль "
              "и логинит его в VK → у сотрудника статус «✅ готов». Вход идёт фоном, "
              "по очереди с паузами (лимиты VK) — вручную ничего жать не нужно.\n\n"
              "Кнопки:\n"
              "📊 Статус — сводка по всем аккаунтам: сколько готово / ждёт / проблем.\n"
              "👥 Сотрудники — те же итоги в разрезе по каждому сотруднику.\n"
              "➕ Добавить аккаунты — завести новые. Строки вида:\n"
              "   логин:пароль ip:порт:proxy_user:proxy_pass\n"
              "   Мёртвые прокси отсекаются сразу; имя профиля = vk-<логин>.\n"
              "📥 Заявки — выдать креды по заявкам: кнопкой «Выдать» (тогда только "
              "логин:пароль) или пачкой строками «имя_профиля логин:пароль». Можно частями.\n"
              "🚫 Отменить заявки — убрать ошибочные заявки (сам аккаунт остаётся).\n"
              "🔁 Запросить замену — создать заявку (как сотрудник).\n"
              "♻️ Повторить вход — вернуть упавших в очередь на вход "
              "(failed / flood / captcha / bad_proxy / error).\n"
              "🔌 Проверить прокси — проверить живость прокси всех аккаунтов.\n"
              "🗑 Убрать из очереди — снять аккаунт с учёта. Удаляется только запись "
              "в базе — профиль в Undetectable остаётся. «все» = все добавленные через бота.\n"
              "🔄 Применить замены — вручную запустить пересоздание профилей из очереди "
              "(обычно не нужно — бот делает это сам каждые пару минут).\n"
              "🪵 Логи — последние записи бота + файл лога для пересылки "
              "(пароли/прокси в логах скрыты).\n"
              "🔑 Доступы — выдать/снять роль кнопками или строками «@username роль» "
              "(роли: admin / issuer / user; «off» — снять). Человек получит доступ, "
              "как только напишет боту /start. Главного админа снять нельзя.\n\n"
              "Что важно знать:\n"
              "• Упавших по failed / flood / bad_proxy бот ретраит сам несколько раз "
              "с паузами; капча и SMS-код требуют ручной проверки (по капче бот пингует админов).\n"
              "• Статусы: ✅ готов · ⏳ ждёт/в очереди · 🔌 прокси не работает · "
              "🚫 аккаунт не найден · 🧩 капча · 📲 нужен код из SMS · ❌ не вышло.\n\n"
              "/cancel — отменить текущий ввод."),
    "issuer": ("Что умеет бот (выдающий):\n"
               "📥 Заявки — список заявок. Выдай креды кнопкой (логин:пароль) "
               "или пачкой строками (имя_профиля логин:пароль).\n"
               "/cancel — отменить ввод"),
    "user": ("Вы сотрудник. Бот помогает заменить VK-аккаунты: вы просите замену, "
             "а дальше всё происходит само.\n\n"
             "🌐 Открыть сайт\n"
             "  Заявка оформляется на сайте: выберите причину замены и впишите имена "
             "профилей — по одному в строке, например:\n"
             "  vk-79990000000\n"
             "  Заявка встанет в очередь — её закроют, когда дойдут руки.\n\n"
             "📋 Мои заявки\n"
             "  Статусы ваших замен. На каждую заявку приходит одно сообщение: статусы "
             "меняются прямо в нём, а когда готовы все аккаунты, оно придёт заново со звуком.\n\n"
             "Что значат статусы:\n"
             "  ⏳ ждёт выдачи — ещё не выдали новые данные\n"
             "  ⏳ в очереди на вход — данные есть, бот скоро войдёт\n"
             "  ✅ готов — замена залогинена (придёт уведомление)\n"
             "  🔌 прокси не работает · 🚫 аккаунт не найден — нужна правка, скажите выдающему\n"
             "  🧩 капча · 📲 нужен код из SMS — нужна ручная проверка\n"
             "  ❌ не вышло · ⏳ лимит VK — бот повторит сам позже\n\n"
             "/cancel — отменить текущий ввод."),
}

# Короткое онбординг-приветствие при первом /start — что это за бот и что доступно.
WELCOME_TEXT = {
    "admin": ("👋 Это бот для замены VK-аккаунтов.\n\n"
              "Как всё устроено: сотрудник просит замену → выдающий присылает новые "
              "логин:пароль → бот сам пересоздаёт профиль и логинит его в VK → у "
              "сотрудника загорается «✅ готов». Вход идёт фоном с паузами — вручную "
              "ничего жать не надо.\n\n"
              "Вы админ — доступно всё: добавлять аккаунты, выдавать креды по заявкам, "
              "видеть статусы по всем и по сотрудникам, проверять прокси, управлять "
              "доступами. Всё — кнопками внизу экрана.\n\n"
              "Полный разбор кнопок — /help."),
    "issuer": ("👋 Это бот для замены VK-аккаунтов.\n\n"
               "Поток: сотрудник просит замену → вы присылаете новые логин:пароль → "
               "дальше бот сам пересоздаёт профиль и логинит в VK.\n\n"
               "Вы выдающий — ваша задача в кнопке «📥 Заявки»: там список заявок, по "
               "каждой выдаёте креды (кнопкой «Выдать» или пачкой). Остальное бот делает сам.\n\n"
               "Подробнее — /help."),
    "user": ("👋 Это бот для замены VK-аккаунтов.\n\n"
             "Вам нужно лишь попросить замену — дальше всё произойдёт само, и вы "
             "увидите результат.\n\n"
             "🌐 Открыть сайт — там оформляете заявку: имена профилей + причина замены.\n"
             "📋 Мои заявки — следить за статусами (обновляются сами).\n"
             "Когда замена готова — придёт «✅ замена готова».\n\n"
             "Подробнее и что значат статусы — /help."),
    None: ("👋 Это бот для замены VK-аккаунтов.\n\n"
           "У вас пока нет доступа. Сообщите администратору свой @username (показан ниже) — "
           "он выдаст роль, и нужные кнопки появятся автоматически после команды /start."),
}


async def cmd_start(update, context):
    username = update.effective_user.username
    await asyncio.to_thread(_remember_contact, update.effective_chat.id, username, update.effective_user.full_name)
    role = _role(update.effective_chat.id, username)
    uname = ("@" + username) if username else "—"
    welcome = WELCOME_TEXT.get(role, WELCOME_TEXT[None])
    ident = f"\n\nВаш @username: {uname}\nВаш chat_id: {update.effective_chat.id}"
    await update.message.reply_text(welcome + ident, reply_markup=_menu_markup(role))


async def cmd_help(update, context):
    role = _role(update.effective_chat.id, update.effective_user.username)
    if not role:
        await update.message.reply_text("Доступ не настроен — сообщите админу свой @username.")
        return
    await update.message.reply_text(HELP_TEXT[role], reply_markup=_menu_markup(role))


async def cmd_cancel(update, context):
    context.user_data["awaiting"] = None
    for k in ("delete_names", "fulfill_target", "add_accounts", "request_names", "role_add"):
        context.user_data.pop(k, None)
    role = _role(update.effective_chat.id, update.effective_user.username)
    await update.message.reply_text("Отменено.", reply_markup=_menu_markup(role))


async def cmd_log(update, context):
    """Админ: последние записи лога + кнопка прислать файл целиком (чтобы переслать)."""
    if _role(update.effective_chat.id, update.effective_user.username) != "admin":
        await update.message.reply_text("Команда доступна только админу.")
        return
    tail = await asyncio.to_thread(_read_log_tail, LOG_TAIL_LINES)
    if not tail:
        await update.message.reply_text("Лог пуст или ещё не создан.",
                                        reply_markup=_menu_markup("admin"))
        return
    text = "\n".join(tail)[-3800:]   # лимит сообщения Telegram
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("📎 Файл лога", callback_data="logfile")]])
    await update.message.reply_text("🪵 Последние записи лога:\n" + text, reply_markup=kb)


async def cmd_whoami(update, context):
    username = update.effective_user.username
    uname = ("@" + username) if username else "— (нет в Telegram; добавить можно по chat_id)"
    await update.message.reply_text(
        f"Ваш @username: {uname}\nВаш chat_id: {update.effective_chat.id}")


def _db_list_accounts():
    with db.connect() as conn:
        return db.list_accounts(conn)


def _db_pending_requests():
    with db.connect() as conn:
        return db.pending_requests(conn)


async def cmd_status(update, context):
    if _role(update.effective_chat.id, update.effective_user.username) not in ("admin", "issuer"):
        await update.message.reply_text("Команда доступна админу/выдающему.")
        return
    accounts = await asyncio.to_thread(_db_list_accounts)
    await update.message.reply_text(summarize(accounts))


async def cmd_my_requests(update, context):
    """Сотрудник/любая роль: статусы своих заявок."""
    chat_id = update.effective_chat.id
    role = _role(chat_id, update.effective_user.username)
    if role not in ("admin", "issuer", "user"):
        await update.message.reply_text("Доступ не настроен — сообщите админу свой @username.")
        return

    def _load():
        with db.connect() as conn:
            return db.accounts_for_requester(conn, str(chat_id))

    accounts = await asyncio.to_thread(_load)
    await update.message.reply_text(my_requests_text(accounts),
                                    reply_markup=_menu_markup(role))


async def cmd_by_employee(update, context):
    """Админ: сводка по сотрудникам."""
    if _role(update.effective_chat.id, update.effective_user.username) != "admin":
        await update.message.reply_text("Команда доступна только админу.")
        return
    accounts = await asyncio.to_thread(_db_list_accounts)
    await update.message.reply_text(summarize_by_employee(accounts))


async def cmd_apply(update, context):
    from profiles import sync_profiles
    if _role(update.effective_chat.id, update.effective_user.username) != "admin":
        await update.message.reply_text("Команда доступна только админу.")
        return
    await update.message.reply_text("Применяю замены (пересоздание профилей)…")

    def run():
        admins = _admin_all()
        with db.connect() as conn:
            return sync_profiles.process_actions(conn, apply=True, notify=admins)

    async with _worker_lock:        # фоновое пересоздание берёт ту же очередь — был бы дубль
        results = await asyncio.to_thread(run)
    done = Counter(r["result"] for r in results)
    summary = ", ".join(f"{k}={v}" for k, v in done.items()) or "нет действий в очереди"
    await update.message.reply_text("Готово: " + summary)


async def cmd_requests(update, context):
    """Выдающий/админ: список заявок + перевод в режим выдачи кредов."""
    if _role(update.effective_chat.id, update.effective_user.username) not in ("admin", "issuer"):
        await update.message.reply_text("Команда доступна админу/выдающему.")
        return
    reqs = await asyncio.to_thread(_db_pending_requests)
    if not reqs:
        await update.message.reply_text("Заявок на замену нет.")
        return
    lines = [f"• {r['name']} (от {r.get('requested_by') or '—'})" for r in reqs]
    context.user_data["awaiting"] = "fulfill"   # для пачки `имя логин:пароль`
    # Гибрид: при малом числе заявок — кнопки «Выдать» (один тап, без печати имени);
    # при многих — без кнопок, только список и подсказка слать пачкой (иначе стена кнопок).
    if len(reqs) <= REQUESTS_BUTTONS_MAX:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        # callback_data ограничен 64 байтами — для слишком длинных имён кнопку не
        # добавляем (имя остаётся в списке, выдать можно пачкой), иначе сборка падает.
        buttons = [[InlineKeyboardButton(f"Выдать: {r['name']}",
                                         callback_data="fulfill:" + r["name"])]
                   for r in reqs if _cb_fits("fulfill:" + r["name"])]
        await _safe_reply(update.message,
            "Заявки на замену:\n" + "\n".join(lines) +
            "\n\nНажми «Выдать» у нужной и пришли только `логин:пароль`,\n"
            "или пачкой строками `имя_профиля логин:пароль`.",
            reply_markup=InlineKeyboardMarkup(buttons), parse_mode="Markdown")
    else:
        await _safe_reply(update.message,
            f"Заявок на замену: {len(reqs)}\n" + "\n".join(lines) +
            "\n\nПришли креды пачкой — строками `имя_профиля логин:пароль` "
            "(можно частями, в любое время).",
            parse_mode="Markdown")


async def on_callback(update, context):
    """Инлайн-кнопки: выдача кредов, подтверждение удаления, повтор входа."""
    q = update.callback_query
    await q.answer()
    data = q.data or ""

    # --- прислать файл лога (для пересылки) ---
    if data == "logfile":
        if _role(q.from_user.id, q.from_user.username) != "admin":
            await q.message.reply_text("Команда доступна только админу.")
            return
        try:
            with open(LOG_FILE, "rb") as fh:
                await context.bot.send_document(q.message.chat_id, document=fh, filename="bot.log")
        except Exception as exc:
            await q.message.reply_text(f"Не удалось отправить файл лога: {exc}")
        return

    # --- подтверждение добавления аккаунтов ---
    if data == "add_cancel":
        context.user_data.pop("add_accounts", None)
        await q.message.reply_text("Добавление отменено.")
        return
    if data == "add_confirm":
        if _role(q.from_user.id, q.from_user.username) != "admin":
            await q.message.reply_text("Команда доступна только админу.")
            return
        accounts = context.user_data.pop("add_accounts", None)
        if not accounts:
            await q.message.reply_text("Список устарел — повторите.")
            return

        skipped: list = []

        def _save():
            antik = worker.antik_snapshot()       # живой /list — до транзакции
            with db.connect() as conn:
                return save_accounts(conn, accounts, skipped=skipped, antik=antik)

        n = await asyncio.to_thread(_save)
        msg = f"Добавлено: {n}. Профили создадутся и залогинятся фоном."
        if skipped:
            msg += ("\n⛔ Не добавлены — логин уже выдан другому аккаунту: "
                    + _cap_list([f"{nm} (уже у {', '.join(ow)})" for nm, ow in skipped]))
        await q.message.reply_text(msg, reply_markup=_menu_markup("admin"))
        return

    # --- подтверждение запроса замены ---
    if data == "req_cancel":
        context.user_data.pop("request_names", None)
        if context.user_data.get("awaiting") == "request_reason":   # причину больше не ждём
            context.user_data["awaiting"] = None
        await q.message.reply_text("Запрос отменён.")
        return
    if data == "req_reason_other":       # «Другое» — просим текст причины отдельным сообщением
        if not context.user_data.get("request_names"):
            await q.message.reply_text("Список устарел — повторите.")
            return
        context.user_data["awaiting"] = "request_reason"
        await q.message.reply_text("Напишите причину замены одной строкой." + _CANCEL)
        return
    if data.startswith("req_confirm"):
        role = _role(q.from_user.id, q.from_user.username)
        if role not in ("admin", "issuer", "user"):
            await q.message.reply_text("Доступ не настроен.")
            return
        names = context.user_data.pop("request_names", None)
        if not names:
            await q.message.reply_text("Список устарел — повторите.")
            return
        reason = data.split(":", 1)[1] if ":" in data else None
        if reason not in REASON_CODES:
            await q.message.reply_text("Причина не выбрана — повторите запрос.")
            return
        chat_id = q.message.chat_id
        who = q.from_user.username or str(chat_id)

        def _save():
            ticket = db.new_ticket()        # одна заявка = один id (группировка на сайте)
            with db.connect() as conn:
                known = dict.fromkeys(db.known_names(conn, names).values())
                for i, nm in enumerate(known):          # i — место в заявке (порядок на сайте)
                    db.request_replacement(conn, nm, requested_by=who,
                                           requested_chat=str(chat_id), reason=reason,
                                           ticket=ticket, pos=i)

        await asyncio.to_thread(_save)
        await q.message.reply_text(f"Заявки приняты: {len(names)}",
                                   reply_markup=_menu_markup(role))
        await _sync_tickets(context)
        await _notify(context, _staff_ids(),
                      f"Новые заявки на замену от {who}: {', '.join(names)}")
        return

    # --- подтверждение удаления ---
    if data == "del_cancel":
        context.user_data.pop("delete_names", None)
        await q.message.reply_text("Удаление отменено.")
        return
    if data == "del_confirm":
        if _role(q.from_user.id, q.from_user.username) != "admin":
            await q.message.reply_text("Удаление доступно только админу.")
            return
        names = context.user_data.pop("delete_names", None)
        if not names:
            await q.message.reply_text("Список устарел — повторите.")
            return
        from profiles import cleanup_accounts
        removed = await asyncio.to_thread(cleanup_accounts.remove_from_queue, names)
        await q.message.reply_text(
            f"Убрано из очереди: {removed}. Профили в Undetectable не тронуты.",
            reply_markup=_menu_markup("admin"))
        return

    # --- повтор входа (failed/flood/all) ---
    if data.startswith("retry:"):
        if _role(q.from_user.id, q.from_user.username) != "admin":
            await q.message.reply_text("Команда доступна только админу.")
            return
        flag = data.split(":", 1)[1]
        from vk import retry_failed

        def _do():
            with db.connect() as conn:
                accounts = db.list_accounts(conn)
            names, cooling = retry_failed.select(f"--{flag}", accounts)
            if names:
                retry_failed.reset(names)
            return names, cooling

        names, cooling = await asyncio.to_thread(_do)
        if not names and not cooling:
            msg = "Нет подходящих аккаунтов для повтора."
        elif not names:
            msg = f"Ничего не возвращено — все на кулдауне после флуда: {len(cooling)} (попробуй позже или жми снова с запасом по времени)."
        else:
            msg = f"Возвращено в очередь на вход: {len(names)}"
            msg += "\n" + ", ".join(names[:20]) + ("…" if len(names) > 20 else "")
            if cooling:
                msg += f"\n⏳ На кулдауне после флуда (пропущены): {len(cooling)}"
        await q.message.reply_text(msg, reply_markup=_menu_markup("admin"))
        return

    # --- выдача кредов под заявку ---
    if data.startswith("fulfill:"):
        if _role(q.from_user.id, q.from_user.username) not in ("admin", "issuer"):
            await q.message.reply_text("Выдача доступна админу/выдающему.")
            return
        name = data.split(":", 1)[1]
        context.user_data["fulfill_target"] = name
        context.user_data["awaiting"] = "fulfill_one"
        await _safe_reply(q.message, f"Профиль {name}: пришлите `логин:пароль`",
                          parse_mode="Markdown")
        return

    # --- доступы: выбрана роль кнопкой → просим @username ---
    if data.startswith("roleadd:"):
        if _role(q.from_user.id, q.from_user.username) != "admin":
            await q.message.reply_text("Команда доступна только админу.")
            return
        r = data.split(":", 1)[1]
        if r not in ("admin", "issuer", "user"):
            return
        context.user_data["awaiting"] = "roles_add"
        context.user_data["role_add"] = r
        await _safe_reply(q.message,
            f"Пришлите @username для роли «{ROLE_TITLES[r]}» "
            "(можно несколько через пробел/строки).\n"
            "Человек получит доступ, как только напишет боту /start." + _CANCEL,
            parse_mode="Markdown")
        return

    # --- доступы: убрать человека одним тапом ---
    if data.startswith("roledel:"):
        if _role(q.from_user.id, q.from_user.username) != "admin":
            await q.message.reply_text("Команда доступна только админу.")
            return
        subj = data.split(":", 1)[1]
        owners = {str(o) for o in owner_ids()}

        def _do():
            if subj in owners:
                return False
            with db.connect() as conn:
                _revoke_all(conn, subj)
            _roles_cache_clear()        # доступ должен пропасть сразу
            return True

        ok = await asyncio.to_thread(_do)
        view_text, kb = await asyncio.to_thread(_roles_view)
        if not ok:
            view_text += "\n⚠️ Главного админа из бота снять нельзя."
        try:
            await q.edit_message_text(view_text, reply_markup=kb)
        except Exception:
            await q.message.reply_text(view_text, reply_markup=kb)
        return


async def _notify(context, chat_ids, text):
    for cid in chat_ids:
        try:
            await context.bot.send_message(cid, text)
        except Exception:
            pass  # уведомление не должно ронять обработку


# --- Одна заявка — одно сообщение, статусы меняются в нём ------------------------

TICKET_TEXT_MAX = 4000          # у Telegram предел 4096 (в единицах UTF-16)
_TICKET_LABELS = {"wait": ("⏳", "ждёт выдачи"), "work": ("🛠", "в работе"),
                  "ready": ("✅", "готово"), "gone": ("🚫", "снят с заявки"),
                  "moved": ("🔁", "перешёл в новую заявку")}


def _ticket_state(r: dict) -> str:
    """Что показать заявителю по аккаунту. О проблемах входа ему не пишем (решение
    владельца): капча или неверный пароль для него — всё ещё «в работе»."""
    if r["finished_at"]:
        return {"logged_in": "ready", "already_logged_in": "ready",
                "superseded": "moved"}.get(r["result"], "gone")
    if r["status"] is None or db.is_removed(r):
        return "gone"
    return "work" if r["fulfilled_at"] else "wait"


def _ticket_text(rows: list[dict]) -> tuple[str, bool, int]:
    """(текст сообщения заявки, все ли аккаунты завершены, сколько готово)."""
    states = [(r["name"], _ticket_state(r)) for r in rows]
    count = Counter(s for _, s in states)
    ready, total = count["ready"], len(states) - count["gone"] - count["moved"]
    final = not (count["wait"] or count["work"])
    title = "Заявка"
    if rows:
        at = datetime.fromisoformat(min(r["requested_at"] for r in rows))
        # русские буквы — вне strftime: на сервере с английской Windows он на них падает
        title += " от " + at.astimezone(login_schedule.MSK).strftime("%d.%m, %H:%M")
    if not total:
        head = f"🚫 {title} закрыта: аккаунтов в ней не осталось"
    elif final:
        head = f"✅ {title} готова: {ready} из {total}"
    else:
        head = f"📋 {title}: готово {ready} из {total}"
    size = lambda s: len(s.encode("utf-16-le")) // 2  # noqa: E731
    lines = ["{0} {2} — {1}".format(*_TICKET_LABELS[s], n) for n, s in states]
    if size("\n".join([head, "", *lines])) > TICKET_TEXT_MAX:     # не влезло: готовые — в конец
        lines = [ln for _, ln in sorted(zip(states, lines), key=lambda x: x[0][1] == "ready")]
        room, fit = TICKET_TEXT_MAX - size(head) - 40, []
        for ln in lines:
            room -= size(ln) + 1
            if room < 0:
                break
            fit.append(ln)
        lines = [*fit, f"…и ещё {len(lines) - len(fit)}"]
    return "\n".join([head, "", *lines] if lines else [head]), final, ready


async def _ticket_push(context, m: dict, text: str, done: bool) -> int:
    """Показать text в сообщении заявки; возвращает id сообщения. Правка в Telegram
    приходит без звука, поэтому готовую заявку (done) присылаем заново, а прежнее
    сообщение убираем: в чате она по-прежнему одна."""
    chat, mid = m["chat_id"], m["message_id"]
    if mid and not done:
        try:
            await context.bot.edit_message_text(text, chat_id=chat, message_id=mid)
            return mid
        except Exception as exc:
            why = str(exc).lower()
            if "not modified" in why:
                return mid
            if not any(s in why for s in ("message to edit not found", "message can't be edited",
                                          "message_id_invalid")):
                raise                       # сеть, лимит, бот заблокирован — решает вызывающий
    sent = await context.bot.send_message(chat, text, disable_notification=not done)
    return sent.message_id


async def _ticket_drop_old(context, chat, mid) -> None:
    """Убрать прежнее сообщение готовой заявки. Старше двух суток Telegram удалить не даёт —
    тогда оставляем в нём отсылку, чтобы там не висели устаревшие статусы."""
    try:
        await context.bot.delete_message(chat_id=chat, message_id=mid)
    except Exception:
        try:
            await context.bot.edit_message_text("✅ Заявка готова, итог — в новом сообщении.",
                                                chat_id=chat, message_id=mid)
        except Exception:
            pass


_tickets_lock = asyncio.Lock()      # кнопка и фоновый джоб не должны прислать заявку дважды


async def _sync_tickets(context) -> None:
    """Приводит сообщения заявок к тому, что сейчас в базе: новую заявку присылает,
    в остальных правит статусы. Что не удалось отправить — повторит следующий проход."""
    def load():
        with db.connect() as conn:
            return db.ticket_msgs_open(conn)

    def save(*a):
        with db.connect() as conn:
            db.ticket_msg_save(conn, *a)

    async with _tickets_lock:
        try:
            for m in await asyncio.to_thread(load):
                try:
                    text, final, ready = _ticket_text(m["rows"])
                except Exception:           # одна заявка не должна остановить остальные
                    log.exception("сообщение заявки %s: не собрать", m["ticket"])
                    continue
                old, mid = m["message_id"], m["message_id"]
                done = final and ready > 0
                if text != (m["text"] or "") and (mid or done or not final):
                    try:
                        mid = await _ticket_push(context, m, text, done)
                    except Exception as exc:
                        dead = _notify_permanent(exc)
                        log.warning("сообщение заявки: не отправлено%s (%s: %s)",
                                    ", больше не пробуем" if dead else "", type(exc).__name__, exc)
                        if dead:
                            await asyncio.to_thread(save, m["ticket"], mid, m["text"], True)
                        elif type(exc).__name__ == "RetryAfter":
                            return              # Telegram просит подождать — остальные потом
                        continue
                elif not final:
                    continue
                # сразу после отправки: упади бот дальше, заявка не пришла бы второй раз
                await asyncio.to_thread(save, m["ticket"], mid, text, final)
                if old and old != mid:
                    await _ticket_drop_old(context, m["chat_id"], old)
        except Exception:
            log.exception("сообщения заявок: ошибка")


def _fmt_subject(s: str) -> str:
    """Для показа: username — с «@», chat_id — как есть."""
    return s if _is_numeric(s) else "@" + s


ROLE_TITLES = {"admin": "Админ", "issuer": "Выдающий", "user": "Сотрудник"}


def _roles_overview() -> str:
    owners = {str(o) for o in owner_ids()}
    dbr = _db_roles()

    def fmt(subjects) -> str:
        return ", ".join(_fmt_subject(s) for s in sorted(subjects)) or "—"

    lines = ["🔑 Доступы:",
             "Главные админы (защищены): " + (", ".join(sorted(owners)) or "—")]
    for r, title in (("admin", "Админы"), ("issuer", "Выдающие"), ("user", "Сотрудники")):
        lines.append(f"{title}: " + fmt(dbr[r] - owners))
    return "\n".join(lines)


def _roles_view():
    """Текст обзора доступов + инлайн-клавиатура: добавить роль кнопкой и убрать
    любого (кроме владельцев) одним тапом по ❌."""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    owners = {str(o) for o in owner_ids()}
    dbr = _db_roles()
    rows = [[
        InlineKeyboardButton("➕ Админ", callback_data="roleadd:admin"),
        InlineKeyboardButton("➕ Выдающий", callback_data="roleadd:issuer"),
        InlineKeyboardButton("➕ Сотрудник", callback_data="roleadd:user"),
    ]]
    for r in ("admin", "issuer", "user"):
        for subj in sorted(dbr[r] - owners):
            if _cb_fits("roledel:" + subj):
                rows.append([InlineKeyboardButton(
                    f"❌ {_fmt_subject(subj)} ({ROLE_TITLES[r]})",
                    callback_data="roledel:" + subj)])
    text = (_roles_overview()
            + "\n\nДобавить — кнопкой роли ниже, затем пришлите @username.\n"
              "Убрать — ❌ напротив человека.")
    return text, InlineKeyboardMarkup(rows)


UNKNOWN_CHECK_TIMEOUT = 20      # проверка опечаток не должна держать заявителя дольше


def _unknown_profiles(names: list[str]) -> set[str]:
    """Имена, которых НЕТ в Undetectable (для предупреждения об опечатках).
    Best-effort: если Undetectable недоступен — возвращаем пусто (не блокируем)."""
    from core import undetectable
    if not names:
        return set()
    try:            # один /list на всю заявку: по запросу на имя она подавалась минутами
        profiles = undetectable.list_profiles(timeout=UNKNOWN_CHECK_TIMEOUT)
    except Exception:
        return set()
    norm = undetectable.norm_name           # лишний пробел — не опечатка, профиль найдётся
    have = {norm(p.get("name")) for p in profiles if isinstance(p, dict)}
    return {n for n in names if norm(n) not in have}


async def on_text(update, context):
    text = (update.message.text or "").strip()
    chat_id = update.effective_chat.id
    username = update.effective_user.username
    await asyncio.to_thread(_remember_contact, chat_id, username, update.effective_user.full_name)  # @username→chat_id + имя
    role = _role(chat_id, username)
    who = username or str(chat_id)

    # --- кнопки --- (любая кнопка прерывает незавершённый ввод)
    if text in (BTN_STATUS, BTN_APPLY, BTN_REQUESTS, BTN_REQUEST, BTN_ADD, BTN_DELETE,
                BTN_MY_REQUESTS, BTN_BY_EMPLOYEE, BTN_RETRY, BTN_CHECK_PROXY, BTN_LOG,
                BTN_CANCEL_REQ, BTN_ROLES, BTN_SITE, BTN_TESTSITE):
        context.user_data["awaiting"] = None
        # сбрасываем незавершённые сценарии, чтобы старые inline-кнопки не сработали
        for _k in ("delete_names", "fulfill_target", "add_accounts", "request_names", "role_add"):
            context.user_data.pop(_k, None)
    if text == BTN_STATUS:
        return await cmd_status(update, context)
    if text == BTN_SITE:
        return await cmd_site(update, context)
    if text == BTN_TESTSITE:
        return await cmd_testsite(update, context)
    if text == BTN_MY_REQUESTS:
        return await cmd_my_requests(update, context)
    if text == BTN_BY_EMPLOYEE:
        return await cmd_by_employee(update, context)
    if text == BTN_LOG:
        return await cmd_log(update, context)
    if text == BTN_ROLES:
        if role != "admin":
            await update.message.reply_text("Команда доступна только админу.")
            return
        view_text, kb = await asyncio.to_thread(_roles_view)
        # awaiting="roles" оставляем как «продвинутый» путь: можно и строками
        # `@username role`; кнопки выше — основной способ.
        context.user_data["awaiting"] = "roles"
        await update.message.reply_text(view_text, reply_markup=kb)
        return
    if text == BTN_CANCEL_REQ:
        if role != "admin":
            await update.message.reply_text("Команда доступна только админу.")
            return
        reqs = await asyncio.to_thread(_db_pending_requests)
        if not reqs:
            await update.message.reply_text("Активных заявок нет.",
                                            reply_markup=_menu_markup(role))
            return
        context.user_data["awaiting"] = "cancelreq"
        lst = "\n".join("• " + r["name"] for r in reqs)
        await _safe_reply(update.message,
            "Отмена заявок. Текущие:\n" + lst +
            "\n\nПришлите имена для отмены (через пробел/запятую) или `все`." + _CANCEL,
            parse_mode="Markdown")
        return
    if text == BTN_RETRY:
        if role != "admin":
            await update.message.reply_text("Команда доступна только админу.")
            return
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("❌ failed", callback_data="retry:failed"),
             InlineKeyboardButton("⏳ flood", callback_data="retry:flood")],
            [InlineKeyboardButton("♻️ Все упавшие", callback_data="retry:all")],
        ])
        await update.message.reply_text(
            "Что повторить? «Все упавшие» = failed / flood / captcha / bad_proxy / error.\n"
            "(flood — с учётом кулдауна ~25 мин)", reply_markup=kb)
        return
    if text == BTN_CHECK_PROXY:
        if role != "admin":
            await update.message.reply_text("Команда доступна только админу.")
            return
        await update.message.reply_text("Проверяю прокси всех аккаунтов…")
        from core import proxy_check

        def run():
            with db.connect() as conn:
                accs = [a for a in db.list_accounts(conn) if a.get("proxy")]
            good, bad = proxy_check.filter_alive(accs)
            return len(accs), good, bad

        total, good, bad = await asyncio.to_thread(run)
        if total == 0:
            await update.message.reply_text("Нет аккаунтов с прокси.",
                                            reply_markup=_menu_markup(role))
            return
        msg = f"Прокси: ✅ живых {len(good)} / ⛔ мёртвых {len(bad)} из {total}"
        if bad:
            msg += "\n\nМёртвые:\n" + "\n".join("• " + a["name"] for a in bad[:30])
            if len(bad) > 30:
                msg += f"\n…и ещё {len(bad) - 30}"
        await update.message.reply_text(msg, reply_markup=_menu_markup(role))
        return
    if text == BTN_APPLY:
        return await cmd_apply(update, context)
    if text == BTN_REQUESTS:
        return await cmd_requests(update, context)
    if text == BTN_ADD:
        if role != "admin":
            await update.message.reply_text("Команда доступна только админу.")
            return
        context.user_data["awaiting"] = "add"
        await _safe_reply(update.message, ADD_HINT, parse_mode="Markdown")
        return
    if text == BTN_DELETE:
        if role != "admin":
            await update.message.reply_text("Команда доступна только админу.")
            return
        context.user_data["awaiting"] = "delete"
        await _safe_reply(update.message, DELETE_HINT, parse_mode="Markdown")
        return
    if text == BTN_REQUEST:
        if role not in ("admin", "issuer", "user"):
            await update.message.reply_text("Доступ не настроен — сообщите админу свой @username.")
            return
        if role == "user":       # сотрудник теперь подаёт заявки на сайте
            link = ("\n" + WEBAPP_URL) if WEBAPP_URL else ""
            await update.message.reply_text(
                "Заявки теперь оформляются на сайте — нажмите «🌐 Открыть сайт» "
                "и заполните форму (причина + имена профилей)." + link,
                reply_markup=_menu_markup(role))
            return
        context.user_data["awaiting"] = "request"
        await _safe_reply(update.message, REQUEST_HINT, parse_mode="Markdown")
        return

    awaiting = context.user_data.get("awaiting")

    # --- админ: добавление аккаунтов (логин:пароль прокси) → action=create ---
    if awaiting == "add":
        context.user_data["awaiting"] = None
        if role != "admin":
            await update.message.reply_text("Добавление доступно только админу.")
            return
        accounts = parse_accounts(text, sheet=f"bot:{who}")
        if not accounts:
            await _safe_reply(update.message, "Не разобрал.\n" + ADD_HINT, parse_mode="Markdown")
            return

        bad = []
        if CHECK_PROXY_ON_ADD:
            await update.message.reply_text(f"Проверяю прокси ({len(accounts)})…")
            from core import proxy_check
            accounts, bad = await asyncio.to_thread(proxy_check.filter_alive, accounts)
        if not accounts:
            await update.message.reply_text(
                "Ни один прокси не отвечает — ничего не добавил.\n"
                f"Проблемные: {', '.join(a['name'] for a in bad)}",
                reply_markup=_menu_markup(role))
            return

        # ПРЕВЬЮ: показываем разбор и просим подтверждения (не сохраняем сразу).
        context.user_data["add_accounts"] = accounts
        lines = [("✅ " if a["proxy"] else "⚠️ ") + a["name"]
                 + ("" if a["proxy"] else " (без прокси)") for a in accounts]
        preview = "Будет создано:\n" + "\n".join(lines)
        if bad:
            preview += f"\n\n⛔ Пропущены (прокси не отвечает): {', '.join(a['name'] for a in bad)}"
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton(f"Создать {len(accounts)}", callback_data="add_confirm"),
            InlineKeyboardButton("Отмена", callback_data="add_cancel"),
        ]])
        await update.message.reply_text(preview, reply_markup=kb)
        return

    # --- админ: удаление аккаунтов → сначала подтверждение ---
    if awaiting == "delete":
        context.user_data["awaiting"] = None
        if role != "admin":
            await update.message.reply_text("Удаление доступно только админу.")
            return
        from profiles import cleanup_accounts
        if text.strip().lower() in ("все", "всё", "all"):
            names = await asyncio.to_thread(cleanup_accounts.bot_added_names)
        else:
            names = parse_request_names(text)
        if not names:
            await _safe_reply(update.message, "Нечего удалять.\n" + DELETE_HINT,
                              parse_mode="Markdown")
            return
        context.user_data["delete_names"] = names
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        preview = ", ".join(names[:10]) + ("…" if len(names) > 10 else "")
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton(f"🗑 Убрать {len(names)}", callback_data="del_confirm"),
            InlineKeyboardButton("Отмена", callback_data="del_cancel"),
        ]])
        await update.message.reply_text(
            f"Убрать {len(names)} аккаунт(ов) из очереди? Профили в Undetectable останутся.\n{preview}",
            reply_markup=kb)
        return

    # --- причина «Другое» для заявки из бота: пришёл свободный текст ---
    if awaiting == "request_reason":
        context.user_data["awaiting"] = None
        names = context.user_data.pop("request_names", None)
        if not names:
            await update.message.reply_text("Список устарел — повторите.",
                                            reply_markup=_menu_markup(role))
            return
        txt = " ".join(text.split())[:REASON_TEXT_MAX]
        if not txt:
            await update.message.reply_text("Пустая причина — повторите запрос.",
                                            reply_markup=_menu_markup(role))
            return
        reason = "other:" + txt

        def _save_other():
            ticket = db.new_ticket()        # одна заявка = один id (группировка на сайте)
            with db.connect() as conn:
                known = dict.fromkeys(db.known_names(conn, names).values())
                for i, nm in enumerate(known):          # i — место в заявке (порядок на сайте)
                    db.request_replacement(conn, nm, requested_by=who,
                                           requested_chat=str(chat_id), reason=reason,
                                           ticket=ticket, pos=i)

        await asyncio.to_thread(_save_other)
        await update.message.reply_text(f"Заявки приняты: {len(names)}",
                                        reply_markup=_menu_markup(role))
        await _sync_tickets(context)
        await _notify(context, _staff_ids(),
                      f"Новые заявки на замену от {who} ({reason_label(reason)}): "
                      + ", ".join(names))
        return

    # --- сотрудник: запрос замены по именам ---
    if awaiting == "request":
        context.user_data["awaiting"] = None
        if role not in ("admin", "issuer", "user"):       # перепроверка роли на сабмите
            await update.message.reply_text("Доступ не настроен.")
            return
        names = parse_request_names(text)
        if not names:
            await _safe_reply(update.message, "Не понял имена.\n" + REQUEST_HINT, parse_mode="Markdown")
            return

        # ПРЕВЬЮ: проверяем, какие имена есть в Undetectable (ловим опечатки), и подтверждаем.
        missing = await asyncio.to_thread(_unknown_profiles, names)
        context.user_data["request_names"] = names
        lines = [("• " + n) + (" — ⚠️ нет такого профиля" if n in missing else "") for n in names]
        preview = "Запросить замену:\n" + "\n".join(lines)
        if missing:
            preview += "\n\n⚠️ Профили с пометкой не найдены в Undetectable — проверьте имя."
        # Причина обязательна (как на сайте) и пока только своими словами: готовые варианты
        # с кнопок сняты (2026-12), их нажатия в старых сообщениях ещё работают
        context.user_data["awaiting"] = "request_reason"
        preview += "\n\nНапишите причину замены одной строкой:"
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("Отмена", callback_data="req_cancel")]])
        await update.message.reply_text(preview, reply_markup=kb)
        return

    # --- админ: добавить @username(ы) под выбранную кнопкой роль ---
    if awaiting == "roles_add":
        context.user_data["awaiting"] = None
        r = context.user_data.pop("role_add", None)
        if role != "admin":
            await update.message.reply_text("Команда доступна только админу.")
            return
        if r not in ("admin", "issuer", "user"):
            await update.message.reply_text("Роль не выбрана — откройте «🔑 Доступы» заново.",
                                            reply_markup=_menu_markup(role))
            return
        subjects = parse_subjects(text)
        if not subjects:
            await _safe_reply(update.message,
                "Не понял. Пришлите @username, например `@ivan` или `@ivan @petr`.",
                parse_mode="Markdown")
            return
        owners = {str(o) for o in owner_ids()}
        pairs = [(s, r) for s in subjects]
        applied, protected = await asyncio.to_thread(_apply_role_changes, pairs, owners)
        msg = ("Готово:\n" + "\n".join(applied)) if applied else "Изменений нет."
        if protected:
            msg += "\n⚠️ Защищены (главные админы): " + ", ".join(protected)
        await update.message.reply_text(msg, reply_markup=_menu_markup(role))
        return

    # --- админ: управление доступами (роли) строками (продвинутый путь) ---
    if awaiting == "roles":
        context.user_data["awaiting"] = None
        if role != "admin":
            await update.message.reply_text("Команда доступна только админу.")
            return
        pairs = parse_role_lines(text)
        if not pairs:
            await _safe_reply(update.message,
                "Не понял. Формат: `@username admin|issuer|user|off`\n"
                "(можно и chat_id вместо @username)",
                parse_mode="Markdown")
            return
        owners = {str(o) for o in owner_ids()}
        applied, protected = await asyncio.to_thread(_apply_role_changes, pairs, owners)
        msg = ("Готово:\n" + "\n".join(applied)) if applied else "Изменений нет."
        if protected:
            msg += ("\n⚠️ Защищены (главные админы, менять можно только через файл): "
                    + ", ".join(protected))
        await update.message.reply_text(msg, reply_markup=_menu_markup(role))
        return

    # --- админ: отмена заявок (снимает request, аккаунт остаётся) ---
    if awaiting == "cancelreq":
        context.user_data["awaiting"] = None
        if role != "admin":
            await update.message.reply_text("Команда доступна только админу.")
            return
        if text.strip().lower() in ("все", "всё", "all"):
            reqs = await asyncio.to_thread(_db_pending_requests)
            names = [r["name"] for r in reqs]
        else:
            names = parse_request_names(text)
        if not names:
            await update.message.reply_text("Не понял имена.", reply_markup=_menu_markup(role))
            return

        def _save():
            with db.connect() as conn:
                known = db.known_names(conn, names)
                return [nm for nm in names if db.cancel_request(conn, known[nm])]

        cancelled = await asyncio.to_thread(_save)
        msg = f"Отменено заявок: {len(cancelled)}"
        if cancelled:
            msg += ": " + ", ".join(cancelled)
        not_found = [n for n in names if n not in cancelled]
        if not_found:
            msg += f"\nНе было активных заявок: {', '.join(not_found)}"
        await update.message.reply_text(msg, reply_markup=_menu_markup(role))
        await _sync_tickets(context)
        return

    # --- выдающий: выдача кредов под конкретную заявку (после кнопки) ---
    if awaiting == "fulfill_one":
        context.user_data["awaiting"] = None
        name = context.user_data.pop("fulfill_target", None)
        if role not in ("admin", "issuer"):
            await update.message.reply_text("Выдача доступна админу/выдающему.")
            return
        cred = parse_credential(text)
        if not name or not cred:
            await _safe_reply(update.message, "Не понял креды. Формат: `логин:пароль`",
                              parse_mode="Markdown")
            return

        def _save():
            antik = worker.antik_snapshot()       # живой /list — до транзакции
            with db.connect() as conn:
                db.lock_writes(conn)
                idx = db.LoginIndex(conn, antik)  # осколки (профиль удалён) логин не держат
                try:
                    n = db.fulfill_request(conn, name, cred["vk_login"], cred["vk_password"],
                                           idx=idx)
                except db.LoginTakenError as exc:   # логин уже у другого аккаунта
                    return 0, exc
                return n, None

        n, taken = await asyncio.to_thread(_save)
        if taken:
            await update.message.reply_text(
                f"⛔ Не выдано для {name}: логин {taken.login} уже выдан — "
                f"{', '.join(taken.owners)}. Один VK-аккаунт нельзя выдать в два профиля.",
                reply_markup=_menu_markup(role))
            return
        if n:
            await update.message.reply_text(
                f"✅ Выдано для {name}. Профиль пересоздастся и залогинится фоном.",
                reply_markup=_menu_markup(role))
            await _sync_tickets(context)
        else:
            await update.message.reply_text(
                f"⚠️ Заявка на «{name}» не найдена (возможно, уже выдана или опечатка в имени).",
                reply_markup=_menu_markup(role))
        return

    # --- выдающий: выдача кредов под заявки (пачкой `имя логин:пароль`) ---
    if awaiting == "fulfill":
        context.user_data["awaiting"] = None
        if role not in ("admin", "issuer"):
            await update.message.reply_text("Выдача доступна админу/выдающему.")
            return
        items = parse_fulfillments(text)
        if not items:
            await _safe_reply(update.message, "Не разобрал.\n" + FULFILL_HINT, parse_mode="Markdown")
            return

        def _save():
            done, missing, taken = [], [], []
            antik = worker.antik_snapshot()       # живой /list — до транзакции
            with db.connect() as conn:
                db.lock_writes(conn)
                idx = db.LoginIndex(conn, antik)  # один снимок; осколки логин не держат
                known = db.known_names(conn, [it["name"] for it in items])
                for it in items:
                    try:
                        n = db.fulfill_request(conn, known[it["name"]], it["vk_login"],
                                               it["vk_password"], idx=idx)
                    except db.LoginTakenError as exc:   # логин уже у другого аккаунта
                        taken.append(f"{it['name']} (логин {exc.login} уже у "
                                     f"{', '.join(exc.owners)})")
                        continue
                    if n:
                        done.append(it["name"])
                    else:
                        missing.append(it["name"])
            return done, missing, taken

        done, missing, taken = await asyncio.to_thread(_save)
        lines_in = len([ln for ln in text.splitlines() if ln.strip()])
        # Проверка совпадения имён: показываем, что совпало с заявками, а что НЕТ.
        msg = f"✅ Выдано ({len(done)}): " + (_cap_list(done, 30, ", ") or "—")
        if missing:
            msg += ("\n⚠️ НЕ найдено заявок (проверьте имя профиля): "
                    + _cap_list(missing, 30, ", "))
        if taken:
            msg += ("\n⛔ НЕ выдано — логин уже выдан другому аккаунту: "
                    + _cap_list(taken))
        if len(items) < lines_in:
            msg += f"\nНе разобрано строк: {lines_in - len(items)} (формат `имя логин:пароль`)"
        await update.message.reply_text(msg, reply_markup=_menu_markup(role))
        await _sync_tickets(context)
        return

    await cmd_start(update, context)


# Чтобы пересоздание и логин не работали с Undetectable одновременно.
_worker_lock = asyncio.Lock()


async def _job_recreate(context):
    """Часто: выполнить очередь пересоздания/создания/удаления профилей."""
    def run():
        admins = _admin_all()
        with db.connect() as conn:
            return worker.recreate_pending(conn, notify=admins)
    try:
        async with _worker_lock:
            res = await asyncio.to_thread(run)
        done = Counter(r["result"] for r in res or [])
        if done:
            log.info("пересоздание: %s", ", ".join(f"{k}={v}" for k, v in done.items()))
    except Exception:  # фоновая задача не должна падать насовсем
        log.exception("job recreate error")


# Когда стартовал последний настоящий вход (time.monotonic) и было ли открыто окно
# на прошлом тике — чтобы писать в лог только смену, а не каждые 10 секунд.
_login_last_start: float | None = None
_login_window_was_open: bool | None = None
_login_slots = profile_slots.Slots(profile_slots.LOGIN)     # общий счёт открытых профилей


async def _job_login(context):
    """Логинит волну готовых профилей (сколько сразу — login_schedule.parallel) и шлёт уведомления.

    Запускается часто (LOGIN_TICK), а входит только когда пускает расписание:
    окно по МСК и не чаще interval_sec (см. login_schedule)."""
    global _login_last_start, _login_window_was_open
    from vk import main  # лениво (тянет Playwright)

    def load():
        with db.connect() as conn:
            return login_schedule.load(conn)
    try:
        sched = await asyncio.to_thread(load)
    except Exception:
        log.exception("job login: не прочитал расписание — беру умолчания")
        sched = dict(login_schedule.DEFAULT)
    now = datetime.now(timezone.utc)
    is_open = login_schedule.window_open(sched, now)
    if is_open != _login_window_was_open and _login_window_was_open is not None:
        log.info("окно входов %s (%s-%s МСК)", "открылось" if is_open else "закрылось",
                 sched["window_from"], sched["window_to"])
    _login_window_was_open = is_open
    ok, _why = login_schedule.gate(sched, now, _login_last_start, time.monotonic())
    if not ok:
        _login_slots.drop()
        return
    was_waiting = _login_slots.waiting

    def run():
        with db.connect() as conn:
            return worker.login_batch(conn, login_fn=main.login_account,
                                      concurrency=login_schedule.parallel(conn),
                                      slots=_login_slots)
    t0 = time.monotonic()
    try:
        async with _worker_lock:
            results = await asyncio.to_thread(run)
    except Exception:
        log.exception("job login error")
        _login_last_start = t0      # упавший вход тоже вход: темп держим
        return
    if _login_slots.waiting and not was_waiting:
        log.info("вход ждёт: открыто максимум профилей")
    if results:                     # пустая очередь не сдвигает темп
        # темп — на каждый вход: после волны из двух пауза двойная, входов в час не больше
        _login_last_start = t0 + (len(results) - 1) * sched["interval_sec"]
    for res in results or []:
        secs = res.get("seconds")
        log.info("логин %s: %s%s", res["name"], res["result"],
                 f" за {secs}s" if secs is not None else "")
    # Капча требует ручной проверки — отдельно пингуем админов.
    captcha = [res["name"] for res in results or [] if res.get("result") == "captcha"]
    if captcha:
        await _notify(context, _admin_all(),
                      "🧩 Капча при входе: " + ", ".join(captcha) + " — нужна ручная проверка.")
    blocked = [res["name"] for res in results or [] if res.get("result") == "vk_blocked"]
    if blocked:
        await _notify(context, _admin_all(),
                      "⛔ VK заблокировал страницу («взломана»): " + ", ".join(blocked) +
                      " — бот не войдёт; нужна разморозка вручную или замена аккаунта.")
    locked = [res["name"] for res in results or [] if res.get("result") == "profile_locked"]
    if locked:
        await _notify(context, _admin_all(),
                      "🔒 Заблокированы в антике: " + ", ".join(locked) +
                      " — закройте окно профиля (или снимите блокировку) в Undetectable.")


# Классы ошибок Telegram, при которых повтор бессмысленен: бот заблокирован, чат не
# найден/переехал, текст слишком длинный. Сверяем по ИМЕНИ класса — чтобы разница в
# версиях python-telegram-bot не ломала джоб уведомлений.
_NOTIFY_PERMANENT_ERRORS = {"Forbidden", "BadRequest", "ChatMigrated", "InvalidToken"}


def _notify_permanent(exc: Exception) -> bool:
    """Ошибка отправки безнадёжна (повтор не поможет)? Сетевые сбои и 429 — временные."""
    names = {c.__name__ for c in type(exc).__mro__}
    return bool(names & _NOTIFY_PERMANENT_ERRORS)


async def _job_notify(context):
    """Разгребает очередь уведомлений (db.notifications), которую наполняют webapp и
    воркер (они не умеют слать в Telegram).

    Успех → sent. Временный сбой (сеть/429) → +1 попытка и повтор на следующем тике
    (до db.NOTIFY_MAX_ATTEMPTS). Безнадёжная ошибка (бот заблокирован) → гасим сразу,
    чтобы не долбить Telegram. Раз в сутки чистим старые записи.
    Здесь же — сообщения заявок (_sync_tickets)."""
    await _sync_tickets(context)

    def take():
        with db.connect() as conn:
            return db.take_unsent(conn, limit=50)
    try:
        pending = await asyncio.to_thread(take)
    except Exception:
        log.exception("job notify (take) error")
        return
    if not pending:
        return
    ok, dead, retry = [], [], []
    for n in pending:
        try:
            await context.bot.send_message(n["chat_id"], n["text"])
            ok.append(n["id"])
        except Exception as exc:
            if _notify_permanent(exc):
                dead.append((n["id"], f"{exc.__class__.__name__}: {exc}"))
            else:
                retry.append((n["id"], f"{exc.__class__.__name__}: {exc}"))
    def mark():
        with db.connect() as conn:
            if ok:
                db.mark_sent(conn, ok)
            for nid, err in retry:                       # вернуть в очередь (+1 попытка)
                db.mark_failed(conn, [nid], err)
            for nid, err in dead:                        # безнадёжно — закрыть навсегда
                db.mark_failed(conn, [nid], err, exhaust=True)
    try:
        await asyncio.to_thread(mark)
    except Exception:
        log.exception("job notify (mark) error")
    if retry or dead:
        log.warning("уведомления: отправлено %d, повтор %d, отброшено %d (%s)",
                    len(ok), len(retry), len(dead),
                    (retry + dead)[0][1] if (retry or dead) else "")


async def _job_retry(context):
    """Авто-ретрай: раз в RETRY_INTERVAL возвращает в очередь упавшие (failed/flood),
    что не исчерпали попытки и отлежали кулдаун. Их подхватит обычный логин-джоб."""
    def run():
        with db.connect() as conn:
            # Сначала гасим исчерпавших попытки (иначе они вечно висят «ждёт»),
            # потом поднимаем тех, кому ещё есть чем повторять.
            return worker.expire_exhausted(conn), worker.requeue_due(conn)
    try:
        async with _worker_lock:
            expired, requeued = await asyncio.to_thread(run)
    except Exception:
        log.exception("job retry error")
        return
    if requeued:
        log.info("авто-ретрай: вернул в очередь %d: %s", len(requeued), ", ".join(requeued))
    if expired:
        log.info("авто-ретрай: попытки исчерпаны у %d: %s", len(expired), ", ".join(expired))
        await _notify(context, _admin_all(),
                      "⛔ Попытки входа исчерпаны: " + ", ".join(expired) +
                      " — сами они уже не повторятся. Нужен ручной вход или новые креды.")


def _sweep_started_profiles() -> list[str]:
    """Останавливает «зависшие» управляемые профили (Started вне волны входа).
    Трогает только профили, чьи имена есть в нашей БД, — чужие/ручные окна не
    закрываем. Возвращает имена остановленных.

    Забронированные человеком (manual_hold) НЕ трогаем: иначе окно, открытое для
    ручной отладки, метёлка закрывает прямо под руками. У брони есть срок, так что
    защита от утечки браузеров сохраняется."""
    from core import undetectable
    with db.connect() as conn:
        managed = {undetectable.norm_name(a["name"]) for a in db.list_accounts(conn)}
    busy = {undetectable.norm_name(n) for n in manual_hold.held()}
    if busy & managed:
        log.info("метёлка: пропускаю занятые вручную: %s", ", ".join(sorted(busy & managed)))
    managed -= busy
    stopped = []
    try:
        started = undetectable.started_profiles()
    except undetectable.UndetectableError as exc:       # лежит — потерянные окна всё равно закроем
        log.warning("метёлка: антик не ответил (%s)", type(exc).__name__)
        started = []
    for p in started:
        if undetectable.norm_name(p.get("name")) in managed:
            try:
                undetectable.stop_profile(str(p.get("id")))
                try:                        # дать сохраниться, зависший замок снять
                    undetectable.release_lock(str(p.get("id")))
                except Exception:
                    pass
                stopped.append(str(p.get("name")))
            except Exception:
                log.warning("метёлка: не смог остановить %s", p.get("name"))
    # Наши окна, которые антик потерял, когда падал, и окна Telegram: в списке выше их нет.
    # Не из нашей базы — только старые: скрипт входа в Telegram мог пережить перезапуск сайта
    for b in profile_slots.leftovers():
        name = undetectable.norm_name(b.get("name"))
        if name in busy or (name not in managed
                            and time.time() - float(b.get("at") or 0) < LEFTOVER_AGE):
            continue
        if undetectable.close_browser(b["id"]):
            stopped.append(str(b.get("name") or b["id"]))
            try:
                undetectable.release_lock(b["id"])
            except Exception:               # антик лежит — замок снимет он сам или человек
                pass
    return stopped


async def _job_sweep(context):
    """Защита от утечки браузеров: под _worker_lock (т.е. не во время волны входа)
    гасит управляемые профили, оставшиеся Started. Закрытие после входа иногда не
    срабатывает — без метёлки открытые браузеры копятся и кладут VPS (100% CPU)."""
    try:
        async with _worker_lock:
            stopped = await asyncio.to_thread(_sweep_started_profiles)
    except Exception:
        log.exception("job sweep error")
        return
    if stopped:
        log.warning("метёлка: остановлено зависших профилей %d: %s",
                    len(stopped), ", ".join(stopped))
    # заодно чистим старые уведомления — иначе очередь растёт вечно
    def purge():
        with db.connect() as conn:
            return db.purge_notifications(conn, keep_days=NOTIFY_KEEP_DAYS)
    try:
        gone = await asyncio.to_thread(purge)
        if gone:
            log.info("очередь уведомлений: удалено старых записей %d", gone)
    except Exception:
        log.exception("job sweep (purge notifications) error")


# Доля осколков, выше которой вердикт считаем подозрительным: вероятно, /list отдал
# неполный список (а не полмира разом осиротело) — тогда НЕ метим и не пингуем.
ORPHAN_SUSPICIOUS_FRACTION = worker.ORPHAN_SUSPICIOUS_FRACTION   # один порог на весь код

ORPHAN_SETTING_KEY = worker.ORPHAN_SETTING_KEY   # последний список осколков (JSON): дедуп пингов и подтверждение осколков


def _orphan_scan(info: dict | None = None, only=None, notify=None):
    """Сверяет БД с антиком и находит осколки (профиль удалён, строка осталась).
    Возвращает (все_осколки, новые_осколки) или None, если сверку делать нельзя
    (антик пуст/недоступен или подозрительно много осколков — вероятно неполный /list).

    only — режим кнопки «Сверить с антиком» в панели. Отметка осколка освобождает его
    логин для выдачи другому аккаунту, а кнопку жмут за секунды до такой выдачи: один
    неполный /list снял бы защиту от дублей. Поэтому НОВЫЕ осколки по кнопке отмечаются
    только из only — имён, которые человек увидел и подтвердил (и лишь если их нет и в
    этом, свежем /list). Остальные найденные уходят в info["pending"] и ждут
    подтверждения или фоновой сверки. only=None — фоновая сверка: отмечает всех.
    notify — chat_id админов: сообщение о новых осколках ставится в очередь в той же
    транзакции, что и отметка (иначе при сбое о них не узнал бы никто — «новыми» они
    уже не будут).
    info — подробности для панели: reason — почему сверка не состоялась
    (unavailable/empty/suspicious; для suspicious ещё found и candidates), profiles —
    сколько профилей отдал антик, moved — обновлённые папки [(имя, было, стало)].

    Сеть (/list) ДО транзакции БД — внутри `with db.connect()` только чтение и одна
    запись настройки, без сетевых вызовов (иначе держали бы единственный слот
    писателя SQLite во время сети и роняли панель)."""
    from core import undetectable
    info = {} if info is None else info
    try:
        profiles = undetectable.list_profiles()
    except Exception:
        log.warning("сверка осколков: /list недоступен — пропускаю")
        info["reason"] = "unavailable"
        return None
    if not profiles:
        info["reason"] = "empty"
        return None
    info["profiles"] = len(profiles)
    with db.connect() as conn:
        accounts = db.list_accounts(conn)
        orphans = set(worker.find_orphans(accounts, profiles))
        # Доля — от строк, которые вообще могут быть осколками (с профилем, не снятые с
        # учёта): иначе пачка удалённых строк разбавляла бы защиту от неполного /list.
        candidates = [a for a in accounts if not db.is_removed(a)
                      and (a.get("profile_id") or a.get("cloud_id"))]
        if candidates and len(orphans) > len(candidates) * ORPHAN_SUSPICIOUS_FRACTION:
            log.warning("сверка осколков: подозрительно много (%d из %d) — /list, видимо, "
                        "неполный, не метим", len(orphans), len(candidates))
            info.update(reason="suspicious", found=len(orphans), candidates=len(candidates))
            return None
        prev = set(json.loads(db.get_setting(conn, ORPHAN_SETTING_KEY, "[]") or "[]"))
        marked = orphans if only is None else orphans & (prev | set(only))
        info["pending"] = sorted(orphans - marked)
        new = marked - prev
        db.set_setting(conn, ORPHAN_SETTING_KEY,
                       json.dumps(sorted(marked), ensure_ascii=False), by="orphan-scan")
        if new:
            for chat in sorted(notify or ()):
                db.enqueue_notify(conn, chat, _orphan_text(new))
        # Тот же живой /list — сверяем и папки: в панели — где профиль реально лежит
        # (его перекладывают/переименовывают папки прямо в антике).
        try:
            moved = worker.sync_folders(conn, accounts, profiles)
        except Exception:                 # сверка папок не должна ронять сверку осколков
            log.exception("сверка папок: ошибка — пропускаю")
            moved = []
        if moved:
            log.info("сверка папок: обновлено в панели %d", len(moved))
        info["moved"] = moved
        try:                              # профиль переименовали в антике — предложим человеку
            info["names"] = antik_names.plan(conn, profiles)
        except Exception:
            log.exception("сверка имён: ошибка — пропускаю")
    return marked, new


def _orphan_text(names) -> str:
    """Сообщение админам о новых осколках — одно для фоновой сверки и кнопки в панели."""
    return ("⚠ В антике нет профиля у аккаунтов, которые числятся в базе: "
            + _cap_list(sorted(names), 30, ", ")
            + "\nБот по ним не войдёт. Если аккаунт нужен — в панели «Заменить "
            "пачкой» строкой «имя логин:пароль» с теми же кредами: профиль "
            "создастся заново (нужен прокси в строке). Если не нужен (например, его "
            "перенесли в другую папку под новым именем) — «🗑 Убрать из очереди» в "
            "боте: строка уйдёт из базы, антик не трогается.")


DUP_SETTING_KEY = "dup_logins"           # последний набор логинов-дублей (JSON), чтобы не пинговать повторно


def _dup_scan():
    """Логины, выданные нескольким аккаунтам: два профиля входят в один VK-аккаунт
    (VK видит параллельные сессии), куки по логину ложатся в обе копии. Осколки
    (профиль удалён в антике, подтверждено фоновой сверкой) в дубли не входят, поэтому
    нужен живой /list: без антика прогон пропускается (None), а не шлёт ложных пингов.
    Возвращает (все, новые) как
    {логин: [имена]}; «новые» — логины, у которых появился аккаунт, которого в прошлый
    прогон не было (новый дубль или третий аккаунт на известном). Уменьшение дубля
    (кто-то убрал лишнюю копию) — не повод пинговать. Настройку пишем, только если
    набор изменился: без лишней записи (и блокировки) на каждом прогоне."""
    antik = worker.antik_snapshot()           # живой /list — до соединения с базой
    if not antik.ok:
        # без антика не отличить осколок от живого: пропускаем прогон, а не пингуем
        # «новыми» дублями, которые на деле осколки (и не переписываем сохранённый набор)
        log.warning("сверка дублей логинов: антик недоступен — пропускаю прогон")
        return None
    with db.connect() as conn:
        dups = db.duplicate_logins(conn, antik=antik)
        try:
            prev = json.loads(db.get_setting(conn, DUP_SETTING_KEY, "{}") or "{}")
        except ValueError:
            prev = {}
        if not isinstance(prev, dict):
            prev = {}
        if dups != prev:
            db.set_setting(conn, DUP_SETTING_KEY, json.dumps(dups, ensure_ascii=False),
                           by="dup-scan")
    return dups, {k: v for k, v in dups.items() if set(v) - set(prev.get(k) or [])}


async def _housekeep(context, reason: str) -> dict | None:
    """Уборка диска (housekeeping.run) — под _worker_lock: во время волны входа профиль
    открыт, его папку трогать нельзя. Одна за раз: флаг ставим ДО ожидания блокировки."""
    from core import housekeeping, undetectable
    import time as _time
    if _DISK_STATE["running"]:
        return None
    _DISK_STATE["running"] = True
    _DISK_STATE["housekeep_at"] = _time.time()   # и при сбое — не повторять каждый час
    try:
        # Папки удалённых профилей бот только считает (delete_orphans=False): при неполном
        # ответе антика за ними могут быть живые профили с куками — удаляет человек.
        async with _worker_lock:
            res = await asyncio.to_thread(
                housekeeping.run, housekeeping.PROFILES_DIR,
                ROOT / "logs", undetectable.list_profiles)
    except Exception:
        log.exception("уборка диска (%s): ошибка", reason)
        return None
    finally:
        _DISK_STATE["running"] = False
    log.info("уборка диска (%s): скриншотов %d (%.1f ГБ), профилей почищено %d (%.1f ГБ)",
             reason, res["logs"], res["logs_bytes"] / 1e9, res["slimmed"], res["slim_bytes"] / 1e9)
    for note in res.get("notes") or []:
        log.warning("уборка диска: %s", note)
    return res


async def _job_housekeep(context):
    await _housekeep(context, "по расписанию")


def _disk_free_gb() -> float:
    """Свободно на диске бота и на диске профилей антика — меньшее из двух."""
    from core import housekeeping
    paths = [str(ROOT)]
    if os.path.isdir(housekeeping.PROFILES_DIR):
        paths.append(housekeeping.PROFILES_DIR)
    return min(housekeeping.free_gb(p) for p in paths)


def _disk_alert_due(now: float) -> bool:
    """Пора ли пинговать о месте (не чаще раза в 12 ч). Отметка — в базе и в памяти:
    при полном диске база может не писать, а пинг каждый час — спам."""
    if now - _DISK_STATE["alert_at"] < DISK_ALERT_EVERY_SEC:
        return False
    try:
        with db.connect() as conn:
            last = float(db.get_setting(conn, DISK_ALERT_KEY, "0") or 0)
            if now - last < DISK_ALERT_EVERY_SEC:
                _DISK_STATE["alert_at"] = last   # помним НАСТОЯЩЕЕ время прошлого пинга
                return False
            db.set_setting(conn, DISK_ALERT_KEY, str(now), by="disk-check")
    except Exception:
        pass                                   # база могла не открыться — решает память
    _DISK_STATE["alert_at"] = now
    return True


async def _job_disk(context):
    """Раз в час — сколько свободно. Меньше DISK_ALERT_GB: сразу (без блокировки входов)
    чистим старые скриншоты, полная уборка — не чаще раза в 6 ч (она ждёт конца волны
    входа), и, если места всё равно мало, пинг админам (не чаще раза в 12 ч) — чтобы
    узнать до того, как кончится место и встанет база."""
    from core import housekeeping
    import time as _time
    try:
        free = await asyncio.to_thread(_disk_free_gb)
    except Exception:
        log.exception("проверка места на диске: ошибка")
        return
    if free >= DISK_ALERT_GB:
        return
    log.warning("мало места на диске: %.1f ГБ — чищу", free)
    try:
        await asyncio.to_thread(housekeeping.prune_logs, ROOT / "logs")
    except Exception:
        log.exception("уборка скриншотов: ошибка")
    # Полная уборка ждёт конца волны входа (блокировка) — запускаем ФОНОМ, чтобы проверка
    # места и пинг не висели за ней часами.
    if (not _DISK_STATE["running"]
            and _time.time() - _DISK_STATE["housekeep_at"] >= HOUSEKEEP_LOW_DISK_EVERY_SEC):
        task = asyncio.create_task(_housekeep(context, "мало места"))
        _BG_TASKS.add(task)
        task.add_done_callback(_BG_TASKS.discard)
    try:
        free = await asyncio.to_thread(_disk_free_gb)
    except Exception:
        return
    if free >= DISK_ALERT_GB or not await asyncio.to_thread(_disk_alert_due, _time.time()):
        return
    await _notify(context, _admin_all(),
                  f"💾 На сервере мало места: свободно {free:.1f} ГБ (порог {DISK_ALERT_GB:.0f} ГБ), "
                  "старые скриншоты удалены, полная уборка запущена. Когда место кончится, база перестанет открываться и у "
                  "сотрудников пропадёт доступ. Нужно расширить диск или удалить лишнее.")


async def _job_orphan(context):
    """Периодическая сверка осколков: профиль удалён в антике, а строка в БД осталась.
    Ничего не удаляем автоматически: помечаем (список в настройках) и пингуем админа
    только о НОВЫХ находках."""
    await asyncio.to_thread(antik_names.tidy)     # до сверки: ей достанутся уже верные имена
    try:
        res = await asyncio.to_thread(_orphan_scan)
    except Exception:
        log.exception("job orphan scan error")
        return
    if not res:
        return
    orphans, new = res
    if orphans:
        log.info("сверка осколков: всего %d, новых %d", len(orphans), len(new))
    if new:
        await _notify(context, _admin_all(), _orphan_text(new))


async def _job_dups(context):
    """Периодическая сверка дублей логинов (один логин у нескольких аккаунтов).
    Отдельная задача со своим интервалом. Осколки отсеивает по живому /list и списку
    фоновой сверки осколков; если антик недоступен — прогон пропускается."""
    try:
        res = await asyncio.to_thread(_dup_scan)
    except Exception:
        log.exception("job dup-login scan error")
        return
    if res is None:                          # антик недоступен — прогон пропущен
        return
    dups, new = res
    if dups:
        log.info("сверка дублей логинов: всего %d, новых %d", len(dups), len(new))
    if new:
        lines = [f"{', '.join(v)} (логин {k})" for k, v in sorted(new.items())]
        await _notify(context, _admin_all(),
                      "⚠ Один логин выдан нескольким аккаунтам: "
                      + _cap_list(lines, 20)
                      + "\nДва профиля входят в один VK-аккаунт — уберите лишнюю копию.")



_LOCK_SOCKET = None


def acquire_single_instance_lock() -> bool:
    """Не даём второму экземпляру бота стартовать: Telegram допускает только один
    getUpdates на токен, второй процесс ловит 409 Conflict и оба флапают. Держим
    bind на localhost-порту весь срок жизни процесса (ОС освободит при выходе).
    Возвращает True, если лок взят; False — бот уже запущен.

    SO_REUSEADDR НЕ ставим намеренно — иначе второй bind не упадёт."""
    global _LOCK_SOCKET
    import socket
    port = int(os.environ.get("VK_BOT_LOCK_PORT", "50571"))
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
    except OSError:
        s.close()
        return False
    _LOCK_SOCKET = s            # держим ссылку, чтобы сокет не закрыл сборщик
    return True


def main() -> None:
    from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                              MessageHandler, filters)

    _setup_logging()

    if not acquire_single_instance_lock():
        log.error("Бот уже запущен (порт-лок %s занят) — второй экземпляр не стартует. "
                  "Если это ошибка, поменяйте VK_BOT_LOCK_PORT.",
                  os.environ.get("VK_BOT_LOCK_PORT", "50571"))
        return

    async def _post_init(application):
        """Возвращаем обычную кнопку-меню (список команд).

        Раньше здесь висел Mini App: сайт открывался внутри Telegram. От него
        отказались — когда подпись входа не доезжала, человек попадал на заглушку
        «войдите через бота» и ходил по кругу. Вход теперь один: ссылка-автологин,
        она несёт подпись в адресе. Сбрасываем явно, иначе у тех, кому кнопку уже
        поставили раньше, она осталась бы навсегда."""
        try:
            from telegram import MenuButtonCommands
            await application.bot.set_chat_menu_button(menu_button=MenuButtonCommands())
        except Exception:
            log.exception("не удалось вернуть обычную кнопку-меню")

    app = Application.builder().token(load_token()).post_init(_post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("whoami", cmd_whoami))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("my", cmd_my_requests))
    app.add_handler(CommandHandler("employees", cmd_by_employee))
    app.add_handler(CommandHandler("apply", cmd_apply))
    app.add_handler(CommandHandler("requests", cmd_requests))
    app.add_handler(CommandHandler("log", cmd_log))
    app.add_handler(CommandHandler("site", cmd_site))
    app.add_handler(CommandHandler("testsite", cmd_testsite))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))

    async def _on_error(update, context):     # ошибки хендлеров — в лог (увидит админ)
        log.exception("handler error: %s", getattr(context, "error", None))

    app.add_error_handler(_on_error)

    if app.job_queue is not None:
        app.job_queue.run_repeating(_job_recreate, interval=RECREATE_INTERVAL, first=10)
        app.job_queue.run_repeating(_job_login, interval=LOGIN_TICK, first=20)
        app.job_queue.run_repeating(_job_retry, interval=RETRY_INTERVAL, first=RETRY_INTERVAL)
        app.job_queue.run_repeating(_job_notify, interval=NOTIFY_INTERVAL, first=15)
        if SWEEP_INTERVAL > 0:
            # первый раз — вскоре: окна, оставшиеся от прежнего запуска, занимают места входов
            app.job_queue.run_repeating(_job_sweep, interval=SWEEP_INTERVAL,
                                        first=min(60, SWEEP_INTERVAL))
        if ORPHAN_INTERVAL > 0:
            app.job_queue.run_repeating(_job_orphan, interval=ORPHAN_INTERVAL, first=120)
        if DUP_INTERVAL > 0:
            app.job_queue.run_repeating(_job_dups, interval=DUP_INTERVAL, first=150)
        if HOUSEKEEP_INTERVAL > 0:
            app.job_queue.run_repeating(_job_housekeep, interval=HOUSEKEEP_INTERVAL, first=3600)
        if DISK_CHECK_INTERVAL > 0:
            app.job_queue.run_repeating(_job_disk, interval=DISK_CHECK_INTERVAL, first=300)
        try:
            with db.connect() as conn:
                sched, at_once = login_schedule.load(conn), login_schedule.parallel(conn)
            plan = "логин раз в %ss по %d" % (sched["interval_sec"], at_once)
            if sched["window_on"]:
                plan += ", окно %s-%s МСК" % (sched["window_from"], sched["window_to"])
        except Exception:
            plan = "логин: настройки не прочитались, умолчания"
        log.info("Воркер: пересоздание %ss, %s, авто-ретрай %ss, метёлка %ss, сверка осколков %ss, "
                 "сверка дублей логинов %ss",
                 RECREATE_INTERVAL, plan, RETRY_INTERVAL, SWEEP_INTERVAL or 0, ORPHAN_INTERVAL or 0,
                 DUP_INTERVAL or 0)
    else:
        log.warning("job_queue недоступен — поставь python-telegram-bot[job-queue]. "
                    "Фоновый воркер НЕ запущен.")

    log.info("Бот запущен (polling). Ctrl+C для остановки.")
    app.run_polling()


if __name__ == "__main__":
    main()
