"""Выгрузка сводки из БД в Google-таблицу (статус + cloud_id).

Запускать изредка/по расписанию — чтобы люди видели актуальные статусы в таблице.
Пишет батчем (без задержек), только изменившиеся ячейки.

    python -m core.export_status
"""

import sys

from core import db, sheets

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass


def main() -> None:
    sh = sheets.open_spreadsheet()
    with db.connect() as conn:
        accounts = db.list_accounts(conn)
    n = sheets.export_statuses(spreadsheet=sh, db_accounts=accounts)
    print(f"→ Обновлено ячеек в таблице: {n} (из {len(accounts)} аккаунтов БД)")


if __name__ == "__main__":
    main()
