"""Переносит аккаунты в облачную группу Undetectable (чтобы их видела команда).

Запуск (на VPS, где Undetectable):
    python -m profiles.move_to_cloud "Default Group"             # все добавленные через бота
    python -m profiles.move_to_cloud "Default Group" vk-1 vk-2   # конкретные имена

Группа должна СУЩЕСТВОВАТЬ, иначе Undetectable даст 'Unknown group'.
Список групп: python -c "from core import undetectable as u; print(u.list_folders())"
"""

import sys

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

from core import db, undetectable


def main() -> None:
    args = sys.argv[1:]
    if not args:
        sys.exit('Укажи облачную группу. Пример: python -m profiles.move_to_cloud "Default Group"')
    group = args[0]
    names = args[1:]

    folders = undetectable.list_folders()
    if group not in folders:
        print(f"⚠️  Группа {group!r} не найдена. Существующие: {sorted(folders)}")

    with db.connect() as conn:
        if not names:
            names = [a["name"] for a in db.list_accounts(conn)
                     if (a.get("sheet") or "").startswith("bot:")]
        if not names:
            sys.exit("Нет аккаунтов для переноса (укажи имена или заведи через бота).")
        # Перенос с проверкой: облачный профиль — через update {group} (tocloud его в
        # другую группу не переносит), локальный — tocloud. Кто не переехал — в failed.
        failed = set(undetectable.move_to_group(names, group))
        moved = 0
        for name in names:
            if name in failed:
                print(f"  ошибка {name}: профиль не оказался в группе {group!r}")
                continue
            try:
                pid = undetectable.resolve_profile_id(name)
            except undetectable.UndetectableError:
                print(f"  пропуск {name}: профиль не найден в Undetectable")
                continue
            try:
                cid = (undetectable.get_profile(pid) or {}).get("cloud_id")
                if cid:
                    db.set_cloud_id(conn, name, cid)
                conn.commit()
                moved += 1
                print(f"  {name} → облако/{group}" + (f" (cloud_id {cid})" if cid else ""))
            except undetectable.UndetectableError as exc:
                print(f"  ошибка {name}: {exc}")
    print(f"→ Перенесено в облако: {moved}")


if __name__ == "__main__":
    main()
