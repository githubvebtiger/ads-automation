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

import os
import random
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

import db
import tg_code
import tg_config
import tg_store
from tg_lock import ProcessLock      # замок исполнителя: один на базу

OPS = Path(__file__).parent / "ops"

# Сколько ждём освобождения аккаунта, если по нему сейчас берут код. Запрос кода
# идёт до двух с половиной минут — ждём дольше, чем он может длиться.
LOCK_WAIT = float(os.environ.get("VK_TG_JOB_LOCK_WAIT", "180"))
# Как часто простаивающий исполнитель заглядывает в очередь, если его не разбудили.
POLL = 5.0


@dataclass(frozen=True)
class Kind:
    title: str
    script: Path
    pause: tuple[float, float]   # пауза между аккаунтами, секунд (от и до)
    timeout: float               # сколько ждём ответа скрипта по одному аккаунту


KINDS: dict[str, Kind] = {
    # Таймаут — с запасом над худшим случаем самого скрипта: три шага по 45 с
    # (подключение, авторизация, профиль), отключение 15 с и запуск интерпретатора.
    # Убить скрипт раньше значило бы записать живой сессии «нет связи».
    "check": Kind("Проверка сессий", OPS / "tg_check.py", (10.0, 30.0), 200.0),
}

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
        db.tg_set_check(conn, client["id"], "alive", "", info)
        return "ok", {"state": "alive", **info}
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


FINISH = {"check": _finish_check}


class Runner:
    """Исполнитель очереди. Один на процесс; запускается при старте веб-приложения."""

    def __init__(self, run=subprocess.run, pause=None):
        self._run = run
        self._pause = pause or (lambda kind: random.uniform(*kind.pause))
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._plock: ProcessLock | None = None
        self._unclosed: tuple[int, str] | None = None   # задача, которую не дала закрыть база

    # --- жизнь потока -----------------------------------------------------------

    def start(self) -> bool:
        """Запускает исполнитель. False — очередь уже исполняет другой процесс на этой
        же базе: этот её пока не трогает и ничего не «восстанавливает», но продолжает
        пробовать занять место — если тот процесс остановят, очередь не осиротеет."""
        if self._thread and self._thread.is_alive():
            return self._plock is not None
        self._stop.clear()
        owner = self._own()
        if not owner:
            print("[tg-jobs] очередь исполняет другой процесс — здесь ждём, пока он уйдёт",
                  file=sys.stderr, flush=True)
        self._thread = threading.Thread(target=self._loop, name="tg-jobs", daemon=True)
        self._thread.start()
        return owner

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
        return True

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
        try:
            final = self._work(job, items)
        except Exception as exc:
            # Сбой вокруг аккаунта (например, база на миг недоступна). Задачу всё
            # равно закрываем: брошенная «в работе», она держала бы свои аккаунты
            # занятыми до перезапуска сайта — ни удалить, ни перенести, ни проверить.
            print(f"[tg-jobs] задача {job['id']} оборвалась: {type(exc).__name__}: {exc}",
                  file=sys.stderr, flush=True)
            final = "interrupted"
        self._close(job["id"], final)
        return True

    def _close(self, job_id: int, final: str) -> None:
        """Закрывает задачу. Если база не дала (занята, диск полон) — помним долг и
        закрываем при следующем проходе: брошенная «в работе», задача держала бы свои
        аккаунты занятыми до перезапуска сайта, а новую из очереди никто бы не взял."""
        self._unclosed = (job_id, final)
        with db.connect() as conn:
            db.tg_job_finish(conn, job_id, final)
        self._unclosed = None

    def _work(self, job: dict, items: list[dict]) -> str:
        """Проходит аккаунты задачи. Вернёт, чем её закрыть."""
        kind = KINDS.get(job["kind"])
        final = "done"
        for n, item in enumerate(items):
            halt = self._halt(job["id"])
            if halt:
                final = halt
                break
            with db.connect() as conn:
                db.tg_job_item_start(conn, item["id"])
            try:
                status, result, touched = self._run_item(job, kind, item)
            except Exception as exc:             # итог аккаунта обязан быть записан
                status, touched = "failed", True
                result = {"state": "error", "message": f"{type(exc).__name__}: {exc}"}
            with db.connect() as conn:
                db.tg_job_item_finish(conn, item["id"], status, result)
            if touched and n < len(items) - 1:
                halt = self._rest(job["id"], kind)
                if halt:
                    final = halt
                    break
        return final

    def _halt(self, job_id: int) -> str:
        """Чем закрыть задачу, если дальше идти нельзя: сайт останавливают
        («interrupted») или задачу отменили («cancelled»). Пусто — продолжаем."""
        if self._stop.is_set():
            return "interrupted"
        with db.connect() as conn:
            return "cancelled" if db.tg_job_cancel_requested(conn, job_id) else ""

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

    def _run_item(self, job: dict, kind: Kind | None, item: dict) -> tuple[str, dict, bool]:
        """(статус, результат, ходили ли к Telegram) по одному аккаунту."""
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

        lock = tg_code.lock_for(session)
        if not lock.acquire(timeout=LOCK_WAIT):
            return "failed", {"state": "busy",
                              "message": "аккаунт занят другим запросом — повторите позже"}, False
        try:
            tg_config.fill_file_quiet(json_path)
            data = self._call(kind, session, json_path)
        finally:
            lock.release()
        with db.connect() as conn:
            status, result = FINISH[job["kind"]](conn, client, data)
        return status, result, True

    def _call(self, kind: Kind, session: Path, json_path: Path) -> dict:
        """Запускает скрипт на один аккаунт и возвращает его ответ словарём."""
        cmd = [sys.executable, str(kind.script), "--session", str(session),
               "--json", str(json_path)]
        try:
            p = self._run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=kind.timeout)
        except subprocess.TimeoutExpired:
            return {"status": "error", "state": "network",
                    "message": "скрипт не ответил вовремя"}
        except OSError as exc:
            return {"status": "error", "state": "error",
                    "message": f"не удалось запустить скрипт: {exc}"}
        try:
            return tg_code.parse_answer(p.stdout)
        except tg_code.CodeError:
            return {"status": "error", "state": "error",
                    "message": "скрипт ответил не по формату"}


runner = Runner()
