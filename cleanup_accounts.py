"""Очистка аккаунтов: удаляет профили в Undetectable (по имени, включая дубли)
и строки в БД. Нужна, когда партию завели с ошибкой и надо переделать начисто.

Запуск (на VPS, бот должен быть остановлен):
    python cleanup_accounts.py vk-1 vk-2 ...   # конкретные имена
    python cleanup_accounts.py --bot           # все, добавленные через бота (sheet LIKE 'bot:%')
"""

import sys

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

import db
import undetectable


def _delete_profiles(name: str) -> int:
    """Удаляет ВСЕ профили Undetectable с этим именем (на случай дублей). Возвращает число."""
    n = 0
    for p in undetectable.find_profiles_by_name(name):
        pid = str(p.get("id"))
        try:
            if str(p.get("status")).lower() == "started":
                undetectable.stop_profile(pid)
            undetectable.delete_profile(pid)
            n += 1
        except undetectable.UndetectableError as exc:
            print(f"  ⚠️ {name} ({pid}): {exc}")
    return n


def delete_accounts(names: list[str]) -> dict[str, int]:
    """Удаляет профили (вкл. дубли) и строки БД. Возвращает {имя: число удалённых профилей}.
    Переиспользуется ботом (кнопка «Удалить аккаунты») и CLI ниже."""
    result: dict[str, int] = {}
    with db.connect() as conn:
        for name in names:
            removed = _delete_profiles(name)
            conn.execute("DELETE FROM accounts WHERE name=?", (name,))
            conn.commit()
            result[name] = removed
    return result


def bot_added_names() -> list[str]:
    """Имена аккаунтов, заведённых через бота (sheet LIKE 'bot:%')."""
    with db.connect() as conn:
        rows = conn.execute("SELECT name FROM accounts WHERE sheet LIKE 'bot:%'").fetchall()
    return [r["name"] for r in rows]


def cleanup(names: list[str]) -> None:
    result = delete_accounts(names)
    for name, removed in result.items():
        print(f"  {name}: профилей удалено {removed}, строка БД очищена")
    print(f"→ Готово: обработано имён {len(result)}.")


def main() -> None:
    args = sys.argv[1:]
    if not args:
        sys.exit("Укажи имена профилей или --bot. Пример: python cleanup_accounts.py vk-1 vk-2")
    if args[0] == "--bot":
        names = bot_added_names()
        if not names:
            sys.exit("Нет аккаунтов, добавленных через бота (sheet LIKE 'bot:%').")
        print(f"→ Удаляю {len(names)} аккаунтов, добавленных через бота...")
    else:
        names = args
    cleanup(names)


if __name__ == "__main__":
    main()
