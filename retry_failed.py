"""Сбрасывает статус аккаунтов в 'created', чтобы воркер залогинил их заново.

Воркер логинит только профили в статусах created/replaced. После failed/flood
аккаунт «застывает» — этим скриптом возвращаем его в очередь на вход.

Запуск (на VPS):
    python retry_failed.py vk-16023844688          # конкретные имена
    python retry_failed.py --failed                # все со статусом failed
    python retry_failed.py --flood                 # все со статусом flood_control
    python retry_failed.py --all                   # failed + flood + error*
"""

import sys

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

import db


def _names_by_status(match) -> list[str]:
    with db.connect() as conn:
        return [a["name"] for a in db.list_accounts(conn) if match(a.get("status") or "")]


def reset(names: list[str]) -> int:
    with db.connect() as conn:
        for n in names:
            db.set_status(conn, n, "created")
    return len(names)


def main() -> None:
    args = sys.argv[1:]
    if not args:
        sys.exit("Укажи имена или --failed / --flood / --all")
    if args[0] == "--failed":
        names = _names_by_status(lambda s: s == "failed")
    elif args[0] == "--flood":
        names = _names_by_status(lambda s: s == "flood_control")
    elif args[0] == "--all":
        names = _names_by_status(
            lambda s: s in ("failed", "flood_control") or s.startswith("error"))
    else:
        names = args
    if not names:
        sys.exit("Нет подходящих аккаунтов.")
    n = reset(names)
    print(f"→ Сброшено в 'created' (воркер перелогинит на следующей волне): {n}")
    for nm in names:
        print("  " + nm)


if __name__ == "__main__":
    main()
