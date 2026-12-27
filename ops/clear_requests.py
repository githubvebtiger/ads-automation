"""Очистка ЗАЯВОК и ИСТОРИИ ЗАМЕН (доски) — БЕЗ удаления аккаунтов и профилей.

Что делает:
  * бэкапит файл БД рядом (ads.db.bak-YYYYMMDD-HHMMSS) через sqlite backup API;
  * чистит журнал `replacements` (заявки + история замен) и `boards` (доски ТГ);
  * снимает с аккаунтов пометки заявки (request/requested_by/requested_chat),
    сбрасывает transient-статусы (requested/fulfilled/cancelled) и action,
    обнуляет attempts — возвращает аккаунты в нейтральное состояние.

Что СОХРАНЯЕТ: строки аккаунтов, vk_login/vk_password, proxy, cloud_id/profile_id,
а также роли/доступы (roles), контакты, имена и ники. Профили в Undetectable НЕ трогает.

Запуск на VPS (бота лучше остановить, чтобы не писал в БД во время очистки):
    Stop-ScheduledTask AdsBot
    python ops\\clear_requests.py --yes
    Start-ScheduledTask AdsBot
"""

import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core import db  # noqa: E402


def backup_db() -> Path | None:
    src = Path(db.DB_PATH)
    if not src.exists():
        print(f"⚠️ БД не найдена: {src} — нечего чистить.")
        return None
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    dest = src.with_name(src.name + f".bak-{ts}")
    s = sqlite3.connect(str(src))
    d = sqlite3.connect(str(dest))
    try:
        with d:
            s.backup(d)          # согласованный снимок, учитывает WAL
    finally:
        d.close()
        s.close()
    print(f"Бэкап БД: {dest}")
    return dest


def clear() -> None:
    with db.connect() as conn:
        rep = conn.execute("SELECT COUNT(*) c FROM replacements").fetchone()["c"]
        brd = conn.execute("SELECT COUNT(*) c FROM boards").fetchone()["c"]
        req = conn.execute(
            "SELECT COUNT(*) c FROM accounts WHERE request='requested'").fetchone()["c"]

        conn.execute("DELETE FROM replacements")
        conn.execute("DELETE FROM boards")
        conn.execute(
            "UPDATE accounts SET "
            "request=NULL, requested_by=NULL, requested_chat=NULL, "
            "action=NULL, attempts=0, "
            "status=CASE WHEN status IN ('requested','fulfilled','cancelled') "
            "            THEN NULL ELSE status END"
        )
        acc = conn.execute("SELECT COUNT(*) c FROM accounts").fetchone()["c"]

    print(f"Очищено: журнал замен/заявок (replacements) — {rep}, "
          f"доски (boards) — {brd}, снято пометок заявки с аккаунтов — {req}.")
    print(f"Аккаунтов сохранено: {acc} (креды, прокси, cloud_id/profile_id не тронуты).")


def main() -> None:
    if "--yes" not in sys.argv:
        print("Это очистит ВСЕ заявки и историю замен (replacements + boards) и снимет "
              "пометки заявки с аккаунтов.\nАккаунты, креды и профили Undetectable "
              "сохраняются. Бэкап БД делается автоматически.")
        print("Для запуска добавь --yes:  python ops\\clear_requests.py --yes")
        sys.exit(1)
    backup_db()
    clear()
    print("Готово. Если останавливал службы — запусти обратно "
          "(Start-ScheduledTask AdsBot/AdsWebApp) и обнови панель (Ctrl+F5).")


if __name__ == "__main__":
    main()
