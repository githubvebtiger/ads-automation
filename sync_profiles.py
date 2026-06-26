"""Синхронизация профилей по командам из таблицы (через БД).

Поток:
  1. ingest: читаем все вкладки таблицы → upsert в БД (новые аккаунты + команды action).
  2. process_actions: берём из БД очередь action (create/delete/replace), выполняем
     через Undetectable, пишем cloud_id/status обратно в БД, чистим action.

По умолчанию DRY-RUN — печатает, что будет сделано, но НЕ выполняет (удаление
необратимо). Реальное выполнение — с флагом --apply.

Запуск на сервере:
    python sync_profiles.py            # сухой прогон (показать намеченное)
    python sync_profiles.py --apply    # выполнить
"""

import os
import sys

import db
import sheets
import undetectable

PROXY_TYPE = os.environ.get("VK_PROXY_TYPE", "http")

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass


def ingest(conn, accounts, now=None) -> int:
    """Таблица → БД: upsert всех аккаунтов с именем. Возвращает число записанных."""
    n = 0
    for a in accounts:
        if a.get("name"):
            db.upsert_account(conn, a, now=now)
            n += 1
    return n


def _do_create(acc, create_profile, to_cloud, get_profile, proxy_type,
               proxy_override: str | None = None) -> str | None:
    """Создаёт профиль с прокси, отправляет в облако, возвращает cloud_id.

    proxy_override (готовая строка type://host:port:login:pass) важнее поля БД —
    используется при replace, чтобы сохранить прокси старого профиля.
    """
    config = {"name": acc["name"], "os": "Windows", "browser": "Chrome"}
    if proxy_override:
        config["proxy"] = proxy_override
    elif acc.get("proxy"):
        config["proxy"] = f"{proxy_type}://{acc['proxy']}"
    pid = create_profile(config)
    to_cloud([pid])
    return (get_profile(pid) or {}).get("cloud_id")


def _do_delete(acc, find_by_name, stop_profile, delete_by_name, ignore_missing=False) -> bool:
    """Удаляет профиль по имени; если запущен — сначала останавливает.
    ignore_missing=True (для replace): нет профиля — не ошибка, просто пропускаем."""
    matches = find_by_name(acc["name"])
    if not matches and ignore_missing:
        return False
    if matches and str(matches[0].get("status")).lower() == "started":
        stop_profile(str(matches[0].get("id")))
    delete_by_name(acc["name"], confirm=True)
    return True


def process_actions(conn, *, apply: bool = False, now=None,
                    create_profile=undetectable.create_profile,
                    delete_by_name=undetectable.delete_profile_by_name,
                    to_cloud=undetectable.to_cloud,
                    get_profile=undetectable.get_profile,
                    find_by_name=undetectable.find_profiles_by_name,
                    stop_profile=undetectable.stop_profile,
                    get_proxy=undetectable.get_profile_proxy,
                    proxy_type=PROXY_TYPE) -> list[dict]:
    """Обрабатывает очередь action из БД. apply=False — только показать (dry-run).

    Ошибка по одному аккаунту не роняет остальные (пишется в status).
    """
    results = []
    for acc in db.pending_actions(conn):
        name = acc["name"]
        action = (acc["action"] or "").strip().lower()

        if not apply:
            results.append({"name": name, "action": action, "result": "dry_run"})
            continue

        try:
            if action == "delete":
                _do_delete(acc, find_by_name, stop_profile, delete_by_name)
                db.set_status(conn, name, "deleted", now)
                db.clear_action(conn, name, now)
                res = "deleted"
            elif action in ("create", "replace"):
                # replace: сначала вытянуть прокси со старого профиля (getinfo),
                # затем удалить его. Если create упадёт — action НЕ очистится
                # (следующий прогон до-создаст; само-восстановление).
                proxy_override = None
                if action == "replace":
                    matches = find_by_name(name)
                    if matches:
                        proxy_override = get_proxy(str(matches[0].get("id")))
                    _do_delete(acc, find_by_name, stop_profile, delete_by_name,
                               ignore_missing=True)
                cid = _do_create(acc, create_profile, to_cloud, get_profile, proxy_type,
                                 proxy_override=proxy_override)
                if cid:
                    db.set_cloud_id(conn, name, cid, now)
                res = "created" if action == "create" else "replaced"
                if not cid:
                    res += "_no_cloud_id"      # видимый сигнал: облачный id не получен
                db.set_status(conn, name, res, now)
                db.clear_action(conn, name, now)
            else:
                db.set_status(conn, name, f"unknown_action:{action}", now)
                db.clear_action(conn, name, now)   # снять с очереди, чтобы не крутилось
                res = "unknown_action"
        except Exception as exc:  # один аккаунт не роняет весь прогон
            res = f"error: {exc.__class__.__name__}: {exc}"
            db.set_status(conn, name, res, now)

        results.append({"name": name, "action": action, "result": res})
        conn.commit()   # фиксируем каждый аккаунт: при сбое позже не теряем сделанное

    return results


def main() -> None:
    apply = "--apply" in sys.argv[1:]
    with db.connect() as conn:
        accounts = sheets.read_all_accounts()
        n = ingest(conn, accounts)
        print(f"→ Ингест: {n} аккаунтов из таблицы в БД")

        results = process_actions(conn, apply=apply)
        mode = "ВЫПОЛНЕНО" if apply else "DRY-RUN (изменений нет; добавь --apply для выполнения)"
        print(f"→ Обработка действий [{mode}]: {len(results)}")
        for r in results:
            print(f"   {r['name']}: {r['action']} -> {r['result']}")


if __name__ == "__main__":
    main()
