"""Резервная копия SQLite-БД — единственного источника правды (аккаунты,
креды, роли, заявки). Диск/повреждение БД иначе теряет всё состояние.

    python backup_db.py             # копия в data/backups/ads-YYYYmmdd-HHMMSS.db
    python backup_db.py --keep 30   # хранить последние 30 копий (старые удалить)

VACUUM INTO делает консистентную копию даже при работающем боте (WAL). Планируй
ежедневно через Планировщик задач Windows (см. ops/install-autostart.ps1).
"""

import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from core import db

KEEP_DEFAULT = int(os.environ.get("VK_BACKUP_KEEP", "14"))


def prune(backup_dir: Path, keep: int) -> list[str]:
    """Оставляет последние `keep` копий (по имени = по времени), остальные удаляет.
    keep<=0 — ничего не удаляем. Возвращает имена удалённых."""
    files = sorted(Path(backup_dir).glob("ads-*.db"))
    old = files[:-keep] if keep > 0 and len(files) > keep else []
    removed = []
    for f in old:
        try:
            f.unlink()
            removed.append(f.name)
        except OSError:
            pass
    return removed


def backup(db_path, backup_dir, stamp: str, keep: int = KEEP_DEFAULT):
    """Создаёт копию БД (VACUUM INTO) с меткой времени stamp, затем прунит старые.
    Возвращает (путь_копии, [удалённые])."""
    db_path = Path(db_path)
    backup_dir = Path(backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)
    dest = backup_dir / f"ads-{stamp}.db"
    con = sqlite3.connect(str(db_path))
    try:
        con.execute("VACUUM INTO ?", (str(dest),))
    finally:
        con.close()
    return dest, prune(backup_dir, keep)


def main() -> None:
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    args = sys.argv[1:]
    keep = KEEP_DEFAULT
    if "--keep" in args:
        try:
            keep = int(args[args.index("--keep") + 1])
        except (IndexError, ValueError):
            sys.exit("Использование: python backup_db.py [--keep N]")

    db_path = Path(db.DB_PATH)
    if not db_path.exists():
        sys.exit(f"БД не найдена: {db_path}")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    dest, removed = backup(db_path, db_path.parent / "backups", stamp, keep)
    size_kb = dest.stat().st_size / 1024
    print(f"✅ Копия: {dest} ({size_kb:.0f} КБ)")
    if removed:
        print(f"🧹 Удалено старых копий: {len(removed)}")


if __name__ == "__main__":
    main()
