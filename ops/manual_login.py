"""Ручной вход в VK по аккаунту ИЗ БАЗЫ. Окно НЕ закрывается — ни скриптом, ни ботом.

Зачем отдельно от main.py: `python -m vk.main <имя>` читает accounts.json, а рабочие
аккаунты живут в БД. И этого мало: окно, открытое руками, всё равно гасила метёлка
бота (закрывает любой профиль из нашей БД, оставшийся Started). Поэтому здесь:

  * профиль после попытки входа НЕ закрываем (close_after=False);
  * берём БРОНЬ (manual_hold) — метёлка бота такие имена пропускает;
  * ставим аккаунт на паузу, чтобы волна входов не полезла в тот же профиль.

Запуск на сервере:
    python ops\\manual_login.py "5.4.1 Андрей Аркадьевич"
    python ops\\manual_login.py "5.4.1 Андрей Аркадьевич" --minutes 120
    python ops\\manual_login.py --release "5.4.1 Андрей Аркадьевич"   # закончил

Консоль DevTools НЕ нужна: скрипт держит подключение к браузеру и ждёт Enter.
Решаешь капчу руками в окне, жмёшь Enter здесь — переписку виджета скрипт сам
сохранит в logs/<имя>_captcha_messages.json. Перезагрузки страницы не мешают:
сборщик висит init-скриптом и ставится заново на каждый документ.
"""

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from playwright.sync_api import sync_playwright   # noqa: E402

from core import db             # noqa: E402
from vk import main           # noqa: E402
from profiles import manual_hold    # noqa: E402
from core import undetectable   # noqa: E402
from vk.vk_login import ensure_logged_in             # noqa: E402

LOGS = Path(__file__).resolve().parent.parent / "logs"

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


def _login_and_wait(acc: dict, name: str) -> None:
    """Логинится и ДЕРЖИТ подключение к браузеру, пока человек не нажмёт Enter.

    Так переписку виджета забирает сам скрипт: консоль DevTools для этого не нужна
    (VK там ещё и вставку блокирует), а сборщик переживает перезагрузки — он висит
    init-скриптом контекста и ставится заново на каждый документ."""
    profile_id = main.resolve_account_profile_id(acc)
    if profile_id is None:
        sys.exit(f"Профиль для {name!r} не найден в Undetectable.")
    print(f"→ Профиль {profile_id}, поднимаю…")
    start_data = undetectable.start_profile(profile_id)
    endpoint = undetectable.cdp_endpoint(start_data)

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(endpoint, timeout=main.CDP_TIMEOUT_SEC * 1000)
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        page = context.pages[0] if context.pages else context.new_page()
        result = ensure_logged_in(context, page, acc["vk_login"], acc["vk_password"],
                                  tag=name, proxy=acc.get("proxy"),
                                  proxy_type=acc.get("proxy_type") or main.DEFAULT_PROXY_TYPE)
        print("\n" + main.RESULT_MESSAGES.get(result, result))
        print("\n--- ТЕПЕРЬ ТВОЯ ОЧЕРЕДЬ ---------------------------------------")
        print("1. Реши капчу руками в окне профиля (перезагрузки не страшны).")
        print("2. Вернись сюда и нажми Enter — заберу переписку виджета сам.")
        try:
            input("Готово? Enter: ")
        except (EOFError, KeyboardInterrupt):
            print("(без подтверждения — забираю что есть)")
        _dump_messages(page, LOGS / f"{name}_captcha_messages.json")


def _dump_messages(page, out) -> None:
    """Забирает window.__capMsgs со страницы и кладёт в файл (его и присылают)."""
    try:
        raw = page.evaluate("() => JSON.stringify(window.__capMsgs || [])")
    except Exception as exc:
        print(f"Не смог прочитать сообщения со страницы: {exc.__class__.__name__}: {exc}")
        return
    msgs = json.loads(raw or "[]")
    if not msgs:
        print("Сообщений не собрано: виджет ничего не присылал родителю "
              "(или капчи в этот заход не было).")
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(msgs, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nСобрано сообщений: {len(msgs)}  →  {out}")
    print("Пришлите этот файл — по нему видно, как виджет отдаёт решение.")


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
        _login_and_wait(acc, name)
    except Exception as exc:
        print(f"!!! Вход упал: {exc.__class__.__name__}: {exc}")

    print("\n" + "=" * 68)
    print("ОКНО ПРОФИЛЯ ОСТАЁТСЯ ОТКРЫТЫМ — ни скрипт, ни бот его не закроют.")
    print("Когда закончишь:")
    print(f'    python ops\\manual_login.py --release "{name}"')
    print(f"Бронь и так истечёт через {minutes} мин — профиль сам вернётся под метёлку.")
    print("=" * 68)


if __name__ == "__main__":
    main_()
