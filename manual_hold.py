"""«Бронь» профиля за человеком: окно открыто руками — не закрывать.

Зачем: метёлка бота (bot._sweep_started_profiles) раз в SWEEP_INTERVAL гасит любой
профиль из нашей БД, оставшийся Started, — иначе на сервере копятся браузеры и
кладут VPS. Для ручной отладки (дорешать капчу, снять переписку виджета) это
смертельно: окно закрывается прямо под руками, что бы ни делал сам скрипт.

Бронь живёт в отдельном файле, потому что процессы разные: бронирует скрипт из
ops/, а уважает её бот. У брони ЕСТЬ СРОК — забытая бронь вернула бы утечку
браузеров, поэтому по истечении срока имя снова становится обычным.
"""

import json
import os
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tg_lock import ProcessLock

FILE = Path(__file__).parent / "logs" / "manual_hold.json"
DEFAULT_MINUTES = 60
LOCK_WAIT = 5.0          # запись — доли секунды; дольше занято — пишем без замка, как раньше


def _now() -> datetime:
    return datetime.now(timezone.utc)


@contextmanager
def _locked():
    """Прочитать-изменить-записать — по очереди между процессами: два скрипта, бронируя
    разом, стирали бы бронь друг друга, и метёлка закрыла бы профиль посреди правки."""
    lock, until = ProcessLock(FILE.with_suffix(".lock")), time.monotonic() + LOCK_WAIT
    try:
        while not lock.acquire() and time.monotonic() < until:
            time.sleep(0.05)
    except OSError:
        pass
    try:
        yield
    finally:
        lock.release()


def _read() -> dict:
    for _ in range(20):
        try:
            data = json.loads(FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except PermissionError:          # файл как раз подменяют (Windows) — ещё раз
            time.sleep(0.02)
        except (OSError, ValueError):
            return {}
    return {}


def _write(data: dict) -> None:
    """Подменой, а не поверх: читающий рядом не увидит полупустой файл."""
    FILE.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2)
    tmp = FILE.with_name(f"{FILE.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    for _ in range(50):
        try:
            os.replace(tmp, FILE)
            return
        except PermissionError:          # файл сейчас читают
            time.sleep(0.02)
    FILE.write_text(text, encoding="utf-8")
    tmp.unlink(missing_ok=True)


def _alive(data: dict, now: datetime | None = None) -> dict:
    """Только непросроченные записи (битые даты выбрасываем)."""
    now = now or _now()
    out = {}
    for name, until in data.items():
        try:
            t = datetime.fromisoformat(str(until))
        except ValueError:
            continue
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        if t > now:
            out[name] = until
    return out


def hold(names, minutes: int = DEFAULT_MINUTES, now: datetime | None = None) -> str:
    """Бронирует имена на `minutes` минут. Возвращает время окончания (ISO)."""
    now = now or _now()
    until = (now + timedelta(minutes=max(1, minutes))).isoformat(timespec="seconds")
    with _locked():
        data = _alive(_read(), now)
        for n in ([names] if isinstance(names, str) else names):
            if n:
                data[str(n)] = until
        _write(data)
    return until


def held(now: datetime | None = None) -> set:
    """Имена, которые сейчас забронированы человеком (просроченные не в счёт)."""
    return set(_alive(_read(), now))


def release(names=None) -> None:
    """Снимает бронь: с указанных имён либо со всех."""
    with _locked():
        data = {} if names is None else _read()
        for n in ([names] if isinstance(names, str) else names or ()):
            data.pop(str(n), None)
        _write(data)
