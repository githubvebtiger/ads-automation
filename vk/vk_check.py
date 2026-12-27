"""Проверка аккаунтов VK, запущенная с сайта (её просит ИИ-агент, agent_mcp.py).

Саму проверку делает ops/check_vk.py — тот же скрипт, что и из консоли, отдельным
процессом: открывает профиль, смотрит ленту, закрывает. Здесь — запуск, ход и остановка.

* **Одна проверка на сервер**: скрипт держит замок всё время работы, кто бы его ни
  запустил, — вторая рядом перегрузила бы антик.
* **Ход** скрипт пишет в data/vk-check-run.json: виден и у запущенной из консоли.
* **Остановка** — файлом data/vk-check.stop: новых профилей не берёт, открытые закрывает.
* Перезапуск сайта проверку обрывает: просто запустить снова — продолжит с места остановки.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from core import db
from tg.tg_lock import ProcessLock
from core.paths import ROOT

SCRIPT = ROOT / "ops" / "check_vk.py"
LOG = ROOT / "logs" / "vk_check.log"        # вывод последней проверки, запущенной с сайта
START_WAIT = 10.0           # столько ждём, что скрипт правда начал; дольше агент не ждёт ответа

_lock = threading.Lock()
_proc: subprocess.Popen | None = None


def _file(name: str) -> Path:
    return Path(db.DB_PATH).parent / name


def run_lock() -> ProcessLock:
    """Замок идущей проверки — держит ops/check_vk.py."""
    return ProcessLock(_file("vk-check.lock"))


def running() -> bool:
    lock = run_lock()
    if not lock.acquire():
        return True
    lock.release()
    return False


# --- ход проверки: пишет скрипт, читает сайт ---------------------------------------

def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def write_state(data: dict) -> None:
    """Подменой файла: сайт не прочитает половину. Сбой записи проверку не роняет."""
    path = _file("vk-check-run.json")
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        for _ in range(50):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:         # файл сейчас читают (Windows)
                time.sleep(0.02)
        tmp.unlink(missing_ok=True)
    except OSError:
        pass


def read_state() -> dict:
    for _ in range(20):
        try:
            data = json.loads(_file("vk-check-run.json").read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except PermissionError:
            time.sleep(0.02)
        except (OSError, ValueError):
            return {}
    return {}


# --- остановка ---------------------------------------------------------------------

def ask_stop() -> None:
    path = _file("vk-check.stop")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(now(), encoding="utf-8")


def clear_stop() -> None:
    try:
        _file("vk-check.stop").unlink(missing_ok=True)
    except OSError:
        pass


def stop_asked() -> bool:
    return _file("vk-check.stop").exists()


# --- запуск ------------------------------------------------------------------------

def _tail() -> str:
    """Последняя строка вывода скрипта — почему он не начал."""
    try:
        lines = LOG.read_text(encoding="utf-8", errors="replace").strip().splitlines()
    except OSError:
        return ""
    return lines[-1][:200] if lines else ""


def start(ids: list[str], what: str, by: str, parallel: int = 1, hours: float = 0) -> dict:
    """Запустить проверку профилей ids. {} — началась, {"error": …} — нет."""
    global _proc
    with _lock:
        if (_proc and _proc.poll() is None) or running():
            return {"error": "проверка уже идёт"}
        run = uuid.uuid4().hex[:12]
        job = json.dumps({"run": run, "ids": ids, "what": what, "by": by}, ensure_ascii=True)
        clear_stop()                         # здесь, а не в скрипте: остановить могут и до
        first = {"run": run, "what": what, "by": by, "parallel": parallel,   # его начала
                 "total": len(ids), "done": 0, "counts": {}, "started_at": now()}
        write_state(first)

        def fail(why: str) -> dict:
            write_state({**first, "stopped": why, "finished_at": now()})
            return {"error": why}
        try:
            LOG.parent.mkdir(parents=True, exist_ok=True)
            with LOG.open("wb") as out:
                _proc = subprocess.Popen(
                    [sys.executable, str(SCRIPT), "--job", "--hours", str(hours),
                     "--parallel", str(parallel)],
                    stdin=subprocess.PIPE, stdout=out, stderr=subprocess.STDOUT, cwd=str(ROOT),
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            _proc.stdin.write(job.encode("ascii"))
            _proc.stdin.close()
        except OSError as exc:
            return fail(f"скрипт проверки не запустился: {exc.__class__.__name__}")
        until = time.monotonic() + START_WAIT
        while time.monotonic() < until:
            ended = _proc.poll() is not None
            if read_state().get("begun"):    # скрипт взял профили и пошёл
                return {}
            if ended:
                return fail("проверка не началась: " + (_tail() or "скрипт сразу завершился"))
            time.sleep(0.1)
        return {}                            # антик отвечает долго — ход покажет status()


def status() -> dict:
    """Идущая или последняя проверка: {} — ни одной не было."""
    st = read_state()
    live = running() or bool(_proc and _proc.poll() is None)
    if not st:
        return {"running": True} if live else {}
    st["running"] = live and not st.get("finished_at")
    if not live and not st.get("finished_at"):
        st["stopped"] = "оборвалась (перезапуск сайта или сбой) — запустите снова, продолжит " \
                        "с места остановки"
    st["stopping"] = st["running"] and stop_asked()
    return st
