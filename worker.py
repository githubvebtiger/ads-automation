"""Фоновый воркер конвейера замен.

Две операции (вызываются планировщиком с разной частотой):
  * recreate_pending — выполнить очередь action (create/delete/replace): часто,
    ограничений по частоте нет (это не вход в VK).
  * login_next — залогинить ОДИН профиль, ожидающий входа: редко, с интервалом
    планировщика (rate-limit VK). На успехе формирует уведомление заявителю.

Ядро не зависит от Telegram/Playwright: `login_fn` инъектируется, уведомление
возвращается как данные (caller отправляет его сам). sync_profiles импортируется
лениво (тянет Playwright) — чтобы login_next тестировался без тяжёлых зависимостей.
"""

import time
from concurrent.futures import ThreadPoolExecutor

import db

LOGIN_SUCCESS = ("logged_in", "already_logged_in")

# Сообщения заявителю по итогу входа. flood намеренно НЕ уведомляем — это не финал
# (аккаунт ждёт повторной попытки), чтобы не слать лишний шум.
NOTIFY_MESSAGES = {
    "logged_in": "✅ Замена готова: профиль {name} залогинен.",
    "already_logged_in": "✅ Замена готова: профиль {name} залогинен.",
    "captcha": "🧩 Профиль {name}: VK просит капчу — нужна ручная проверка.",
    "needs_2fa": "📲 Профиль {name}: VK просит код из SMS — нужна ручная проверка.",
    "failed": "❌ Профиль {name}: войти не удалось.",
}


def recreate_pending(conn, **kw):
    """Выполнить очередь действий (create/delete/replace). Возвращает список результатов."""
    import sync_profiles
    return sync_profiles.process_actions(conn, apply=True, **kw)


def _notify_for(acc: dict, result: str):
    """Уведомление заявителю по итогу входа (или None). Шлём только если заявку
    делал человек (есть requested_chat) и итог финальный (есть в NOTIFY_MESSAGES)."""
    chat = acc.get("requested_chat")
    if chat and result in NOTIFY_MESSAGES:
        return (chat, NOTIFY_MESSAGES[result].format(name=acc["name"]))
    return None


def login_batch(conn, login_fn, concurrency: int = 1, now=None,
                clock=time.perf_counter) -> list[dict]:
    """Логинит до `concurrency` профилей из очереди ОДНОЙ волной (параллельно).

    Профили независимы (свой аккаунт + прокси + отпечаток), поэтому общего лимита
    VK между ними нет — ограничивает только время одного входа и ресурсы машины.
    login_fn(account) -> строка результата (VkLoginResult.*). Статусы пишет в БД
    (в этом потоке; сами входы — в пуле потоков). Каждый элемент результата —
    {name, result, notify, seconds} (seconds — время входа этого аккаунта).
    """
    n = max(1, concurrency)
    candidates = db.accounts_needing_login(conn)[:n]
    if not candidates:
        return []

    def _one(acc):
        t0 = clock()
        try:
            return acc, login_fn(acc), clock() - t0
        except Exception as exc:  # сбой одного входа не роняет волну
            return acc, f"error: {exc.__class__.__name__}: {exc}", clock() - t0

    with ThreadPoolExecutor(max_workers=n) as ex:
        pairs = list(ex.map(_one, candidates))

    results = []
    for acc, result, seconds in pairs:
        db.set_status(conn, acc["name"], result, now)
        results.append({"name": acc["name"], "result": result,
                        "notify": _notify_for(acc, result),
                        "seconds": round(seconds, 1)})
    return results
