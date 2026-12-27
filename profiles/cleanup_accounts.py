"""Очистка аккаунтов.

По умолчанию (полная очистка) удаляет профили в Undetectable (по имени, включая
дубли) И строки в БД — для удаления тестовых профилей начисто.

Флаг --queue: убрать аккаунты ТОЛЬКО из БД/очереди, НЕ трогая профили в Undetectable
(когда нужно снять с учёта реальный аккаунт, а его рабочий профиль сохранить).

Запуск (на VPS, бот лучше остановить для полной очистки):
    python -m profiles.cleanup_accounts vk-1 vk-2 ...        # полное удаление (профиль + БД)
    python -m profiles.cleanup_accounts --bot --yes          # полное, все добавленные через бота (--yes обязателен)
    python -m profiles.cleanup_accounts --bot --queue        # убрать из очереди, профили оставить
    python -m profiles.cleanup_accounts vk-1 --queue         # из очереди один, профиль оставить
"""

import sys

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

from core import db, undetectable


def _delete_profiles(name: str) -> tuple[int, int]:
    """Удаляет ВСЕ профили Undetectable с этим именем (на случай дублей).
    Возвращает (удалено, всего_найдено) — если удалено < всего, часть не удалилась."""
    matches = undetectable.find_profiles_by_name(name)
    removed = 0
    for p in matches:
        pid = str(p.get("id"))
        try:
            if str(p.get("status")).lower() == "started":
                undetectable.stop_profile(pid)
            undetectable.delete_profile(pid)
            removed += 1
        except undetectable.UndetectableError as exc:
            print(f"  ⚠️ {name} ({pid}): {exc}")
    return removed, len(matches)


def delete_accounts(names: list[str], force: bool = False) -> dict[str, int]:
    """Удаляет профили (вкл. дубли) и строки БД. Возвращает {имя: число удалённых профилей}.

    Если профиль удалить НЕ удалось (Undetectable недоступен и т.п.), строку БД
    НЕ трогаем — иначе профиль осиротеет (его нечем будет найти). force=True снимает
    эту защиту (удалить строку в любом случае)."""
    result: dict[str, int] = {}
    with db.connect() as conn:
        for name in names:
            removed, total = _delete_profiles(name)
            if removed >= total or force:
                conn.execute("DELETE FROM accounts WHERE name=?", (name,))
                conn.commit()
            else:
                print(f"  ⚠️ {name}: профиль удалён не полностью ({removed}/{total}) — "
                      f"строку БД оставил, чтобы не осиротить профиль (--force чтобы всё равно).")
            result[name] = removed
    return result


def remove_from_queue(names: list[str]) -> int:
    """Убирает аккаунты ТОЛЬКО из БД (очередь/учёт). Профили в Undetectable не трогает.
    Возвращает число удалённых строк."""
    removed = 0
    with db.connect() as conn:
        for name in names:
            removed += db.delete_account(conn, name)
            conn.commit()
    return removed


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
    queue_only = "--queue" in args
    yes = "--yes" in args
    args = [a for a in args if a not in ("--queue", "--yes")]
    if not args:
        sys.exit("Укажи имена или --bot (опц. --queue). "
                 "Пример: python -m profiles.cleanup_accounts --bot --queue")
    if args[0] == "--bot":
        names = bot_added_names()
        if not names:
            sys.exit("Нет аккаунтов, добавленных через бота (sheet LIKE 'bot:%').")
        # Массовое БЕЗВОЗВРАТНОЕ удаление профилей — требуем явного --yes.
        if not queue_only and not yes:
            print(f"⛔ Это БЕЗВОЗВРАТНО удалит {len(names)} профилей в Undetectable "
                  f"и их строки в БД:")
            for nm in names[:20]:
                print("   " + nm)
            if len(names) > 20:
                print(f"   …и ещё {len(names) - 20}")
            sys.exit("Для подтверждения добавь --yes. "
                     "Чтобы только снять с очереди (профили сохранить) — добавь --queue.")
    else:
        names = args
    if queue_only:
        removed = remove_from_queue(names)
        print(f"→ Убрано из очереди (БД): {removed}. Профили в Undetectable не тронуты.")
    else:
        print(f"→ Полное удаление (профиль + БД): {len(names)}…")
        cleanup(names)


if __name__ == "__main__":
    main()
