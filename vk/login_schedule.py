"""Темп и расписание входов в VK: когда и как часто бот запускает очередной вход.

Хранится в БД (таблица settings), а не в переменных окружения: бот запускается
планировщиком Windows напрямую, и чтобы поменять env, пришлось бы лезть в задачу
и перезапускать процесс. Отсюда же бот перечитывает настройки на каждом тике,
так что правка из панели действует через секунды.

Два независимых ограничения:

* **Темп** — не чаще одного входа в `interval_sec`. По логам 21 дня лимит VK на
  ПЕРВОЙ попытке аккаунта был 31-37%, когда мы входили реже 40 раз в час, и
  46-56% при 40-79 в час. 90 секунд держат нас под 40 в час.
* **Окно** — входить только с `from` до `to` по Москве (может переходить через
  полночь: 22:00-06:00). Вне окна очередь копится и ждёт. Выключено по умолчанию:
  на тех же данных ожидание само по себе лимит не снижало, так что окно — это
  инструмент, а не лечение.
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

MSK = timezone(timedelta(hours=3))

DEFAULT_INTERVAL = int(os.environ.get("VK_LOGIN_INTERVAL", "90"))
MIN_INTERVAL, MAX_INTERVAL = 10, 3600

KEY_INTERVAL = "login_interval_sec"
KEY_WINDOW = "login_window"
KEY_PARALLEL = "login_parallel"
PARALLEL_MAX = 2

_HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


class ScheduleError(ValueError):
    """Неверная настройка — текст можно показать человеку как есть."""


def parse_hhmm(value: str) -> int:
    """«01:30» → минута суток (90)."""
    m = _HHMM.match((value or "").strip())
    if not m:
        raise ScheduleError(f"время должно быть ЧЧ:ММ, получено {value!r}")
    return int(m.group(1)) * 60 + int(m.group(2))


def fmt_hhmm(minute: int) -> str:
    return "%02d:%02d" % divmod(minute % 1440, 60)


def validate(interval_sec, window_on, window_from, window_to) -> dict:
    """Проверяет и нормализует настройки. Бросает ScheduleError."""
    try:
        interval = int(interval_sec)
    except (TypeError, ValueError):
        raise ScheduleError("интервал должен быть числом секунд")
    if not MIN_INTERVAL <= interval <= MAX_INTERVAL:
        raise ScheduleError(f"интервал от {MIN_INTERVAL} до {MAX_INTERVAL} секунд")
    start, end = parse_hhmm(window_from), parse_hhmm(window_to)
    if start == end:
        # «с 03:00 до 03:00» — непонятно, сутки это или ноль минут. Пусть скажут явно:
        # на сутки окно просто выключают.
        raise ScheduleError("начало и конец окна совпадают — для круглых суток выключите окно")
    return {"interval_sec": interval, "window_on": bool(window_on),
            "window_from": fmt_hhmm(start), "window_to": fmt_hhmm(end)}


DEFAULT = {"interval_sec": DEFAULT_INTERVAL, "window_on": False,
           "window_from": "01:00", "window_to": "07:00"}


def load(conn) -> dict:
    """Текущие настройки. Битое значение в БД не должно останавливать входы —
    тогда берём умолчания для этого поля."""
    from core import db
    out = dict(DEFAULT)
    raw = db.get_setting(conn, KEY_INTERVAL)
    if raw is not None:
        try:
            out["interval_sec"] = max(MIN_INTERVAL, min(MAX_INTERVAL, int(raw)))
        except ValueError:
            pass
    raw = db.get_setting(conn, KEY_WINDOW)
    if raw:
        try:
            w = json.loads(raw)
            parse_hhmm(w["from"]); parse_hhmm(w["to"])
            out.update(window_on=bool(w.get("on")), window_from=w["from"], window_to=w["to"])
        except (ValueError, KeyError, TypeError):
            pass
    return out


def save(conn, cfg: dict, by: str = "") -> dict:
    from core import db
    cfg = validate(cfg.get("interval_sec"), cfg.get("window_on"),
                   cfg.get("window_from"), cfg.get("window_to"))
    db.set_setting(conn, KEY_INTERVAL, str(cfg["interval_sec"]), by)
    db.set_setting(conn, KEY_WINDOW, json.dumps(
        {"on": cfg["window_on"], "from": cfg["window_from"], "to": cfg["window_to"]}), by)
    return cfg


def parallel(conn) -> int:
    """Сколько входов вести сразу (1 или 2). Меняется командой `python -m vk.login_schedule 2`,
    бот перечитывает перед каждой волной."""
    from core import db
    try:
        n = int(db.get_setting(conn, KEY_PARALLEL) or os.environ.get("VK_LOGIN_CONCURRENCY") or 1)
    except ValueError:
        n = 1
    return max(1, min(n, PARALLEL_MAX))


def _minute(now: datetime) -> int:
    t = now.astimezone(MSK)
    return t.hour * 60 + t.minute


def window_open(cfg: dict, now: datetime) -> bool:
    """Открыто ли окно сейчас. Выключенное окно = открыто всегда."""
    if not cfg.get("window_on"):
        return True
    start, end, m = parse_hhmm(cfg["window_from"]), parse_hhmm(cfg["window_to"]), _minute(now)
    if start < end:
        return start <= m < end
    return m >= start or m < end            # через полночь: 22:00-06:00


def next_change(cfg: dict, now: datetime) -> datetime | None:
    """Когда окно в следующий раз откроется/закроется (по МСК). None — окна нет."""
    if not cfg.get("window_on"):
        return None
    target = parse_hhmm(cfg["window_to"] if window_open(cfg, now) else cfg["window_from"])
    t = now.astimezone(MSK).replace(second=0, microsecond=0)
    delta = (target - (t.hour * 60 + t.minute)) % 1440 or 1440
    return t + timedelta(minutes=delta)


def gate(cfg: dict, now: datetime, last_start: float | None, mono_now: float) -> tuple[bool, str]:
    """Можно ли запускать вход прямо сейчас: (да/нет, причина).

    last_start / mono_now — монотонные секунды (time.monotonic): темп не должен
    зависеть от перевода часов. Причины: 'ok' | 'window' | 'pace'."""
    if not window_open(cfg, now):
        return False, "window"
    if last_start is not None and mono_now - last_start < cfg["interval_sec"]:
        return False, "pace"
    return True, "ok"


def describe(cfg: dict, now: datetime) -> dict:
    """Состояние для панели: что включено и что происходит сейчас."""
    is_open = window_open(cfg, now)
    nxt = next_change(cfg, now)
    return {**cfg, "per_hour_max": 3600 // cfg["interval_sec"],
            "open": is_open, "now_msk": now.astimezone(MSK).strftime("%H:%M"),
            "next_change_msk": nxt.strftime("%H:%M") if nxt else None}


def main(argv: list[str]) -> int:
    """python -m vk.login_schedule [1|2] — сколько входов вести сразу; без числа — показать."""
    from core import db
    if len(argv) > 1 or (argv and argv[0] not in [str(n + 1) for n in range(PARALLEL_MAX)]):
        print(f"Укажите число от 1 до {PARALLEL_MAX}: python -m vk.login_schedule 2")
        return 2
    with db.connect() as conn:
        if argv:
            db.set_setting(conn, KEY_PARALLEL, argv[0], by="console")
        n, pace = parallel(conn), load(conn)["interval_sec"]
    print(f"Входы в VK: сразу {n}, в среднем не чаще одного в {pace} с")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
