"""Почему аккаунт «не найден в Undetectable» — быстрый разбор по имени.

Печатает, что о нём знает БД (cloud_id/profile_id/статус) и какие профили с похожим
именем реально есть в Undetectable. Обычная причина расхождения — опечатка в имени
(лишняя точка/пробел, «3.1.2.» вместо «3.1.2») или профиль удалили вручную.

Запуск на сервере:
    python ops\\find_profile.py "3.1.2. Максим Иванович"
    python ops\\find_profile.py 3.1.2          # можно фрагмент
"""

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db            # noqa: E402
from core import undetectable  # noqa: E402

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass


def main() -> None:
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    q = " ".join(sys.argv[1:]).strip()
    qn = undetectable.norm_name(q)

    print(f"Ищу: {q!r}\n")

    # --- что знает БД -------------------------------------------------------
    with db.connect() as conn:
        exact = db.get_account(conn, q)
        rows = [a for a in db.list_accounts(conn) if qn in undetectable.norm_name(a["name"])]

    if exact:
        print("В БД (точное совпадение):")
        for k in ("name", "status", "action", "cloud_id", "profile_id", "folder",
                  "proxy", "requested_by", "attempts"):
            print(f"  {k:13} = {exact.get(k)!r}")
    else:
        print("В БД точного совпадения НЕТ.")
    others = [a for a in rows if a["name"] != q]
    if others:
        print("\nПохожие строки в БД:")
        for a in others[:10]:
            print(f"  {a['name']!r} — {a.get('status')}")

    # --- история аккаунта ---------------------------------------------------
    if exact:
        with db.connect() as conn:
            log = db.account_log(conn, q, limit=25)
        print("\nИстория (новые сверху) — что и когда происходило:")
        for e in log:
            print(f"  {e['ts'][:16].replace('T',' ')}  {e['kind']:9} {e['detail']}")
        if not log:
            print("  (пусто)")

    # --- что есть в Undetectable -------------------------------------------
    print("\nПрофили в Undetectable с похожим именем:")
    try:
        profiles = undetectable.list_profiles()
    except Exception as exc:
        print(f"  ! Undetectable недоступен: {exc.__class__.__name__}: {exc}")
        return
    hits = [p for p in profiles if isinstance(p, dict)
            and qn in undetectable.norm_name(p.get("name"))]
    if not hits:
        # покажем ближайшие по базовому имени — часто отличается одним символом
        base = undetectable.base_name(q)
        hits = [p for p in profiles if isinstance(p, dict)
                and undetectable.base_name(p.get("name")) == base]
    if hits:
        for p in hits[:10]:
            print(f"  {p.get('name')!r}  id={p.get('id')}  cloud_id={p.get('cloud_id')}")
        names = {undetectable.norm_name(p.get("name")) for p in hits}
        if exact and qn not in names:
            print("\n→ Имя в БД НЕ совпадает ни с одним профилем (лишний символ/пробел?).")
            print("  Почини имя заявки или переименуй профиль — они должны совпадать.")
    else:
        print("  ничего похожего не найдено — профиля с таким именем в антике нет")
        print("\n→ Либо опечатка в имени, либо профиль удалили вручную.")


if __name__ == "__main__":
    main()
