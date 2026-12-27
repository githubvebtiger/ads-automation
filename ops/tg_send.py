#!/usr/bin/env python3
"""Рассылка заранее заготовленных текстов ботам через одну сессию Telegram.

Поддерживает рандомный и взвешенный выбор вариантов:
    {привет|здарова|хай}          — равновероятно
    {привет:3|здарова:1|хай:1}    — веса после двоеточия

Запуск сайтом:
    python ops/tg_send.py --session "C:\\...\\1.2.3 Иван.session"
    (список задач приходит в stdin как JSON)

Или вручную:
    python ops/tg_send.py --session ... --tasks tasks.json

tasks.json — список объектов [{"bot": "@SpamBot", "text": "/start"}, ...]
или простой список строк "бот|текст".

Ответ — одна строка JSON.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import re
import sys
from pathlib import Path

import tg_common


_VARIANT_RE = re.compile(r"\{([^{}]+)\}")


def expand_variants(text: str) -> str:
    """Заменяет каждый блок {a|b|c} или {a:3|b:1} на случайный вариант."""
    def repl(match: re.Match[str]) -> str:
        raw = match.group(1)
        parts = [p.strip() for p in raw.split("|") if p.strip()]
        if not parts:
            return match.group(0)

        variants: list[str] = []
        weights: list[float] = []
        for part in parts:
            if ":" in part:
                text_part, _, weight_part = part.rpartition(":")
                text_part = text_part.strip()
                try:
                    weight = float(weight_part.strip())
                    if weight <= 0:
                        weight = 1.0
                except (ValueError, TypeError):
                    text_part = part
                    weight = 1.0
            else:
                text_part = part
                weight = 1.0
            if text_part:
                variants.append(text_part)
                weights.append(weight)

        if not variants:
            return match.group(0)

        total = sum(weights)
        r = random.uniform(0, total)
        cumulative = 0.0
        for variant, weight in zip(variants, weights):
            cumulative += weight
            if r <= cumulative:
                return variant
        return variants[-1]

    prev = None
    result = text
    for _ in range(10):
        if result == prev:
            break
        prev = result
        result = _VARIANT_RE.sub(repl, result)
    return result


def load_tasks_from_payload(payload: dict | list | None) -> list[tuple[str, str]]:
    if not payload:
        return []
    items = payload if isinstance(payload, list) else payload.get("tasks") or []
    tasks = []
    for item in items:
        if isinstance(item, dict):
            bot = str(item.get("bot") or "").strip().lstrip("@")
            text = str(item.get("text") or "").strip()
            if bot and text:
                tasks.append((bot, text))
        elif isinstance(item, str) and "|" in item:
            bot, _, text = item.partition("|")
            bot = bot.strip().lstrip("@")
            text = text.strip()
            if bot and text:
                tasks.append((bot, text))
    return tasks


def load_tasks_file(path: Path) -> list[tuple[str, str]]:
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return load_tasks_from_payload(data)
    except json.JSONDecodeError:
        tasks = []
        for line in raw.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "|" in line:
                bot, _, text = line.partition("|")
                bot = bot.strip().lstrip("@")
                text = text.strip()
                if bot and text:
                    tasks.append((bot, text))
        return tasks


async def send_one(client, bot: str, text: str, timeout: float) -> dict:
    final = expand_variants(text)
    try:
        async with client.conversation(bot, timeout=timeout) as conv:
            await conv.send_message(final)
            try:
                resp = await asyncio.wait_for(conv.get_response(), timeout=min(timeout, 20))
                reply = (getattr(resp, "message", None) or getattr(resp, "text", None) or "")[:200]
            except asyncio.TimeoutError:
                reply = ""
        return {"bot": bot, "sent": final, "reply": reply, "ok": True}
    except Exception as exc:
        return {"bot": bot, "sent": final, "error": str(exc), "ok": False}


async def run(session_path: Path, json_path: Path | None, tasks: list[tuple[str, str]],
              timeout: float) -> dict:
    cfg = tg_common.load_config(session_path, json_path)
    client = tg_common.make_client(session_path, cfg, receive_updates=False)
    try:
        await tg_common.connect(client, timeout)
        me = await tg_common.authorized_me(client, timeout)
        details = []
        sent = 0
        for bot, text in tasks:
            result = await send_one(client, bot, text, timeout)
            details.append(result)
            if result["ok"]:
                sent += 1
            await asyncio.sleep(random.uniform(2, 5))
        return {
            "status": "ok",
            "state": "alive",
            "user_id": getattr(me, "id", None),
            "username": getattr(me, "username", None),
            "sent": sent,
            "failed": len(tasks) - sent,
            "details": details,
        }
    finally:
        await tg_common.disconnect(client)


def main() -> int:
    parser = argparse.ArgumentParser(description="Рассылка текстов ботам через сессию")
    parser.add_argument("--session", required=True, help="путь к файлу .session")
    parser.add_argument("--json", dest="json_path", help="путь к JSON (по умолчанию рядом)")
    parser.add_argument("--tasks", help="JSON или текст с задачами (если нет — читаем stdin)")
    parser.add_argument("--timeout", type=float, default=tg_common.CONNECT_TIMEOUT)
    args = parser.parse_args()

    lock = None
    try:
        session = tg_common.session_arg(args.session)
        lock = tg_common.hold_session(session)

        if args.tasks:
            tasks = load_tasks_file(Path(args.tasks))
        else:
            raw = sys.stdin.read().strip()
            payload = json.loads(raw) if raw else {}
            tasks = load_tasks_from_payload(payload)

        if not tasks:
            raise tg_common.ScriptError("Список задач пуст", state="config")

        info = asyncio.run(run(session,
                               Path(args.json_path) if args.json_path else None,
                               tasks, args.timeout))
    except Exception as exc:
        return tg_common.fail(exc)
    finally:
        if lock:
            lock.release()

    tg_common.emit(info)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
