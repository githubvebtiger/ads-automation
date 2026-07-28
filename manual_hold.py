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
from datetime import datetime, timedelta, timezone
from pathlib import Path

FILE = Path(__file__).parent / "logs" / "manual_hold.json"
DEFAULT_MINUTES = 60


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _read() -> dict:
    try:
        data = json.loads(FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(data: dict) -> None:
    FILE.parent.mkdir(parents=True, exist_ok=True)
    FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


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
    if names is None:
        _write({})
        return
    data = _read()
    for n in ([names] if isinstance(names, str) else names):
        data.pop(str(n), None)
    _write(data)
