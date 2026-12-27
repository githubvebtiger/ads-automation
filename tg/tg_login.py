"""Создание сессии входом по номеру: сайт ведёт скрипт ops/tg_create.py, пока человек
вводит код подтверждения.

В очередь задач (tg_jobs) это не ложится: там аккаунты идут сами, по одному, а здесь
посреди работы нужен ответ человека. Поэтому скрипт запускается сразу, отдельным
процессом, и живёт между запросами страницы: «запросить код» — «вот код» — «вот
пароль». Здесь — учёт таких процессов и разговор с ними строками JSON.

Правила:

* **Секреты — только по проводу.** Телефон, прокси, пароль 2FA и код уходят скрипту в
  stdin; в командной строке, в базе и в журнале их нет.
* **Файлы — в рабочей папке, не в хранилище.** `<папка базы>/tg-create/<ключ>/`.
  В группу их кладёт сайт, когда скрипт ответил «ok» (см. webapp). Папку с меткой
  `authorized` (сессия вошла в аккаунт) уборка не трогает никогда: если сайт упал
  между «вошли» и «положили в группу», файлы остаются человеку.
* **Брошенный вход не висит.** Скрипт сам выходит, не дождавшись кода пять минут;
  сайт добивает то, что молчит дольше, и убирает за ним папку.
"""

from __future__ import annotations

import json
import queue
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from core import db
from tg import tg_store
from core.paths import ROOT

SCRIPT = ROOT / "ops" / "tg_create.py"
MARK = "authorized"           # то же имя, что в скрипте
START_WAIT = 150.0            # подключение и запрос кода: два шага по 45 с и запас
ANSWER_WAIT = 420.0           # вход, пауза новой сессии на связи, запись на диск:
                              # больше суммы всех таймаутов скрипта после кода (~340 с)
IDLE = 420.0                  # столько молчащий вход живёт (скрипт сам ждёт код 300 с)
STALE = 3600.0                # папку без метки и без процесса старше этого убираем
MAX_ACTIVE = 3                # одновременных входов: больше — уже не «руками»


class LoginError(Exception):
    """Ошибка, которую можно показать человеку как есть."""


class _Login:
    def __init__(self, token, proc, folder, group_id, name, phone, by):
        self.token, self.proc, self.folder = token, proc, folder
        self.group_id, self.name, self.phone, self.by = group_id, name, phone, by
        self.stem = tg_store.safe_part(name)     # под этим именем скрипт пишет файлы
        self.lines: queue.Queue = queue.Queue()
        self.busy = threading.Lock()         # один запрос к скрипту за раз
        self.touched = time.monotonic()
        self.stretch = 1.0                       # см. start(): поправка на таймаут


_logins: dict[str, _Login] = {}
_guard = threading.Lock()


def root() -> Path:
    return Path(db.DB_PATH).parent / "tg-create"


def _pump(login: _Login) -> None:
    """Строки ответа скрипта — в очередь. Конец вывода — None."""
    try:
        for line in iter(login.proc.stdout.readline, b""):
            try:
                data = json.loads(line.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if isinstance(data, dict):
                login.lines.put(data)
    except (OSError, ValueError):
        pass
    finally:
        login.lines.put(None)


def _say(login: _Login, payload: dict) -> None:
    try:
        login.proc.stdin.write((json.dumps(payload, ensure_ascii=True) + "\n").encode("ascii"))
        login.proc.stdin.flush()
    except (OSError, ValueError):
        raise LoginError("скрипт входа уже завершился — начните заново") from None


def _hear(login: _Login, wait: float) -> dict:
    try:
        answer = login.lines.get(timeout=wait)
        text = "скрипт входа завершился без ответа"
    except queue.Empty:
        _kill(login)
        answer, text = None, "скрипт входа не ответил вовремя и был остановлен"
    if answer is None:
        # Метка значит, что сессия успела войти в аккаунт: её файлы остаются на
        # сервере, и человек должен об этом узнать, а не только об ошибке.
        kept = (login.folder / MARK).exists()
        return {"status": "error", "state": "error", "kept": kept,
                "message": text + (", хотя сессия уже вошла в аккаунт" if kept else "")}
    return answer


def _kill(login: _Login) -> None:
    try:
        login.proc.kill()
    except OSError:
        pass
    for stream in (login.proc.stdin, login.proc.stdout):
        try:
            stream.close()
        except (OSError, ValueError, AttributeError):
            pass


def _forget(login: _Login, keep: bool = False) -> None:
    """Закрывает вход: процесс, запись о нём и рабочая папка. Папку с меткой
    (сессия вошла в аккаунт) оставляем всегда — и по просьбе keep тоже."""
    with _guard:
        _logins.pop(login.token, None)
    _kill(login)
    try:
        login.proc.wait(timeout=5)
    except (subprocess.TimeoutExpired, OSError):
        pass
    if not keep and not (login.folder / MARK).exists():
        shutil.rmtree(login.folder, ignore_errors=True)


def reap(now=None) -> None:
    """Убирает брошенные входы и их папки. Зовётся при каждом новом входе."""
    now = time.monotonic() if now is None else now
    # Брошенный — молчит дольше IDLE; либо его скрипт уже вышел сам (устал ждать код),
    # а запрос от страницы так и не пришёл. Держать за таким номер и место незачем.
    with _guard:
        dead = [x for x in _logins.values() if not x.busy.locked()
                and (now - x.touched > IDLE * x.stretch or x.proc.poll() is not None)]
    for login in dead:
        _forget(login)
    base = root()
    if not base.is_dir():
        return
    with _guard:
        live = {x.folder.name for x in _logins.values()}
    for child in base.iterdir():
        try:
            old = time.time() - child.stat().st_mtime > STALE
        except OSError:
            continue
        if child.is_dir() and child.name not in live and old and not (child / MARK).exists():
            shutil.rmtree(child, ignore_errors=True)


def _get(token, by) -> _Login:
    with _guard:
        login = _logins.get(str(token or ""))
    if not login or login.by != str(by):
        raise LoginError("этот вход уже завершён — начните заново")
    return login


def start(group_id: int, name: str, phone: str, proxy: str, password: str, by,
          popen=subprocess.Popen, timeout: float | None = None, pool=None) -> tuple[str, dict]:
    """Запускает вход и ждёт первого ответа скрипта: «нужен код» либо ошибка.
    Вернёт (ключ входа, ответ). После ошибки вход уже закрыт.
    timeout — таймаут одного запроса к Telegram (None — тот, что в скрипте);
    pool — путь к своему списку устройств (None — встроенный)."""
    reap()
    with _guard:
        if len(_logins) >= MAX_ACTIVE:
            raise LoginError("слишком много входов одновременно — закончите начатые")
        if any(x.phone == phone for x in _logins.values()):
            raise LoginError("по этому номеру вход уже идёт")
        if any(x.group_id == group_id and x.name.casefold() == name.casefold()
               for x in _logins.values()):
            raise LoginError("аккаунт с таким наименованием уже создаётся")
        token = uuid.uuid4().hex
        folder = root() / token
        try:
            folder.mkdir(parents=True)
            proc = popen([sys.executable, str(SCRIPT)], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as exc:
            shutil.rmtree(folder, ignore_errors=True)
            raise LoginError(f"не удалось запустить скрипт входа: {exc}") from None
        login = _Login(token, proc, folder, group_id, name, phone, str(by))
        # Запасы ожидания рассчитаны под таймаут 45 с; длиннее таймаут — длиннее и они.
        login.stretch = max(1.0, float(timeout) / 45.0) if timeout else 1.0
        _logins[token] = login
    threading.Thread(target=_pump, args=(login,), name="tg-login", daemon=True).start()
    with login.busy:
        try:
            task = {"phone": phone, "proxy": proxy, "password": password or None,
                    "dir": str(folder), "name": login.stem}
            if timeout:
                task["timeout"] = float(timeout)
            if pool:
                task["pool"] = str(pool)
            _say(login, task)
        except LoginError:
            _forget(login)
            raise
        answer = _hear(login, START_WAIT * login.stretch)
        login.touched = time.monotonic()         # простой считаем от «нужен код»
    if answer.get("status") != "need_code":
        _forget(login, keep=bool(answer.get("kept")))
    return token, answer


def reply(token, payload: dict, by) -> tuple[dict, "_Login"]:
    """Передаёт скрипту код или пароль и ждёт ответа. Вернёт (ответ, вход). После
    ответа «ok» вход остаётся открытым: файлы забирает webapp и закрывает его сам
    (close). После ошибки вход уже закрыт."""
    login = _get(token, by)
    if not login.busy.acquire(blocking=False):
        raise LoginError("по этому входу уже идёт запрос — дождитесь ответа")
    try:
        login.touched = time.monotonic()
        try:
            _say(login, payload)
        except LoginError:
            _forget(login)
            raise
        answer = _hear(login, ANSWER_WAIT * login.stretch)
        login.touched = time.monotonic()
    finally:
        login.busy.release()
    if answer.get("status") not in ("need_code", "need_password", "ok"):
        _forget(login, keep=bool(answer.get("kept")))
    return answer, login


def files(login: "_Login") -> dict[str, bytes]:
    """Готовая пара файлов из рабочей папки — для tg_store.save_client_files."""
    try:
        return {"session": (login.folder / (login.stem + ".session")).read_bytes(),
                "json": (login.folder / (login.stem + ".json")).read_bytes()}
    except OSError as exc:
        raise LoginError(f"файлы новой сессии не читаются: {exc}") from None


def close(login: "_Login", keep: bool = False) -> None:
    """Закрывает вход. keep=False — файлы уже лежат в группе, рабочая папка не нужна."""
    if not keep:
        try:
            (login.folder / MARK).unlink()
        except OSError:
            pass
    _forget(login, keep=keep)


def cancel(token, by) -> None:
    """Человек передумал. Скрипту говорим «отмена» — он выйдет сам и приберётся."""
    login = _get(token, by)
    if not login.busy.acquire(blocking=False):
        raise LoginError("вход уже выполняется — дождитесь ответа")
    try:
        try:
            _say(login, {"cancel": True})
            login.lines.get(timeout=20)
        except (LoginError, queue.Empty):
            pass
    finally:
        login.busy.release()
    _forget(login)
