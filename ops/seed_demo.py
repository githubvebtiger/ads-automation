"""Наполняет БД демонстрационными данными для показа интерфейса.

БЕЗОПАСНО: используются только «инертные» статусы, которые фоновый воркер НЕ
трогает (logged_in / needs_2fa / captcha / no_account / requested / created без
кредов). Аккаунты и роли помечены префиксом, чтобы их можно было удалить одной
командой. НИКОГДА не ставит action=replace и не даёт креды — иначе воркер начнёт
реально пересоздавать профили и логиниться.

Запуск на сервере (из папки проекта):
    python ops\\seed_demo.py            # добавить ~80 демо-аккаунтов
    python ops\\seed_demo.py 150        # добавить указанное число аккаунтов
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

from core import db

PREFIX = "test-vk-"
DEFAULT_COUNT = 80

# Сотрудники-заявители: (username, chat_id). chat_id вымышленные — уведомления
# им не уйдут (их нет в contacts), это ок для демо.
PEOPLE = [
    ("demo_ivan", "900001"), ("demo_petr", "900002"), ("demo_sveta", "900003"),
    ("demo_max", "900004"), ("demo_olya", "900005"), ("demo_kirill", "900006"),
    ("demo_nina", "900007"), ("demo_roma", "900008"),
]

# Шаблон распределения статусов на один «цикл» (все инертны для воркера).
# готов ~47% · в работе ~13% · проблемы ~20% · ждут выдачи ~20%.
STATUS_MIX = (
    ["logged_in"] * 6 + ["already_logged_in"] +
    ["created"] * 2 +
    ["needs_2fa", "captcha", "no_account"] +
    ["requested"] * 3
)

# Демо-роли для вкладки «Доступы».
DEMO_ROLES = [
    ("demo_ivan", "user"), ("demo_petr", "issuer"), ("demo_sveta", "user"),
    ("demo_max", "user"), ("demo_kirill", "issuer"),
]


def seed(count):
    with db.connect() as conn:
        def apply(name, status):
            # меняем статус; если он уже не «ждёт выдачи» — снимаем флаг заявки,
            # чтобы request и status не расходились (как в реальном потоке).
            if status != "requested":
                db.repl_fulfilled(conn, name)   # пометить креды «выданными» (fulfilled_at) — только журнал
            db.set_status(conn, name, status)
            if status != "requested":
                conn.execute("UPDATE accounts SET request=NULL WHERE name=?", (name,))

        for i in range(count):
            name = PREFIX + str(79900000000 + i)
            status = STATUS_MIX[i % len(STATUS_MIX)]
            by, chat = PEOPLE[i % len(PEOPLE)]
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

    print("Демо-данные добавлены: %d аккаунтов, %d сотрудников, %d ролей."
          % (count + 1, len(PEOPLE), len(DEMO_ROLES)))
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
        nums = [int(a) for a in sys.argv[1:] if a.isdigit()]
        seed(nums[0] if nums else DEFAULT_COUNT)
