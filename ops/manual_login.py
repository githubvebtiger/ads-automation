"""Ручной вход в VK по аккаунту ИЗ БАЗЫ, с окном, которое остаётся открытым.

Зачем отдельно от main.py: `python main.py <имя>` читает accounts.json, а рабочие
аккаунты живут в БД — оттуда их и берём. Профиль после попытки НЕ закрываем,
чтобы человек мог дорешать капчу/подтверждение руками в том же окне.

Запуск на сервере:
    python ops\\manual_login.py "5.4.1 Андрей Аркадьевич"

После того как решишь капчу руками — в этом же окне F12 → Console:
    copy(JSON.stringify(window.__capMsgs, null, 2))
Это переписка виджета капчи (её пишет слушатель из vk_login) — по ней видно,
каким сообщением он сообщает «решено».
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db          # noqa: E402
import main        # noqa: E402

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass


def _account(name: str) -> dict:
    with db.connect() as conn:
        acc = db.get_account(conn, name)
    if not acc:
        sys.exit(f"Аккаунт {name!r} не найден в БД.")
    if not (acc.get("vk_login") and acc.get("vk_password")):
        sys.exit(f"У {name!r} не заполнены логин/пароль — сначала выдайте креды.")
    return dict(acc)


def main_() -> None:
    if len(sys.argv) < 2:
        sys.exit('Укажите имя аккаунта: python ops\\manual_login.py "5.4.1 Андрей Аркадьевич"')
    acc = _account(" ".join(sys.argv[1:]).strip())
    print(f"Аккаунт: {acc['name']}  прокси: {acc.get('proxy') or '—'}")
    result = main.login_account(acc, verbose=True, close_after=False)
    print(main.RESULT_MESSAGES.get(result, result))
    print("\n→ Окно профиля ОСТАЁТСЯ ОТКРЫТЫМ.")
    print("→ Если висит капча — реши её руками прямо в нём, затем F12 → Console:")
    print("     copy(JSON.stringify(window.__capMsgs, null, 2))")
    print("→ Страницу не перезагружай (F5 обнулит собранные сообщения).")


if __name__ == "__main__":
    main_()
