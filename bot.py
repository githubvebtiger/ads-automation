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


def parse_accounts(text: str, sheet: str | None = None) -> list[dict]:
    """Разбирает текст в аккаунты для добавления (action=create).

    Формат строки (разделители — пробелы/табы, лишние ':' игнорируются):
        логин:пароль   ip:порт:proxy_user:proxy_pass
    Логин — телефон; имя профиля = vk-<логин без +>. Нераспознанные строки пропускаются.
    """
    accounts = []
    for line in text.splitlines():
        parts = [p for p in line.replace("\t", " ").split() if p and p != ":"]
        if not parts or ":" not in parts[0]:
            continue
        login, password = parts[0].split(":", 1)
        login, password = login.strip(), password.strip()
        if not login or not password:
            continue
        proxy = parts[-1] if len(parts) >= 2 and ":" in parts[-1] else ""
        vk_login = login if login.startswith("+") else "+" + login
        acc = {"name": "vk-" + login.lstrip("+"), "vk_login": vk_login,
               "vk_password": password, "proxy": proxy, "action": "create"}
        if sheet:
            acc["sheet"] = sheet
        accounts.append(acc)
    return accounts


def save_accounts(conn, accounts: list[dict], now=None) -> int:
    """Сохраняет аккаунты в БД (upsert, у каждого action=create). Возвращает число."""
    for a in accounts:
        db.upsert_account(conn, a, now=now)
    return len(accounts)


# --- кнопки меню --------------------------------------------------------------

BTN_STATUS = "📊 Статус"
BTN_ADD = "➕ Добавить аккаунты"
BTN_APPLY = "🔄 Применить замены"

ADD_HINT = ("Пришлите аккаунты, по одному в строке:\n"
            "`логин:пароль  ip:порт:proxy_user:proxy_pass`\n"
            "Например:\n`79990000000:passWord  1.2.3.4:11223:puser:ppass`")


def _menu_markup():
    from telegram import ReplyKeyboardMarkup
    return ReplyKeyboardMarkup(
        [[BTN_STATUS], [BTN_ADD], [BTN_APPLY]], resize_keyboard=True)


# --- Telegram-хендлеры (тонкая обёртка над чистой логикой) ---------------------

async def cmd_start(update, context):
    await update.message.reply_text(
        f"Меню. Ваш chat_id: {update.effective_chat.id}", reply_markup=_menu_markup())


async def cmd_whoami(update, context):
    await update.message.reply_text(f"Ваш chat_id: {update.effective_chat.id}")


async def cmd_status(update, context):
    if not is_admin(update.effective_chat.id, admin_ids()):
        await update.message.reply_text("Команда доступна только админу.")
        return
    with db.connect() as conn:
        accounts = db.list_accounts(conn)
    await update.message.reply_text(summarize(accounts))


async def cmd_apply(update, context):
    import asyncio
    import sync_profiles
    if not is_admin(update.effective_chat.id, admin_ids()):
        await update.message.reply_text("Команда доступна только админу.")
        return
    await update.message.reply_text("Применяю замены (создание/удаление профилей)…")

    def run():
        with db.connect() as conn:
            return sync_profiles.process_actions(conn, apply=True)

    results = await asyncio.to_thread(run)
    done = Counter(r["result"] for r in results)
    summary = ", ".join(f"{k}={v}" for k, v in done.items()) or "нет действий в очереди"
    await update.message.reply_text("Готово: " + summary)


async def on_text(update, context):
    text = (update.message.text or "").strip()
    chat_id = update.effective_chat.id

    if text == BTN_STATUS:
        return await cmd_status(update, context)
    if text == BTN_APPLY:
        return await cmd_apply(update, context)
    if text == BTN_ADD:
        if not is_admin(chat_id, admin_ids()):
            await update.message.reply_text("Добавление пока доступно только админу.")
            return
        context.user_data["awaiting"] = "accounts"
        await update.message.reply_text(ADD_HINT, parse_mode="Markdown")
        return

    if context.user_data.get("awaiting") == "accounts":
        context.user_data["awaiting"] = None
        if not is_admin(chat_id, admin_ids()):
            await update.message.reply_text("Добавление пока доступно только админу.")
            return
        who = update.effective_user.username or str(chat_id)
        accounts = parse_accounts(text, sheet=f"bot:{who}")
        if not accounts:
            await update.message.reply_text("Не разобрал ни одной строки.\n" + ADD_HINT,
                                            parse_mode="Markdown")
            return
        with db.connect() as conn:
            save_accounts(conn, accounts)
        names = "\n".join("• " + a["name"] for a in accounts[:15])
        more = "" if len(accounts) <= 15 else f"\n… и ещё {len(accounts) - 15}"
        await update.message.reply_text(
            f"В очередь на создание добавлено: {len(accounts)}\n{names}{more}\n\n"
            f"Нажми «{BTN_APPLY}», чтобы создать профили.", reply_markup=_menu_markup())
        return

    await cmd_start(update, context)


def main() -> None:
    from telegram.ext import Application, CommandHandler, MessageHandler, filters

    app = Application.builder().token(load_token()).build()
    app.add_handler(CommandHandler(["start", "whoami"], cmd_start))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("apply", cmd_apply))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    print("Бот запущен (polling). Ctrl+C для остановки.")
    app.run_polling()


if __name__ == "__main__":
    main()
