"""Ручной вход в VK по аккаунту ИЗ БАЗЫ. Окно НЕ закрывается — ни скриптом, ни ботом.

Зачем отдельно от main.py: `python main.py <имя>` читает accounts.json, а рабочие
аккаунты живут в БД. И этого мало: окно, открытое руками, всё равно гасила метёлка
бота (закрывает любой профиль из нашей БД, оставшийся Started). Поэтому здесь:

  * профиль после попытки входа НЕ закрываем (close_after=False);
  * берём БРОНЬ (manual_hold) — метёлка бота такие имена пропускает;
  * ставим аккаунт на паузу, чтобы волна входов не полезла в тот же профиль.

Запуск на сервере:
    python ops\\manual_login.py "5.4.1 Андрей Аркадьевич"
    python ops\\manual_login.py "5.4.1 Андрей Аркадьевич" --minutes 120
    python ops\\manual_login.py --release "5.4.1 Андрей Аркадьевич"   # закончил

Когда решишь капчу руками — в ЭТОМ ЖЕ окне F12 → Console:
    copy(JSON.stringify(window.__capMsgs, null, 2))
Это переписка виджета капчи: по ней видно, каким сообщением он отдаёт решение.
Страницу не перезагружать — F5 обнулит собранное.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db             # noqa: E402
import main           # noqa: E402
import manual_hold    # noqa: E402

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass


def _arg(flag: str, default: str = "") -> str:
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else default


def _name_from_args() -> str:
    """Имя = все аргументы, кроме флагов и их значений (в имени бывают пробелы)."""
    skip = set()
    for flag in ("--minutes", "--release"):
        if flag in sys.argv:
            i = sys.argv.index(flag)
            skip.update({i, i + 1} if flag == "--minutes" else {i})
    parts = [a for i, a in enumerate(sys.argv[1:], start=1)
             if i not in skip and not a.startswith("--")]
    return " ".join(parts).strip()


def _account(name: str) -> dict:
    with db.connect() as conn:
        acc = db.get_account(conn, name)
    if not acc:
        sys.exit(f"Аккаунт {name!r} не найден в БД.")
    if not (acc.get("vk_login") and acc.get("vk_password")):
        sys.exit(f"У {name!r} не заполнены логин/пароль — сначала выдайте креды.")
    return dict(acc)


def main_() -> None:
    name = _name_from_args()
    if not name:
        sys.exit('Укажите имя аккаунта: python ops\\manual_login.py "5.4.1 Андрей Аркадьевич"')

    if "--release" in sys.argv:
        manual_hold.release(name)
        print(f"Бронь снята с {name!r}. Профиль снова под управлением бота.")
        print("Вернуть аккаунт в очередь на вход — кнопка «Продолжить» в панели.")
        return

    minutes = int(_arg("--minutes", str(manual_hold.DEFAULT_MINUTES)) or manual_hold.DEFAULT_MINUTES)
    acc = _account(name)

    until = manual_hold.hold(name, minutes)     # метёлка бота теперь его не тронет
    with db.connect() as conn:                  # и волна входов тоже не полезет
        db.pause_account(conn, name)
    print(f"Аккаунт: {acc['name']}   прокси: {acc.get('proxy') or '—'}")
    print(f"Бронь до {until} (метёлка бота этот профиль не закроет), аккаунт на паузе.\n")

    try:
        result = main.login_account(acc, verbose=True, close_after=False)
        print(main.RESULT_MESSAGES.get(result, result))
    except Exception as exc:
        print(f"!!! Вход упал: {exc.__class__.__name__}: {exc}")

    print("\n" + "=" * 68)
    print("ОКНО ПРОФИЛЯ ОСТАЁТСЯ ОТКРЫТЫМ — ни скрипт, ни бот его не закроют.")
    print("Если висит капча: реши её руками в этом окне, затем F12 → Console:")
    print("    copy(JSON.stringify(window.__capMsgs, null, 2))")
    print("Страницу не перезагружай (F5 обнулит собранные сообщения).")
    print("")
    print("Когда закончишь:")
    print(f'    python ops\\manual_login.py --release "{name}"')
    print(f"Бронь и так истечёт через {minutes} мин — профиль сам вернётся под метёлку.")
    print("=" * 68)


if __name__ == "__main__":
    main_()
