#!/usr/bin/env python3
"""Проверка одной сессии Telegram: подключиться и спросить, чей это аккаунт, и
есть ли на нём спамблок.

Ничего в аккаунте не меняет. Пишет только @SpamBot (/start) — так Telegram сам
говорит, ограничен ли аккаунт. Вход — только через прокси из JSON аккаунта.

    python ops\\tg_check.py --session "C:\\...\\1.2.3 Иван.session"

Ответ — одна строка JSON в stdout:

    {"status":"ok","state":"alive","user_id":1,"username":"ivan","first_name":"Иван",...,
     "spam":"free|limited|unknown","spam_until":"…","spam_text":"…"}
    {"status":"error","state":"dead","message":"сессия отозвана — ..."}

Коды причин (`state`) описаны в tg_common. Код выхода: 0 — сессия жива, 1 — нет
или проверить не удалось.
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

import tg_common


async def check(session_path: Path, json_path: Path | None, timeout: float) -> dict:
    cfg = tg_common.load_config(session_path, json_path)
    # receive_updates=False: нам нужен один ответ, поток обновлений аккаунта не нужен.
    client = tg_common.make_client(session_path, cfg, receive_updates=False)
    try:
        await tg_common.connect(client, timeout)
        me = await tg_common.authorized_me(client, timeout)
        return {**tg_common.profile(me), **await tg_common.spam_status(client, timeout)}
    finally:
        await tg_common.disconnect(client)


def main() -> int:
    parser = argparse.ArgumentParser(description="Проверка сессии Telegram")
    parser.add_argument("--session", required=True, help="путь к файлу .session")
    parser.add_argument("--json", dest="json_path", help="путь к JSON (по умолчанию рядом)")
    parser.add_argument("--timeout", type=float, default=tg_common.CONNECT_TIMEOUT,
                        help="таймаут подключения, секунд")
    args = parser.parse_args()
    lock = None
    try:
        session = tg_common.session_arg(args.session)
        lock = tg_common.hold_session(session)
        info = asyncio.run(check(session, Path(args.json_path) if args.json_path else None,
                                 args.timeout))
    except Exception as exc:        # любой исход обязан стать строкой JSON
        return tg_common.fail(exc)
    finally:
        if lock:
            lock.release()
    tg_common.emit({"status": "ok", "state": "alive", **info})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
