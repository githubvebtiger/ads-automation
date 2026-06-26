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

import db

LOGIN_SUCCESS = ("logged_in", "already_logged_in")


def recreate_pending(conn, **kw):
    """Выполнить очередь действий (create/delete/replace). Возвращает список результатов."""
    import sync_profiles
    return sync_profiles.process_actions(conn, apply=True, **kw)


def login_next(conn, login_fn, now=None) -> dict | None:
    """Логинит ОДИН профиль из очереди ожидающих входа.

    login_fn(account) -> строка результата (VkLoginResult.*). Пишет статус в БД.
    Возвращает {name, result, notify} или None, если логинить некого.
    notify = (chat_id, text) для финального уведомления заявителю, либо None.
    """
    candidates = db.accounts_needing_login(conn)
    if not candidates:
        return None
    acc = candidates[0]
    result = login_fn(acc)
    db.set_status(conn, acc["name"], result, now)

    notify = None
    if result in LOGIN_SUCCESS and acc.get("requested_chat"):
        notify = (acc["requested_chat"], f"✅ Замена готова: профиль {acc['name']} залогинен.")
    return {"name": acc["name"], "result": result, "notify": notify}
