"""Наполняет БД демонстрационными данными для показа интерфейса.

БЕЗОПАСНО: используются только «инертные» статусы, которые фоновый воркер НЕ
трогает (logged_in / needs_2fa / captcha / no_account / requested / created без
кредов). Аккаунты и роли помечены префиксом, чтобы их можно было удалить одной
командой. НИКОГДА не ставит action=replace и не даёт креды — иначе воркер начнёт
реально пересоздавать профили и логиниться.

Запуск на сервере (из папки проекта):
    python ops\\seed_demo.py            # добавить демо-данные
    python ops\\seed_demo.py --clean    # удалить все демо-данные (test-vk-* и demo_*)
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

import db

PREFIX = "test-vk-"

# Сотрудники-заявители: (username, chat_id). chat_id вымышленные — уведомления
# им не уйдут (их нет в contacts), это ок для демо.
PEOPLE = [("demo_ivan", "900001"), ("demo_petr", "900002"), ("demo_sveta", "900003")]

# (суффикс имени, целевой статус). Все статусы инертны для воркера.
ROWS = [
    ("79990000001", "logged_in"),        # готов
    ("79990000002", "logged_in"),        # готов
    ("79990000003", "already_logged_in"),  # готов
    ("79990000004", "logged_in"),        # готов
    ("79990000010", "needs_2fa"),        # проблема
    ("79990000011", "captcha"),          # проблема
    ("79990000012", "no_account"),       # проблема
    ("79990000020", "created"),          # в работе (без кредов — воркер пропустит)
    ("79990000021", "created"),          # в работе
    ("79990000030", "requested"),        # ждёт выдачи
    ("79990000031", "requested"),        # ждёт выдачи
    ("79990000032", "requested"),        # ждёт выдачи
]

# Демо-роли для вкладки «Доступы».
DEMO_ROLES = [("demo_ivan", "user"), ("demo_petr", "issuer"), ("demo_sveta", "user")]


def seed():
    with db.connect() as conn:
        def apply(name, status):
            # меняем статус; если он уже не «ждёт выдачи» — снимаем флаг заявки,
            # чтобы request и status не расходились (как в реальном потоке).
            db.set_status(conn, name, status)
            if status != "requested":
                conn.execute("UPDATE accounts SET request=NULL WHERE name=?", (name,))

        for i, (suffix, status) in enumerate(ROWS):
            name = PREFIX + suffix
            by, chat = PEOPLE[i % len(PEOPLE)]
            # запрос замены: открывает запись в журнале, ставит status=requested
            db.request_replacement(conn, name, requested_by="@" + by, requested_chat=chat)
            if status != "requested":
                apply(name, status)   # инертный статус (без action/кредов)

        # аккаунт с ДВУМЯ заменами в истории (для дровера)
        multi = PREFIX + "79990000099"
        db.request_replacement(conn, multi, requested_by="@demo_ivan", requested_chat="900001")
        apply(multi, "logged_in")           # замена №1 завершена
        db.request_replacement(conn, multi, requested_by="@demo_ivan", requested_chat="900001")
        apply(multi, "needs_2fa")           # замена №2 в процессе

        for subj, role in DEMO_ROLES:
            db.set_role(conn, subj, role)

    print("Демо-данные добавлены: %d аккаунтов + история + %d ролей."
          % (len(ROWS) + 1, len(DEMO_ROLES)))
    print("Удалить: python ops\\seed_demo.py --clean")


def clean():
    with db.connect() as conn:
        acc = conn.execute("DELETE FROM accounts WHERE name LIKE ?", (PREFIX + "%",)).rowcount
        rep = conn.execute("DELETE FROM replacements WHERE name LIKE ?", (PREFIX + "%",)).rowcount
        rol = conn.execute("DELETE FROM roles WHERE chat_id LIKE 'demo\\_%' ESCAPE '\\'").rowcount
    print("Удалено: %d аккаунтов, %d записей журнала, %d ролей." % (acc, rep, rol))


if __name__ == "__main__":
    if "--clean" in sys.argv:
        clean()
    else:
        seed()
