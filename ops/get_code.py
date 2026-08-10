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
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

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
    *,
    required: bool = True,
) -> dict[str, Any]:
    """
    Загружает JSON-конфиг.
    Если json_path задан — берёт его.
    Иначе ищет файл с тем же именем, что и сессия, но с суффиксом .json.
    """
    if json_path is None:
        json_path = session_path.with_suffix(".json")

    if not json_path.exists():
        if required:
            raise ScriptError(
                f"{session_path.name}: JSON-конфиг не найден ({json_path}), файл обязателен."
            )
        return {}

    try:
        with json_path.open("r", encoding="utf-8") as f:
            cfg = json.load(f)
    except json.JSONDecodeError as e:
        raise ScriptError(f"{session_path.name}: ошибка чтения JSON – {e}") from e

    if not isinstance(cfg, dict):
        raise ScriptError(f"{session_path.name}: JSON должен содержать объект")

    # Нормализация алиасов
    field_aliases = {
        "device": ("device", "device_model"),
        "lang_pack": ("lang_pack", "lang_code"),
        "system_lang_pack": ("system_lang_pack", "system_lang_code"),
    }
    for canonical, aliases in field_aliases.items():
        if canonical not in cfg or not cfg[canonical]:
            for alias in aliases:
                if alias != canonical and cfg.get(alias):
                    cfg[canonical] = cfg[alias]
                    break
    return cfg


def build_client_kwargs(cfg: dict[str, Any]) -> dict[str, Any]:
    """Строит kwargs для TelegramClient из конфига."""
    required = ["device", "app_version", "sdk", "lang_pack", "system_lang_pack"]
    missing = [k for k in required if not cfg.get(k)]
    if missing:
        raise ScriptError(f"В JSON отсутствуют или пустые параметры: {', '.join(missing)}")

    return {
        "device_model": cfg["device"],
        "app_version": cfg["app_version"],
        "system_version": cfg["sdk"],
        "lang_code": cfg["lang_pack"],
        "system_lang_code": cfg["system_lang_pack"],
    }


def parse_proxy(proxy_str: str) -> tuple:
    """Парсит строку прокси вида host:port или host:port:user:pass."""
    if not proxy_str or not str(proxy_str).strip():
        raise ScriptError("Строка прокси пуста")

    parts = str(proxy_str).strip().split(":")
    if len(parts) == 2:
        host, port_s = parts
        try:
            port = int(port_s)
        except ValueError:
            raise ScriptError(f"Неверный порт в прокси: {proxy_str}")
        return ("socks5", host, port, True)
    if len(parts) == 4:
        host, port_s, user, passw = parts
        try:
            port = int(port_s)
        except ValueError:
            raise ScriptError(f"Неверный порт в прокси: {proxy_str}")
        return ("socks5", host, port, True, user, passw)

    raise ScriptError(
        f"Неверный формат прокси: {proxy_str}. "
        "Ожидается host:port или host:port:user:pass"
    )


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
        return ScriptError(f"{prefix}{exc}")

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

    return ScriptError(f"{prefix}{exc}")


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


async def get_code_from_telegram(settings: RunSettings) -> str | None:
    """
    Подключается к Telegram, ищет код в сообщениях от 777000.
    Возвращает код (строка из 5 цифр) или None, если не найден за отведённое время.
    """
    if TelegramClient is None:
        raise ScriptError(
            "Библиотека telethon не установлена. Установите: pip install telethon"
        )

    session_path = settings.session_path
    cfg = load_account_config(session_path, settings.json_path, required=True)

    api_id = cfg.get("app_id")
    api_hash = cfg.get("app_hash")
    if not api_id or not api_hash:
        raise ScriptError(f"{session_path.name}: отсутствуют api_id или api_hash в JSON")
    try:
        api_id = int(api_id)
    except (ValueError, TypeError):
        raise ScriptError(
            f"{session_path.name}: api_id должен быть числом, получено '{api_id}'"
        )

    # Прокси обязателен: без него все аккаунты выходят с одного адреса.
    proxy_str = cfg.get("proxy_attach")
    if not proxy_str:
        raise ScriptError(f"{session_path.name}: не указан proxy_attach")

    client_kwargs = build_client_kwargs(cfg)
    client_kwargs["proxy"] = parse_proxy(str(proxy_str))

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

        if not await asyncio.wait_for(
            client.is_user_authorized(), timeout=settings.connect_timeout
        ):
            await client.disconnect()
            raise ScriptError(
                f"{session_path.name}: сессия не авторизована, требуется вход"
            )

        me = await asyncio.wait_for(client.get_me(), timeout=settings.connect_timeout)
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
        
            match = re.search(r"\b\d{5}\b", msg.text)
            return match.group(0) if match else None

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
    if not session_path.exists():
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

    # Загрузка и валидация конфига (один раз)
    try:
        cfg = load_account_config(session_path, json_path, required=True)
    except ScriptError as e:
        print(json.dumps({"status": "error", "message": str(e)}))
        return 1

    required_cfg_fields = [
        "app_id",
        "app_hash",
        "device",
        "app_version",
        "sdk",
        "lang_pack",
        "system_lang_pack",
        "proxy_attach",
    ]
    missing = [f for f in required_cfg_fields if not cfg.get(f)]
    if missing:
        print(
            json.dumps(
                {
                    "status": "error",
                    "message": f"В JSON отсутствуют поля: {', '.join(missing)}",
                }
            )
        )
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