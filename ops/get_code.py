#!/usr/bin/env python3
"""
Скрипт для получения кода подтверждения из Telegram (от 777000).
Принимает параметры через аргументы командной строки, выводит результат в JSON.
Используется для интеграции с веб-сайтом.

Вход всегда идёт через прокси из поля proxy_attach: обращение к Telegram с адреса
сервера сводит все аккаунты к одному отпечатку и ведёт к блокировкам. Аккаунт без
proxy_attach — это ошибка конфигурации, а не повод пойти напрямую.

Имена файлов обычно совпадают с номером телефона (без расширения) и лежат рядом
в папке проекта. Номер телефона из имени файла нигде не извлекается и не
используется как параметр.

Пример вызова:
    python scriptt.py --session /path/to/79001234567 --json /path/to/79001234567.json
    python scriptt.py --session /path/to/79001234567.session

Вывод (stdout) в формате JSON:
    Успех: {"status":"ok","code":"12345"}
    Ошибка: {"status":"error","message":"текст ошибки"}

Код возврата: 0 при успехе, 1 при ошибке.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Общий разбор JSON и прокси лежит в корне проекта — скрипт запускается из ops/.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tg import tg_config  # noqa: E402
from tg import tg_lock  # noqa: E402
from tg import tg_store  # noqa: E402

try:
    from telethon import TelegramClient
    from telethon.errors import FloodWaitError
except ImportError:
    TelegramClient = None
    FloodWaitError = Exception


# ---------------------------------------------------------------------------
# Вспомогательные утилиты
# ---------------------------------------------------------------------------

class ScriptError(Exception):
    """Базовое исключение для ошибок скрипта."""
    pass


def load_account_config(
    session_path: Path,
    json_path: Path | None = None,
) -> dict[str, Any]:
    """
    Загружает и проверяет JSON-конфиг (правила — в tg_config, общие для всех скриптов).
    Если json_path не задан, ищет файл с тем же именем, что и сессия, но .json.
    """
    if json_path is None:
        json_path = session_path.with_suffix(".json")
    try:
        return tg_config.load(json_path)
    except tg_config.ConfigError as e:
        raise ScriptError(f"{session_path.name}: {e}") from e


def self_request():
    """Запрос «кто я» — самый дешёвый из тех, что требуют авторизации."""
    from telethon import functions, types
    return functions.users.GetUsersRequest([types.InputUserSelf()])


def _unauthorized(exc: BaseException, prefix: str) -> ScriptError | None:
    """Общий «401» от Telegram: сессия не авторизована. По ИМЕНИ класса — так это
    проверяется и без установленной библиотеки."""
    names = {cls.__name__ for cls in type(exc).__mro__}
    if "UnauthorizedError" in names:
        return ScriptError(f"{prefix}сессия не авторизована, требуется вход")
    if "AuthKeyNotFound" in names:
        return ScriptError(f"{prefix}Telegram не узнаёт ключ этой сессии — повторите позже; "
                           "если повторится, сессия удалена и нужен новый файл")
    return None


def map_telethon_error(exc: BaseException, label: str = "") -> ScriptError:
    """Преобразует известные ошибки Telethon в ScriptError."""
    prefix = f"{label}: " if label else ""

    try:
        from telethon.errors import (
            AuthKeyError,
            FloodWaitError,
            PhoneNumberBannedError,
            SessionPasswordNeededError,
            SessionRevokedError,
            UserDeactivatedBanError,
            UserDeactivatedError,
        )
    except ImportError:
        return _unauthorized(exc, prefix) or ScriptError(f"{prefix}{exc}")

    if isinstance(exc, FloodWaitError):
        return ScriptError(f"{prefix}FloodWait {getattr(exc, 'seconds', '?')} сек")
    if isinstance(exc, SessionRevokedError):
        return ScriptError(f"{prefix}сессия отозвана (SessionRevoked)")
    if isinstance(exc, (UserDeactivatedError, UserDeactivatedBanError)):
        return ScriptError(f"{prefix}аккаунт деактивирован/забанен")
    if isinstance(exc, PhoneNumberBannedError):
        return ScriptError(f"{prefix}номер телефона забанен")
    if isinstance(exc, AuthKeyError):
        return ScriptError(f"{prefix}ошибка ключа авторизации (AuthKeyError)")
    if isinstance(exc, SessionPasswordNeededError):
        return ScriptError(f"{prefix}требуется пароль 2FA")

    # после частных случаев выше: бан, отзыв и 2FA — тоже «401»
    return _unauthorized(exc, prefix) or ScriptError(f"{prefix}{exc}")


# ---------------------------------------------------------------------------
# Основная логика
# ---------------------------------------------------------------------------

@dataclass
class RunSettings:
    session_path: Path
    json_path: Path | None
    connect_timeout: float
    flood_sleep_threshold: float
    polling_timeout: float
    polling_interval: float
    max_code_age: float = 120.0  # секунд — максимальный возраст кода


def require_proxy_support() -> None:
    """Без python-socks Telethon прокси не использует: пишет одно предупреждение и
    подключается напрямую, с адреса сервера. Для нас это отказ, а не предупреждение."""
    try:
        import python_socks  # noqa: F401
    except ImportError:
        raise ScriptError("Библиотека python-socks не установлена — без неё подключение "
                          "пошло бы мимо прокси. Установите: pip install -r "
                          "requirements.txt") from None


async def get_code_from_telegram(settings: RunSettings) -> str | None:
    """
    Подключается к Telegram, ищет код в сообщениях от 777000.
    Возвращает код (строка из 5–6 цифр) или None, если не найден за отведённое время.
    """
    if TelegramClient is None:
        raise ScriptError(
            "Библиотека telethon не установлена. Установите: pip install telethon"
        )
    require_proxy_support()

    session_path = settings.session_path
    cfg = load_account_config(session_path, settings.json_path)

    # Прокси обязателен (tg_config.load без него не пропустит): без него все
    # аккаунты выходят с одного адреса.
    try:
        api_id, api_hash = tg_config.credentials(cfg)
        client_kwargs = tg_config.client_kwargs(cfg)
        client_kwargs["proxy"] = tg_config.parse_proxy(cfg["proxy_attach"])
    except tg_config.ConfigError as e:
        raise ScriptError(f"{session_path.name}: {e}") from e

    # Имя сессии = путь без расширения (обычно это номер телефона).
    # Номер из имени нигде не парсится и не используется как параметр.
    session_name = str(session_path.with_suffix(""))
    client = TelegramClient(
        session_name,
        api_id,
        api_hash,
        flood_sleep_threshold=settings.flood_sleep_threshold,
        **client_kwargs,
    )

    try:
        # Подключение
        try:
            await asyncio.wait_for(client.connect(), timeout=settings.connect_timeout)
        except asyncio.TimeoutError:
            raise ScriptError(
                f"{session_path.name}: таймаут подключения ({settings.connect_timeout} сек)"
            )

        # Профиль — одним прямым запросом, а не через is_user_authorized(): тот любую
        # ошибку Telegram (флуд, бан, сбой сервера) превращает в «не авторизована»,
        # и человеку сказали бы, что рабочая сессия мертва.
        try:
            users = await asyncio.wait_for(
                client(self_request()), timeout=settings.connect_timeout
            )
        except asyncio.TimeoutError:
            raise ScriptError(f"{session_path.name}: нет ответа от Telegram (таймаут)")
        if not users:
            raise ScriptError(f"{session_path.name}: Telegram не вернул профиль аккаунта")
        me = users[0]
        label = f"{session_path.name} (@{me.username or me.id})"

        # Получаем сущность 777000
        try:
            entity = await asyncio.wait_for(client.get_entity(777000), timeout=15)
        except Exception as e:
            raise ScriptError(f"{label}: не удалось получить сущность 777000: {e}")

        # Момент старта — принимаем только сообщения новее него
        def extract_code_from_message(msg) -> str | None:
            if not msg or not msg.text:
                return None
        
            if msg.date:
                msg_date = msg.date.astimezone(timezone.utc)
                age = (datetime.now(timezone.utc) - msg_date).total_seconds()
                if age > settings.max_code_age:
                    return None
        
            return tg_config.find_code(msg.text)

        # Запоминаем id последнего сообщения на момент старта
        messages = await asyncio.wait_for(client.get_messages(entity, limit=1), timeout=15)
        last_id = messages[0].id if messages else 0

        # Сразу проверяем последнее сообщение (вдруг код уже пришёл)
        if messages:
            code = extract_code_from_message(messages[0])
            if code:
                return code

        # Пулинг: каждый раз берём самое новое сообщение и сравниваем id
        start_time = asyncio.get_running_loop().time()

        while True:
            elapsed = asyncio.get_running_loop().time() - start_time
            if elapsed >= settings.polling_timeout:
                break

            await asyncio.sleep(settings.polling_interval)

            new_messages = await asyncio.wait_for(
                client.get_messages(entity, limit=1),
                timeout=15,
            )
            if not new_messages:
                continue

            msg = new_messages[0]
            if msg.id <= last_id:
                continue  # ничего нового

            last_id = msg.id
            code = extract_code_from_message(msg)
            if code:
                return code

        return None

    except FloodWaitError as e:
        raise map_telethon_error(e, session_path.name)
    except ScriptError:
        raise
    except Exception as e:
        raise map_telethon_error(e, f"{session_path.name}: критическая ошибка")
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Точка входа с JSON-выводом
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Получение кода из Telegram (777000) с проверкой возраста и пулингом"
    )
    parser.add_argument(
        "--session",
        required=True,
        help="Путь к файлу сессии (.session) или имя без расширения (обычно номер телефона)",
    )
    parser.add_argument(
        "--json",
        dest="json_path",
        help="Путь к JSON-конфигу (если не указан, ищется рядом с сессией с тем же именем)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=45.0,
        help="Таймаут подключения в секундах (по умолчанию 45)",
    )
    parser.add_argument(
        "--flood-sleep-threshold",
        type=float,
        default=0.0,
        help="Порог автозадержки при FloodWait (0 – отключить, рекомендуется для веба)",
    )
    parser.add_argument(
        "--polling-timeout",
        type=float,
        default=300.0,
        help="Максимальное время пулинга в секундах (по умолчанию 60)",
    )
    parser.add_argument(
        "--polling-interval",
        type=float,
        default=2.0,
        help="Интервал между проверками в секундах (по умолчанию 2)",
    )
    parser.add_argument(
        "--max-code-age",
        type=float,
        default=600.0,
        help="Максимальный возраст кода в секундах (по умолчанию 120)",
    )

    args = parser.parse_args()

    # Определяем путь к сессии.
    # Имя файла обычно = номер телефона. Расширение .session добавляем только
    # если его нет. Номер из имени нигде не извлекается.
    session_path = Path(args.session)
    if not session_path.suffix:
        session_path = session_path.with_suffix(".session")
    # Файла может не быть посреди замены сессии на новую (см. tg_store.finish_swap):
    # тогда его поставят на место ниже, под замком.
    if not session_path.exists() and not tg_store.swap_ready(session_path.parent):
        print(
            json.dumps(
                {"status": "error", "message": f"Файл сессии не найден: {session_path}"}
            )
        )
        return 1

    json_path: Path | None = None
    if args.json_path:
        json_path = Path(args.json_path)
        if not json_path.exists():
            print(
                json.dumps(
                    {
                        "status": "error",
                        "message": f"Указанный JSON-файл не найден: {json_path}",
                    }
                )
            )
            return 1

    # С сессией может работать другой процесс: проверка, второй запрос кода или
    # скрипт, переживший перезапуск сайта. Вторым её не открываем (см. tg_lock).
    session_lock = tg_lock.session_lock(session_path)   # держим до выхода из процесса
    if not session_lock.acquire():
        print(json.dumps({"status": "error", "message":
                          "аккаунт занят другим запросом — подождите полминуты и повторите"}))
        return 1
    try:
        tg_store.finish_swap(session_path.parent)
    except tg_store.TgStoreError as e:
        print(json.dumps({"status": "error", "message": str(e)}))
        return 1
    if not session_path.exists():
        print(json.dumps({"status": "error",
                          "message": f"Файл сессии не найден: {session_path}"}))
        return 1

    # Конфиг проверяем до подключения: ошибка в файле не должна стоить сетевой попытки.
    try:
        load_account_config(session_path, json_path)
    except ScriptError as e:
        print(json.dumps({"status": "error", "message": str(e)}))
        return 1

    settings = RunSettings(
        session_path=session_path,
        json_path=json_path,
        connect_timeout=args.timeout,
        flood_sleep_threshold=args.flood_sleep_threshold,
        polling_timeout=args.polling_timeout,
        polling_interval=args.polling_interval,
        max_code_age=args.max_code_age,
    )

    try:
        code = asyncio.run(get_code_from_telegram(settings))
        if code:
            print(json.dumps({"status": "ok", "code": code}))
            return 0
        else:
            print(
                json.dumps(
                    {"status": "error", "message": "Код не найден за отведённое время"}
                )
            )
            return 1
    except ScriptError as e:
        print(json.dumps({"status": "error", "message": str(e)}))
        return 1
    except Exception as e:
        print(json.dumps({"status": "error", "message": f"Неожиданная ошибка: {e}"}))
        return 1


if __name__ == "__main__":
    sys.exit(main())