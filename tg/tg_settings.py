"""Настройки раздела «Телеграм», которые меняются с сайта: паузы между аккаунтами и
шагами, таймаут подключения, сроки для кода входа и свой список устройств.

Числа лежат в таблице settings одной записью JSON; список устройств — файлом рядом с
базой (его читают и скрипты, которым путь передаёт сайт). Значение, которого в записи
нет или которое вышло за границы, заменяется исходным: испорченная запись не должна
остановить работу с аккаунтами и тем более не должна дать паузу в ноль секунд.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from core import db
from tg import tg_config

KEY = "tg_settings"
BASE_TIMEOUT = 45.0           # под этот таймаут подключения рассчитаны запасы задач


def _env(name: str, default: float, low: float, high: float) -> tuple[float, float, float]:
    """Исходное значение из переменной окружения (так его задавали до настроек на
    сайте), зажатое в границы: исходное обязано проходить ту же проверку, что и ввод."""
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        value = float(default)
    if value != value:
        value = float(default)
    return min(max(value, low), high), low, high


# ключ: (исходное значение, наименьшее, наибольшее) — всё в секундах
FIELDS: dict[str, tuple[float, float, float]] = {
    "check_pause_min": (10.0, 1.0, 600.0),
    "check_pause_max": (30.0, 1.0, 600.0),
    "setup_pause_min": (25.0, 5.0, 1800.0),
    "setup_pause_max": (40.0, 5.0, 1800.0),
    "renew_pause_min": (40.0, 10.0, 3600.0),
    "renew_pause_max": (70.0, 10.0, 3600.0),
    "step_pause_min": (8.0, 2.0, 120.0),
    "step_pause_max": (15.0, 2.0, 120.0),
    "connect_timeout": _env("VK_TG_CONNECT_TIMEOUT", 45.0, 10.0, 300.0),
    "code_max_age": _env("VK_TG_MAX_CODE_AGE", 120.0, 30.0, 3600.0),
    "code_wait": _env("VK_TG_POLLING_TIMEOUT", 90.0, 10.0, 300.0),
}
PAIRS = ("check_pause", "setup_pause", "renew_pause", "step_pause")
NAMES = {
    "check_pause": "пауза между аккаунтами при проверке",
    "setup_pause": "пауза между аккаунтами при настройке",
    "renew_pause": "пауза между аккаунтами при пересоздании",
    "step_pause": "пауза между шагами настройки",
    "connect_timeout": "таймаут подключения",
    "code_max_age": "срок годности кода",
    "code_wait": "ожидание нового кода",
}


class SettingsError(Exception):
    """Ошибка, которую можно показать человеку как есть."""


def defaults() -> dict[str, float]:
    return {key: spec[0] for key, spec in FIELDS.items()}


def limits() -> dict[str, list[float]]:
    return {key: [spec[1], spec[2]] for key, spec in FIELDS.items()}


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:                   # целое длиннее, чем вмещает float
        return None
    return value if value == value and value not in (float("inf"), float("-inf")) else None


def load(conn) -> dict[str, float]:
    """Действующие значения. Никогда не бросает: чего нет или что не годится — исходное."""
    out = defaults()
    try:
        stored = json.loads(db.get_setting(conn, KEY) or "{}")
    except ValueError:
        stored = {}
    if not isinstance(stored, dict):
        stored = {}
    for key, (_default, low, high) in FIELDS.items():
        value = _number(stored.get(key))
        if value is not None and low <= value <= high:
            out[key] = value
    for pair in PAIRS:                      # «от» больше «до» — пару целиком не берём
        if out[pair + "_min"] > out[pair + "_max"]:
            out[pair + "_min"], out[pair + "_max"] = FIELDS[pair + "_min"][0], FIELDS[pair + "_max"][0]
    return out


_last: dict[str, float] | None = None       # что прочли в прошлый раз


def current() -> dict[str, float]:
    """То же, своим подключением к базе. Если база не ответила — то, что прочли в
    прошлый раз (исходные, если не читали ни разу): человек мог выставить паузы длиннее
    исходных ради осторожности, и минутный сбой базы не должен их укоротить."""
    global _last
    try:
        with db.connect() as conn:
            _last = load(conn)
    except Exception as exc:
        print(f"tg_settings: настройки не прочитаны ({type(exc).__name__}: {exc}), "
              "действуют прежние", file=sys.stderr)
    return dict(_last) if _last else defaults()


def save(conn, values: dict, by: str = "") -> dict[str, float]:
    """Проверяет и записывает. Ключи, которых в values нет, остаются как были."""
    if not isinstance(values, dict):
        raise SettingsError("настройки должны быть объектом {…}")
    unknown = sorted(set(values) - set(FIELDS))
    if unknown:
        raise SettingsError("неизвестная настройка: " + ", ".join(unknown))
    out = load(conn)
    for key, raw in values.items():
        _default, low, high = FIELDS[key]
        value = _number(raw)
        label = NAMES.get(key) or NAMES[key.rsplit("_", 1)[0]]
        if value is None:
            raise SettingsError(f"{label}: нужно число")
        if not low <= value <= high:
            raise SettingsError(f"{label}: от {low:g} до {high:g} секунд")
        out[key] = value
    for pair in PAIRS:
        if out[pair + "_min"] > out[pair + "_max"]:
            raise SettingsError(f"{NAMES[pair]}: «от» больше, чем «до»")
    db.set_setting(conn, KEY, json.dumps(out), by=str(by or ""))
    return out


def pause(values: dict, kind: str, fallback: tuple[float, float]) -> tuple[float, float]:
    """Пауза между аккаунтами для вида задачи (от, до)."""
    low, high = values.get(kind + "_pause_min"), values.get(kind + "_pause_max")
    return (low, high) if low is not None and high is not None else fallback


def stretch(values: dict) -> float:
    """Во сколько раз растянуть запасы времени, рассчитанные под таймаут 45 с. Меньше
    единицы не бывает: укороченный таймаут — не повод раньше убивать скрипт."""
    return max(1.0, float(values.get("connect_timeout", BASE_TIMEOUT)) / BASE_TIMEOUT)


# --- свой список устройств -----------------------------------------------------------

def pool_file() -> Path:
    return Path(db.DB_PATH).parent / "tg-devices.json"


def pool_path() -> Path | None:
    """Путь к своему списку, если он задан; None — действует встроенный."""
    path = pool_file()
    return path if path.is_file() else None


def read_pool() -> tuple[dict, bool]:
    """(списки, свой ли это список). Свой, но испорченный — ConfigError: молча
    подменять его встроенным значило бы работать не с теми устройствами."""
    path = pool_path()
    return tg_config.load_pool(path), path is not None


def _patiently(action) -> None:
    """Файл списка в этот миг может читать скрипт: на Windows открытый файл нельзя ни
    заменить, ни удалить. Читается он за миллисекунды — пробуем ещё несколько раз."""
    for attempt in range(6):
        try:
            return action()
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.2)


def save_pool(data) -> dict:
    """Проверяет списки и записывает файл. ConfigError — с причиной для человека."""
    pool = tg_config.clean_pool(data, strict=True)
    path = pool_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    _patiently(lambda: tg_config.write(path, pool))
    return pool


def reset_pool() -> None:
    _patiently(lambda: pool_file().unlink(missing_ok=True))
