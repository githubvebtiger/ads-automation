"""Получение кода подтверждения Telegram — запуск ops/get_code.py и разбор ответа.

Скрипт вызывается ОТДЕЛЬНЫМ ПРОЦЕССОМ, а не импортом: у него свой цикл asyncio и
свои сетевые таймауты, и падение внутри него не должно ронять веб-приложение.
Разговариваем одной строкой JSON в stdout — так ответ не зависит от формулировок.

Три вещи, которые здесь важнее самого вызова:

* **Замок на аккаунт.** Файл сессии — это база SQLite. Два одновременных запроса по
  одному аккаунту дадут блокировку, а в худшем случае побьют файл.
* **Пауза между запросами.** Telegram не любит частых обращений; без паузы
  нетерпеливый человек нажмёт кнопку десять раз и получит ограничение на аккаунт.
* **Свои параметры, а не умолчания скрипта.** У него порог флуда 0 (иначе он уснёт
  внутри вызова вместо ошибки) и возраст кода 120 секунд: с умолчанием в 600 он
  вернул бы код от прошлого входа, и человек вводил бы устаревшее число.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from tg import tg_config
from core.paths import ROOT

SCRIPT = Path(os.environ.get(
    "VK_TG_CODE_SCRIPT", ROOT / "ops" / "get_code.py"))

CONNECT_TIMEOUT = float(os.environ.get("VK_TG_CONNECT_TIMEOUT", "45"))
# Сколько ждём НОВЫЙ код. Держим коротким: всё это время человек смотрит в экран,
# а поток веб-приложения занят.
POLLING_TIMEOUT = float(os.environ.get("VK_TG_POLLING_TIMEOUT", "90"))
# Старше этого сообщение с кодом не считается кодом (см. шапку модуля).
MAX_CODE_AGE = float(os.environ.get("VK_TG_MAX_CODE_AGE", "120"))
# Пауза между запросами по ОДНОМУ аккаунту.
COOLDOWN = float(os.environ.get("VK_TG_COOLDOWN", "20"))

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()
_last_run: dict[str, float] = {}


class CodeError(Exception):
    """Ошибка, которую можно показать человеку как есть."""


def _lock_for(key: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def lock_for(session_path) -> threading.Lock:
    """Замок на аккаунт по пути к его сессии — общий для всех, кто трогает файл:
    и для выдачи кода, и для фоновых задач (tg_jobs)."""
    return _lock_for(str(Path(session_path)).lower())


def parse_answer(stdout: str) -> dict:
    """Последняя непустая строка stdout — это JSON-ответ скрипта."""
    for line in reversed((stdout or "").strip().splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    raise CodeError("Скрипт ответил не по формату — в выводе нет JSON")


# Ошибки скрипта, которые оператору ничего не говорят, переводим. Остальные
# он уже пишет по-русски: «сессия отозвана», «номер забанен», «требуется 2FA».
_HUMAN = (
    ("database is locked", "аккаунт занят другим запросом — подождите полминуты и повторите"),
    ("не авторизована",    "сессия не авторизована — файл сессии нерабочий, нужен новый"),
    ("таймаут подключения", "не удалось подключиться к Telegram через прокси — проверьте прокси"),
)


def _humanize(msg: str) -> str:
    low = msg.lower()
    for needle, text in _HUMAN:
        if needle in low:
            return text
    return msg


def request_code(session_path, json_path=None, *, now=time.monotonic,
                 run=subprocess.run, timeout=None, wait=None, max_age=None) -> str:
    """Возвращает пятизначный код или бросает CodeError с понятным текстом.
    timeout, wait, max_age — таймаут подключения, сколько ждать новый код и какой
    давности код ещё годится (секунды); не заданы — значения модуля."""
    timeout = CONNECT_TIMEOUT if timeout is None else float(timeout)
    wait = POLLING_TIMEOUT if wait is None else float(wait)
    max_age = MAX_CODE_AGE if max_age is None else float(max_age)
    session = Path(session_path)
    key = str(session).lower()          # тот же ключ, что в lock_for
    if not SCRIPT.is_file():
        raise CodeError(f"Скрипт получения кода не найден: {SCRIPT}")

    lock = _lock_for(key)
    if not lock.acquire(blocking=False):
        raise CodeError("По этому аккаунту уже идёт запрос — дождитесь ответа")
    try:
        waited = now() - _last_run.get(key, -1e9)
        if waited < COOLDOWN:
            raise CodeError(f"Слишком часто — подождите {int(COOLDOWN - waited) + 1} с")
        _last_run[key] = now()

        # Файл могли положить в папку руками, минуя загрузку: недостающие названия
        # полей дописываем и здесь. Под замком — чтобы не писать JSON, пока его
        # читает скрипт.
        tg_config.fill_file_quiet(json_path or session.with_suffix(".json"))

        cmd = [sys.executable, str(SCRIPT), "--session", str(session),
               "--timeout", str(timeout),
               "--flood-sleep-threshold", "0",
               "--polling-timeout", str(wait),
               "--polling-interval", "2",
               "--max-code-age", str(max_age)]
        if json_path:
            cmd += ["--json", str(json_path)]
        # Запас поверх собственных таймаутов скрипта: если он всё же зависнет,
        # процесс убьёт таймаут, а не человек, глядя в пустой экран.
        limit = timeout + wait + 30
        try:
            p = run(cmd, capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=limit)
        except subprocess.TimeoutExpired:
            raise CodeError("Скрипт не ответил вовремя — попробуйте ещё раз")
        except OSError as exc:
            raise CodeError(f"Не удалось запустить скрипт: {exc}")

        data = parse_answer(p.stdout)
        if data.get("status") == "ok" and str(data.get("code") or "").strip():
            return str(data["code"]).strip()      # строкой: ведущий ноль терять нельзя
        raise CodeError(_humanize(str(data.get("message") or "Код получить не удалось")))
    finally:
        lock.release()
