"""Telegram-бот системы (v1: мониторинг).

Команды:
  /start, /whoami — показать свой chat_id (чтобы добавить в админы/сотрудники)
  /status         — (только админ) сводка по аккаунтам из БД

Конфигурация (секреты — вне репозитория):
  TELEGRAM_BOT_TOKEN  — токен бота (или файл telegram-token.txt в папке проекта)
  TELEGRAM_ADMINS     — chat_id админов через запятую

Зависимость python-telegram-bot импортируется ЛЕНИВО внутри main(), чтобы чистую
логику (роли, сводка) можно было тестировать без установленного пакета.
"""

import os
from collections import Counter
from pathlib import Path

import db

TOKEN_FILE = Path(__file__).parent / "telegram-token.txt"
ADMINS_FILE = Path(__file__).parent / "telegram-admins.txt"


def load_token(explicit: str | None = None) -> str:
    """Токен: явный аргумент → TELEGRAM_BOT_TOKEN → telegram-token.txt."""
    if explicit:
        return explicit.strip()
    env = os.environ.get("TELEGRAM_BOT_TOKEN")
    if env:
        return env.strip()
    if TOKEN_FILE.exists():
        return TOKEN_FILE.read_text(encoding="utf-8").strip()
    raise RuntimeError(
        "Нет токена бота: задай TELEGRAM_BOT_TOKEN или положи telegram-token.txt в папку проекта."
    )


def admin_ids(env_value: str | None = None) -> set[int]:
    """Множество chat_id админов: явный аргумент → TELEGRAM_ADMINS → telegram-admins.txt.
    Источник — строка с id через запятую/точку с запятой/перенос строки."""
    if env_value is None:
        env_value = os.environ.get("TELEGRAM_ADMINS")
        if not env_value and ADMINS_FILE.exists():
            env_value = ADMINS_FILE.read_text(encoding="utf-8")
    raw = env_value or ""
    ids = set()
    for part in raw.replace(";", ",").replace("\n", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            ids.add(int(part))
    return ids


def is_admin(chat_id, admins: set[int]) -> bool:
    return int(chat_id) in admins


def summarize(accounts: list[dict]) -> str:
    """Текстовая сводка по аккаунтам из БД (для /status)."""
    total = len(accounts)
    by_status = Counter((a.get("status") or "—") for a in accounts)
    pending = sum(1 for a in accounts if (a.get("action") or "").strip())
    lines = [f"📊 Всего аккаунтов: {total}", f"⏳ В очереди замен: {pending}", "", "По статусу:"]
    for st, n in by_status.most_common():
        lines.append(f"  {st}: {n}")
    return "\n".join(lines)


# --- Telegram-хендлеры (тонкая обёртка над чистой логикой) ---------------------

async def cmd_whoami(update, context):
    await update.message.reply_text(f"Ваш chat_id: {update.effective_chat.id}")


async def cmd_status(update, context):
    if not is_admin(update.effective_chat.id, admin_ids()):
        await update.message.reply_text("Команда доступна только админу.")
        return
    with db.connect() as conn:
        accounts = db.list_accounts(conn)
    await update.message.reply_text(summarize(accounts))


def main() -> None:
    from telegram.ext import Application, CommandHandler

    app = Application.builder().token(load_token()).build()
    app.add_handler(CommandHandler(["start", "whoami"], cmd_whoami))
    app.add_handler(CommandHandler("status", cmd_status))
    print("Бот запущен (polling). Ctrl+C для остановки.")
    app.run_polling()


if __name__ == "__main__":
    main()
