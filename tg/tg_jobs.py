"""Фоновые задачи над Telegram-аккаунтами: очередь и её исполнитель.

Проверка двадцати сессий идёт минут десять — в один запрос браузера это не
уложить. Поэтому сайт только СТАВИТ задачу (список аккаунтов и что с ними сделать),
а исполняет её поток внутри веб-приложения. Ход и итог лежат в базе, страница их
просто перечитывает.

Почему поток внутри веб-приложения, а не отдельная служба: файл сессии — это база
SQLite, и два процесса на одном файле его портят. Выдача кода (tg_code) уже держит
замок на аккаунт в памяти процесса; исполнитель берёт ТОТ ЖЕ замок, и «получить
код» с «проверить сессию» по одному аккаунту в одном процессе не сойдутся. От
второго процесса (тестовая копия сайта, скрипт, переживший перезапуск) защищает
замок-файл, который берёт сам скрипт на время работы, — см. tg_lock.

Правила исполнителя:

* **Строго по одному аккаунту.** Никакой параллельности: и замки проще, и к
  Telegram не уходит пачка одновременных входов с одного сервера.
* **Пауза между аккаунтами** — как в исходных программах. Аккаунт, до которого
  дело не дошло (нет файлов, занят), паузы не стоит.
* **Отмена — между аккаунтами.** Операцию посередине не рвём: оборванная смена
  пароля хуже доведённой.
* **Перезапуск сайта задачу не продолжает.** Что было «в работе» — помечается
  прерванным с пометкой «исход неизвестен», остальное — пропущенным. Молча
  повторять операцию над аккаунтом нельзя: она могла и пройти.
"""

from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from core import db
from profiles import profile_slots
from tg import tg_code, tg_config, tg_settings, tg_store
from tg.tg_lock import ProcessLock      # замок исполнителя: один на базу
from core.paths import ROOT

OPS = ROOT / "ops"

# Сколько ждём освобождения аккаунта, если по нему сейчас берут код: дольше, чем
# запрос кода может длиться. 180 с — под исходные сроки (45 + 90 + 30 = 165 с); если
# сроки в настройках длиннее, ожидание растёт вместе с ними (см. _lock_wait).
LOCK_WAIT = float(os.environ.get("VK_TG_JOB_LOCK_WAIT", "180"))
CODE_REQUEST_BASE = 165.0
# Как часто простаивающий исполнитель заглядывает в очередь, если его не разбудили.
POLL = 5.0
SLOT_POLL = 2.0                  # открыто максимум профилей — спросим снова через


@dataclass(frozen=True)
class Kind:
    title: str
    script: Path
    pause: tuple[float, float]   # пауза между аккаунтами, секунд (от и до)
    timeout: float               # сколько ждём ответа скрипта по одному аккаунту
    changing: bool = False       # меняет аккаунт: строже к ошибкам (см. HALT_STATES)


KINDS: dict[str, Kind] = {
    # Таймаут — с запасом над худшим случаем самого скрипта: три шага по 45 с
    # (подключение, авторизация, профиль), отключение 15 с и запуск интерпретатора.
    # Убить скрипт раньше значило бы записать живой сессии «нет связи».
    # Плюс вопрос @SpamBot: найти бота, написать, подождать ответ до 15 с.
    "check": Kind("Проверка сессий", OPS / "tg_check.py", (10.0, 30.0), 320.0),
    # Настройка: до восьми шагов с паузой 8–15 с между ними, девять запросов
    # приватности, загрузка аватара, расчёт пароля. Обычно это две-три минуты;
    # таймаут — с большим запасом: убитый посреди смены пароля скрипт хуже долгого.
    "setup": Kind("Настройка аккаунтов", OPS / "tg_setup.py", (25.0, 40.0), 900.0,
                  changing=True),
    # Пересоздание: два подключения, ожидание кода до полутора минут, пауза новой
    # сессии на связи 20–40 с. Обычно две-три минуты на аккаунт. Убитый по таймауту
    # скрипт аккаунт не теряет (см. tg_store.finish_swap), но вход мог уже пройти.
    "renew": Kind("Пересоздание сессий", OPS / "tg_renew.py", (40.0, 70.0), 600.0,
                  changing=True),
    "send": Kind("Рассылка", OPS / "tg_send.py", (8.0, 20.0), 180.0),
    # Вход в Telegram Web в профиле антика: обычно минута-две. Худший случай: связь
    # с Telegram 2×45 с, антик (список, создание, запуск) по 90 с, браузер — не дольше
    # tg_antik.BROWSER_BUDGET (360 с), остановка с проверкой до ~4 мин. Скрипт, убитый
    # по таймауту, оставил бы профиль открытым — поэтому запас.
    "antik": Kind("Вход в антике", OPS / "tg_antik.py", (20.0, 40.0), 900.0, changing=True),
}

# Изменяющую задачу такой итог по аккаунту останавливает ЦЕЛИКОМ: Telegram просит
# притормозить, либо аккаунт только что перестал работать — и пока человек не
# посмотрел почему, следующие аккаунты той же операцией не трогаем.
HALT_STATES = ("flood", "banned", "dead")

# С таким итогом последней проверки аккаунт в изменяющую задачу не берём вовсе.
UNFIT_STATES = ("dead", "banned")

# Причины, которые говорят о самой сессии (а не о файлах или о нашем сбое).
SESSION_STATES = ("dead", "banned", "flood", "network")

# Что означает итог проверки — этими же словами его показывает сайт.
CHECK_TEXT = {
    "alive": "сессия жива",
    "dead": "сессия не действует",
    "banned": "аккаунт заблокирован",
    "flood": "Telegram просит подождать",
    "network": "не удалось подключиться",
    "config": "JSON не годится",
    "files": "файлы не в порядке",
    "busy": "аккаунт был занят",
    "error": "проверить не удалось",
}


def _finish_check(conn, client: dict, data: dict) -> tuple[str, dict]:
    """Итог проверки: запомнить у аккаунта и вернуть (статус строки задачи, результат)."""
    if data.get("status") == "ok":
        info = {k: data.get(k) for k in
                ("user_id", "username", "first_name", "last_name", "premium")}
        spam = {k: data.get(k) or "" for k in ("spam", "spam_until", "spam_text")}
        if spam["spam"] in ("free", "limited"):
            info.update(spam)
        # «unknown» (бот не ответил) прежний ответ @SpamBot не затирает; прежний скрипт
        # спамблок не спрашивал вовсе
        db.tg_set_check(conn, client["id"], "alive", "", info)
        return "ok", {"state": "alive", **info, **({"spam": spam["spam"], "spam_text": spam["spam_text"]}
                                                    if spam["spam"] == "unknown" else {})}
    state = str(data.get("state") or "error")
    message = str(data.get("message") or CHECK_TEXT.get(state) or CHECK_TEXT["error"])
    if state == "busy":
        # С сессией работал другой процесс — мы её не открывали. Прошлый итог
        # проверки остаётся в силе: о самой сессии мы ничего нового не узнали.
        return "failed", {"state": state, "message": message}
    db.tg_set_check(conn, client["id"], state, message)
    # «JSON не годится» и «нет файла» — это не про сессию: проверки по сути не было.
    return (("skipped" if state in ("config", "files") else "failed"),
            {"state": state, "message": message})


def _finish_setup(conn, client: dict, data: dict) -> tuple[str, dict]:
    """Итог настройки. Раз скрипт дошёл до шагов — сессия жива, и это тоже
    запоминаем у аккаунта вместе со свежим именем и username."""
    steps = [s for s in (data.get("steps") or []) if isinstance(s, dict)]
    if data.get("stage") == "preflight":
        # До изменений дело не дошло. Если причина — в сессии (не действует, бан,
        # флуд, нет связи), это итог проверки, и его запоминаем у аккаунта. Иначе
        # (не сделалась копия файлов, не запустился скрипт) про сессию мы ничего не
        # узнали — прошлый итог проверки остаётся, причина видна в самой задаче.
        state = str(data.get("state") or "error")
        if data.get("status") != "ok" and state in SESSION_STATES:
            status, result = _finish_check(conn, client, data)
        else:
            status = "failed"
            result = {"state": state, "message": str(
                data.get("message") or CHECK_TEXT.get(state) or CHECK_TEXT["error"])}
        return status, {**result, "stage": "preflight"}
    info = {k: data.get(k) for k in
            ("user_id", "username", "first_name", "last_name", "premium")}
    state = str(data.get("state") or "error")
    if state in ("alive", "partial"):
        db.tg_set_check(conn, client["id"], "alive", "", info)
    elif state in CHECK_TEXT:
        db.tg_set_check(conn, client["id"], state, str(data.get("message") or CHECK_TEXT[state]))
    result = {"state": state, "steps": steps, "username": info.get("username") or ""}
    for key in ("message", "note", "wait"):
        if data.get(key):
            result[key] = data[key]
    return ("ok" if data.get("status") == "ok" else "failed"), result


def _finish_renew(conn, client: dict, data: dict) -> tuple[str, dict]:
    """Итог пересоздания сессии."""
    if data.get("stage") == "preflight":
        return _finish_setup(conn, client, data)     # до запроса кода — то же правило
    info = {k: data.get(k) for k in
            ("user_id", "username", "first_name", "last_name", "premium")}
    state = str(data.get("state") or "error")
    if state in ("alive", "partial"):
        db.tg_set_check(conn, client["id"], "alive", "", info)
    elif state in HALT_STATES:
        # Флуд и блокировка — про аккаунт целиком; «не действует» скрипт сообщает,
        # только когда умерла ПРЕЖНЯЯ сессия (про новую он пишет иначе).
        db.tg_set_check(conn, client["id"], state,
                        str(data.get("message") or CHECK_TEXT[state]))
    # Остальное (код не пришёл, нет связи) про установленную сессию ничего не говорит:
    # она на месте, прошлый итог проверки в силе, причина видна в самой задаче.
    result = {"state": state, "username": info.get("username") or "",
              "renewed": bool(data.get("renewed"))}
    for key in ("message", "note", "wait", "halt"):
        if data.get(key):
            result[key] = data[key]
    return ("ok" if data.get("status") == "ok" else "failed"), result


def _finish_antik(conn, client: dict, data: dict) -> tuple[str, dict]:
    """Итог входа в антике. Удался — сессия жива, и у аккаунта помним, когда и в
    каком профиле вошли. Не удался до подтверждения QR — правило как у настройки."""
    if data.get("status") == "ok":
        info = {k: data[k] for k in ("user_id", "username", "first_name", "last_name", "premium")
                if k in data}                   # чего в ответе нет — остаётся прежним
        info.update(antik_at=db._now(), antik_profile=str(data.get("profile") or ""),
                    antik_fail=None)            # прошлая неудача больше не актуальна
        db.tg_set_check(conn, client["id"], "alive", "", info)
        result = {"state": "alive", "username": info.get("username") or "",
                  "profile": info["antik_profile"], "created": bool(data.get("created")),
                  "already": bool(data.get("already"))}
        if data.get("note"):
            result["note"] = str(data["note"])
        return "ok", result
    if data.get("stage") == "preflight":
        return _finish_setup(conn, client, data)
    state = str(data.get("state") or "error")
    return "failed", {"state": state, "stage": "steps", "message": str(
        data.get("message") or CHECK_TEXT.get(state) or CHECK_TEXT["error"])}


FINISH = {"check": _finish_check, "setup": _finish_setup, "renew": _finish_renew,
          "antik": _finish_antik}


# --- секреты и файлы задач -------------------------------------------------------
# Пароль 2FA в базу не пишем (её копируют и выгружают), в командную строку тоже.
# Он живёт в памяти процесса под случайным ключом, ключ — в настройках задачи.
# Перезапуск сайта его стирает: задача с паролем тогда не выполняется, а говорит
# об этом — молча настроить аккаунты без пароля было бы хуже.

_secrets: dict[str, dict] = {}
_secrets_guard = threading.Lock()
# Сайт держит этот замок, пока готовит задачу (кладёт аватарки, запоминает пароль)
# и ставит её в очередь; уборка берёт его же. Иначе уборка, пришедшаяся между
# «файлы положены» и «задача записана», сочла бы их ничьими.
staging = threading.RLock()
# Папку моложе этого уборка не трогает: её могла только что создать вторая копия
# сайта (у неё свой процесс и свой замок), которая ещё не записала задачу.
FILES_GRACE = 600.0


def put_secret(data: dict) -> str:
    token = uuid.uuid4().hex
    with _secrets_guard:
        _secrets[token] = dict(data)
    return token


def get_secret(token) -> dict | None:
    with _secrets_guard:
        return _secrets.get(str(token or ""))


def files_root() -> Path:
    """Где лежат файлы задач (аватарки): рядом с базой, по папке на задачу."""
    return Path(db.DB_PATH).parent / "tg-job-files"


def new_files_dir() -> tuple[str, Path]:
    token = uuid.uuid4().hex
    path = files_root() / token
    path.mkdir(parents=True)
    return token, path


def sweep(conn) -> None:
    """Убирает пароли и файлы задач, которые уже не ждут и не идут. Зовётся после
    каждой задачи и при старте: отменённая в очереди задача до исполнителя не
    доходит, и прибрать за ней больше некому."""
    with staging:
        live_files, live_secrets = set(), set()
        for row in conn.execute(
                "SELECT params FROM tg_jobs WHERE status IN ('queued','running')"):
            try:
                params = json.loads(row[0] or "{}")
            except ValueError:
                continue
            live_files.add(str(params.get("files") or ""))
            live_secrets.add(str(params.get("secret") or ""))
        with _secrets_guard:
            for token in [t for t in _secrets if t not in live_secrets]:
                del _secrets[token]
        root = files_root()
        if not root.is_dir():
            return
        now = time.time()
        for child in root.iterdir():
            try:
                fresh = now - child.stat().st_mtime < FILES_GRACE
            except OSError:
                continue
            if child.is_dir() and child.name not in live_files and not fresh:
                shutil.rmtree(child, ignore_errors=True)


def _setup_payload(job: dict, item: dict, ctx: dict) -> dict:
    """Задание скрипту настройки на один аккаунт. ValueError — выполнить нельзя."""
    params, mine = job.get("params") or {}, item.get("params") or {}
    steps = params.get("steps") or {}
    task: dict = {k: True for k in ("drop_avatars", "privacy", "bio", "folders")
                  if steps.get(k)}
    if mine.get("name"):
        task["name"] = mine["name"]
    if mine.get("username"):
        # Свой username и общий запас: занят свой — скрипт возьмёт первый свободный.
        task["usernames"] = [mine["username"], *ctx.setdefault(
            "spare", list(params.get("spare_usernames") or []))]
    if mine.get("avatar"):
        path = files_root() / str(params.get("files") or "") / str(mine["avatar"])
        if not path.is_file():
            raise ValueError("файл аватара не найден — поставьте задачу заново")
        task["avatar"] = str(path)
    if steps.get("password"):
        secret = get_secret(params.get("secret"))
        if not secret or not secret.get("password"):
            raise ValueError("пароль 2FA не хранится между перезапусками сайта — "
                             "поставьте задачу заново")
        task["password"], task["hint"] = secret["password"], secret.get("hint") or ""
    if not task:
        raise ValueError("для этого аккаунта в задаче ничего не назначено")
    return task


def _setup_learn(ctx: dict, payload: dict, data: dict) -> None:
    """Что из ответа скрипта касается следующих аккаунтов: запасные username,
    которые он занял или нашёл занятыми, больше никому не предлагаем."""
    spare = ctx.get("spare")
    if not spare:
        return
    gone = {str(u).lower() for u in (data.get("usernames_spent") or [])}
    used = str(data.get("username") or "").lower()
    own = str((payload.get("usernames") or [""])[0]).lower()
    if used and used != own:
        gone.add(used)
    ctx["spare"] = [u for u in spare if u.lower() not in gone]


def _send_payload(job: dict, item: dict, ctx: dict) -> dict:
    """Задание скрипту рассылки: список ботов и текстов одинаков для всех аккаунтов."""
    params = job.get("params") or {}
    tasks = params.get("tasks") or []
    if not tasks:
        raise ValueError("список сообщений пуст")
    return {"tasks": tasks}


PAYLOAD = {"setup": _setup_payload, "send": _send_payload}
LEARN = {"setup": _setup_learn}


def _kind_name(kind: Kind) -> str:
    return next((name for name, known in KINDS.items() if known is kind), "")


def _pause(kind: Kind) -> float:
    """Пауза перед следующим аккаунтом — из настроек раздела, читается каждый раз:
    новое значение действует уже со следующего аккаунта идущей задачи."""
    return random.uniform(*tg_settings.pause(tg_settings.current(), _kind_name(kind),
                                             kind.pause))


def _limit(kind: Kind, values: dict) -> float:
    """Сколько ждём ответа скрипта. Запас в Kind рассчитан под таймаут подключения
    45 с и паузу между шагами до 15 с; длиннее настройки — длиннее и запас, иначе
    сайт убивал бы скрипт, который просто делает то, что ему задали."""
    limit = kind.timeout * tg_settings.stretch(values)
    if kind is KINDS.get("setup"):
        limit += 8 * max(0.0, values["step_pause_max"] - 15.0)
    return limit


def _lock_wait(values: dict) -> float:
    longest = values["connect_timeout"] + values["code_wait"] + 30.0   # как в tg_code
    return LOCK_WAIT * max(1.0, longest / CODE_REQUEST_BASE)


class Runner:
    """Исполнитель очереди. Один на процесс; запускается при старте веб-приложения."""

    def __init__(self, run=subprocess.run, pause=None):
        self._run = run
        self._pause = pause or _pause
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._plock: ProcessLock | None = None
        self._unclosed: tuple[int, str, str] | None = None   # задача, которую не дала закрыть база

    # --- жизнь потока -----------------------------------------------------------

    def start(self) -> bool:
        """Запускает исполнитель. False — очередь уже исполняет другой процесс на этой
        же базе: этот её пока не трогает и ничего не «восстанавливает», но продолжает
        пробовать занять место — если тот процесс остановят, очередь не осиротеет."""
        if self._thread and self._thread.is_alive():
            return self._plock is not None
        self._stop.clear()
        try:
            owner = self._own()
        except Exception as exc:
            # База занята или замок недоступен. Это не повод не запустить сайт: поток
            # стартует и повторит попытку сам (см. _loop).
            print(f"[tg-jobs] очередь пока не занята: {type(exc).__name__}: {exc}",
                  file=sys.stderr, flush=True)
            owner = None
        if owner is False:
            print("[tg-jobs] очередь исполняет другой процесс — здесь ждём, пока он уйдёт",
                  file=sys.stderr, flush=True)
        self._thread = threading.Thread(target=self._loop, name="tg-jobs", daemon=True)
        self._thread.start()
        return bool(owner)

    def _own(self) -> bool:
        """Наш ли замок исполнителя. Не наш — пробуем занять; получилось — значит,
        прежний исполнитель умер, и его «идущие» задачи исполнять уже некому."""
        if self._plock:
            return True
        plock = ProcessLock(Path(db.DB_PATH).parent / "tg-jobs.lock")
        if not plock.acquire():
            return False
        try:
            with db.connect() as conn:
                db.tg_jobs_recover(conn)
        except Exception:
            plock.release()              # не восстановили — замок не держим, попробуем позже
            raise
        self._plock = plock
        self._sweep()
        return True

    @property
    def owns(self) -> bool:
        """Исполняет ли очередь именно этот процесс. Только ему можно доверить
        пароль 2FA: тот живёт в памяти процесса и до другого не дойдёт."""
        return self._plock is not None

    def _sweep(self) -> None:
        """Уборка паролей и файлов закрытых задач. Сбой уборки — не повод ни считать
        задачу незакрытой, ни отказываться от очереди."""
        try:
            with db.connect() as conn:
                sweep(conn)
        except Exception as exc:
            print(f"[tg-jobs] уборка не удалась: {type(exc).__name__}: {exc}",
                  file=sys.stderr, flush=True)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout)
        # Замок отдаём, только когда поток точно закончил: иначе другой процесс
        # начал бы «восстанавливать» задачу, над которой мы ещё работаем.
        if self._plock and not (self._thread and self._thread.is_alive()):
            self._plock.release()
            self._plock = None

    def wake(self) -> None:
        """Поставили новую задачу — не ждать очередного опроса."""
        self._wake.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                worked = self._own() and self.run_next()
            except Exception as exc:    # поток не должен умереть из-за одной задачи
                print(f"[tg-jobs] сбой исполнителя: {type(exc).__name__}: {exc}",
                      file=sys.stderr, flush=True)
                worked = False
            if not worked:
                self._wake.wait(POLL)
                self._wake.clear()

    # --- одна задача ------------------------------------------------------------

    def run_next(self) -> bool:
        """Берёт из очереди и исполняет одну задачу. False — очередь пуста."""
        if self._unclosed:               # сначала долг: см. _close
            self._close(*self._unclosed)
        with db.connect() as conn:
            job = db.tg_job_next(conn)
            if not job:
                return False
            if not db.tg_job_start(conn, job["id"]):
                return True                      # успели отменить — берём следующую
            items = db.tg_job_items(conn, job["id"])
        reason = ""
        try:
            final, reason = self._work(job, items)
        except Exception as exc:
            # Сбой вокруг аккаунта (например, база на миг недоступна). Задачу всё
            # равно закрываем: брошенная «в работе», она держала бы свои аккаунты
            # занятыми до перезапуска сайта — ни удалить, ни перенести, ни проверить.
            print(f"[tg-jobs] задача {job['id']} оборвалась: {type(exc).__name__}: {exc}",
                  file=sys.stderr, flush=True)
            final = "interrupted"
        self._close(job["id"], final, reason)
        return True

    def _close(self, job_id: int, final: str, reason: str = "") -> None:
        """Закрывает задачу. Если база не дала (занята, диск полон) — помним долг и
        закрываем при следующем проходе: брошенная «в работе», задача держала бы свои
        аккаунты занятыми до перезапуска сайта, а новую из очереди никто бы не взял."""
        self._unclosed = (job_id, final, reason)
        with db.connect() as conn:
            db.tg_job_finish(conn, job_id, final, reason=reason)
        self._unclosed = None
        self._sweep()                    # пароль и аватарки закрытой задачи больше не нужны

    def _work(self, job: dict, items: list[dict]) -> tuple[str, str]:
        """Проходит аккаунты задачи. Вернёт, чем её закрыть, и причину для тех
        аккаунтов, до которых дело не дошло (пусто — причина обычная)."""
        kind = KINDS.get(job["kind"])
        ctx: dict = {}                   # что задача помнит от аккаунта к аккаунту
        for n, item in enumerate(items):
            halt = self._halt(job["id"])
            place = None
            if not halt and job["kind"] == "antik":      # откроет профиль — нужно место
                halt, place = self._place(job["id"], item["name"])
            if halt:
                return halt, ""
            try:
                with db.connect() as conn:
                    db.tg_job_item_start(conn, item["id"])
                try:
                    status, result, touched = self._run_item(job, kind, item, ctx)
                except Exception as exc:         # итог аккаунта обязан быть записан
                    status, touched = "failed", True
                    result = {"state": "error", "message": f"{type(exc).__name__}: {exc}"}
            finally:
                if place:
                    place.release()
            if job["kind"] == "antik" and status != "ok" and not touched:
                result = {**result, "stage": "preflight"}     # до Telegram не дошли
            with db.connect() as conn:
                db.tg_job_item_finish(conn, item["id"], status, result)
                if job["kind"] == "antik" and status != "ok" and item.get("client_id"):
                    # у аккаунта — чем кончилась последняя попытка (любая неудача:
                    # занят, сбой скрипта, пропуск), чтобы в списке не висело старое «вошёл»
                    try:
                        if not result.get("message"):
                            result = {**result, "message": CHECK_TEXT.get(
                                result.get("state"), CHECK_TEXT["error"])}
                        db.tg_antik_failed(conn, item["client_id"], result)
                    except Exception as exc:     # noqa: BLE001 — итог задачи важнее
                        print(f"[tg-jobs] не записали неудачу входа: {exc}", file=sys.stderr)
            if kind and kind.changing and (result.get("state") in HALT_STATES
                                           or result.get("halt")):
                why = result.get("message") or CHECK_TEXT.get(result.get("state"), "")
                return "halted", (f"задача остановлена: «{item['name']}» — {why}. "
                                  "Разберитесь с ним, прежде чем продолжать")
            if touched and n < len(items) - 1:
                halt = self._rest(job["id"], kind)
                if halt:
                    return halt, ""
        return "done", ""

    def _halt(self, job_id: int) -> str:
        """Чем закрыть задачу, если дальше идти нельзя: сайт останавливают
        («interrupted») или задачу отменили («cancelled»). Пусто — продолжаем."""
        if self._stop.is_set():
            return "interrupted"
        with db.connect() as conn:
            return "cancelled" if db.tg_job_cancel_requested(conn, job_id) else ""

    def _place(self, job_id: int, name: str = "") -> tuple[str, ProcessLock | None]:
        """Ждёт место в общем счёте открытых профилей (profile_slots): (причина
        остановки, место)."""
        slots = profile_slots.Slots(profile_slots.WORK)
        try:
            while True:
                place = slots.take(who=name)
                if place:
                    return "", place
                self._stop.wait(SLOT_POLL)
                halt = self._halt(job_id)
                if halt:
                    return halt, None
        finally:
            slots.drop()

    def _rest(self, job_id: int, kind: Kind) -> str:
        """Пауза перед следующим аккаунтом. Вернёт причину остановки, если за это
        время попросили остановиться (см. _halt)."""
        left = float(self._pause(kind))
        while left > 0:
            halt = self._halt(job_id)
            if halt:
                return halt
            step = min(1.0, left)
            self._stop.wait(step)
            left -= step
        return ""

    def _run_item(self, job: dict, kind: Kind | None, item: dict,
                  ctx: dict | None = None) -> tuple[str, dict, bool]:
        """(статус, результат, ходили ли к Telegram) по одному аккаунту."""
        ctx = {} if ctx is None else ctx
        if kind is None:
            return "skipped", {"message": f"неизвестный вид задачи: {job['kind']}"}, False
        with db.connect() as conn:
            client = db.tg_get_client(conn, item["client_id"]) if item["client_id"] else None
        if not client:
            return "skipped", {"message": "аккаунт удалён"}, False
        if client.get("status") != "ready" or not client.get("group_owner"):
            return "skipped", {"state": "config",
                               "message": client.get("error") or "файлы аккаунта не готовы"}, False
        session = tg_store.session_file(client["group_owner"], client["group_number"],
                                        client["name"], client.get("group_title") or "")
        json_path = tg_store.file_path(session.parent, "json")
        payload = None
        if job["kind"] in PAYLOAD:
            try:
                payload = PAYLOAD[job["kind"]](job, item, ctx)
            except ValueError as exc:
                return "skipped", {"message": str(exc)}, False
        values = tg_settings.current()
        if job["kind"] == "setup" and payload is not None:
            payload["pause"] = [values["step_pause_min"], values["step_pause_max"]]

        lock = tg_code.lock_for(session)
        if not lock.acquire(timeout=_lock_wait(values)):
            return "failed", {"state": "busy",
                              "message": "аккаунт занят другим запросом — повторите позже"}, False
        try:
            # Пока ждали замок, группу могли переименовать или перенести — её папка
            # теперь в другом месте. Идти по старому пути значило бы записать живому
            # аккаунту «файл сессии не найден».
            with db.connect() as conn:
                now = db.tg_get_client(conn, item["client_id"])
            if not now or not now.get("group_owner"):
                return "skipped", {"message": "аккаунт удалён"}, False
            if tg_store.session_file(now["group_owner"], now["group_number"], now["name"],
                                     now.get("group_title") or "") != session:
                return "failed", {"state": "busy",
                                  "message": "файлы аккаунта только что перенесли — "
                                             "повторите"}, False
            tg_config.fill_file_quiet(json_path)
            data = self._call(kind, session, json_path, payload, values)
        finally:
            lock.release()
        if job["kind"] in LEARN:
            LEARN[job["kind"]](ctx, payload or {}, data)
        with db.connect() as conn:
            status, result = FINISH[job["kind"]](conn, client, data)
        return status, result, True

    def _call(self, kind: Kind, session: Path, json_path: Path,
              payload: dict | None = None, values: dict | None = None) -> dict:
        """Запускает скрипт на один аккаунт и возвращает его ответ словарём.
        payload — задание скрипту; уходит в stdin (в нём бывает пароль 2FA), одной
        строкой ASCII: кодировка консоли Windows её не испортит.
        values — настройки раздела (таймаут подключения, свой список устройств)."""
        values = values or tg_settings.defaults()
        cmd = [sys.executable, str(kind.script), "--session", str(session),
               "--json", str(json_path), "--timeout", f"{values['connect_timeout']:g}"]
        if kind is KINDS.get("renew"):
            pool = tg_settings.pool_path()
            if pool:
                cmd += ["--pool", str(pool)]
        extra = {} if payload is None else {"input": json.dumps(payload, ensure_ascii=True)}
        try:
            p = self._run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=_limit(kind, values), **extra)
        except subprocess.TimeoutExpired:
            # Изменяющий скрипт, убитый по таймауту, мог успеть часть работы.
            if kind.changing:
                return {"status": "error", "state": "error", "stage": "steps",
                        "message": "скрипт не ответил вовремя и был остановлен — исход "
                                   "неизвестен, проверьте аккаунт"}
            return {"status": "error", "state": "network",
                    "message": "скрипт не ответил вовремя"}
        except OSError as exc:
            return {"status": "error", "state": "error", "stage": "preflight",
                    "message": f"не удалось запустить скрипт: {exc}"}
        try:
            return tg_code.parse_answer(p.stdout)
        except tg_code.CodeError:
            if kind.changing:
                return {"status": "error", "state": "error", "stage": "steps",
                        "message": "скрипт ответил не по формату — исход неизвестен, "
                                   "проверьте аккаунт"}
            return {"status": "error", "state": "error",
                    "message": "скрипт ответил не по формату"}


runner = Runner()
