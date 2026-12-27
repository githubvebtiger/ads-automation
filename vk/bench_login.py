"""Разовый замер логина: войти в N аккаунтов параллельно и показать тайминги.

Это НЕ продакшн-путь (им занимается воркер в боте), а диагностика: понять,
сколько занимает один вход и вся волна, прежде чем крутить расписание.
Профили независимы (свой аккаунт+прокси+отпечаток), поэтому логиним параллельно
без пауз между ними — общего flood-лимита VK между разными аккаунтами нет.

Запуск:
    python -m vk.bench_login                 # все аккаунты из БД, параллельность 3
    python -m vk.bench_login 10              # первые 10 аккаунтов
    python -m vk.bench_login 10 5            # первые 10, по 5 параллельно
    VK_SOURCE=json python -m vk.bench_login  # источник accounts.json вместо БД

Переменные окружения:
    VK_SOURCE            db | json | undetectable (по умолчанию db)
                         undetectable = брать профили прямо из Undetectable
                         (для замера на реальных профилях без кредов)
    VK_BENCH_CONCURRENCY параллельность по умолчанию (если не задана 2-м аргументом)

Замер на реальных профилях (не из БД):
    VK_SOURCE=undetectable python -m vk.bench_login 10 3
"""

import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

# UTF-8 вывод на Windows (cp1251 иначе роняет эмодзи).
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

from vk.main import RESULT_MESSAGES, login_account, resolve_account_profile_id


def _load_accounts() -> list[dict]:
    """Аккаунты для замера. Источник — VK_SOURCE:
      * db   — из локальной БД (только заведённые аккаунты);
      * json — из accounts.json;
      * undetectable — прямо из Undetectable (все 1664 профиля). Кредов нет, поэтому
        замеряем «старт профиля + проверка сессии»: у живых вернётся «уже залогинен».
    """
    source = os.environ.get("VK_SOURCE", "db").lower()
    if source == "json":
        from vk import batch_login
        return batch_login.load_accounts()
    if source in ("undetectable", "und", "u"):
        from core import undetectable
        return [
            {"name": p.get("name"), "cloud_id": p.get("cloud_id"),
             "profile_id": p.get("id"), "vk_login": "", "vk_password": ""}
            for p in undetectable.list_profiles() if isinstance(p, dict)
        ]
    from core import db
    with db.connect() as conn:
        return db.list_accounts(conn)


def _ref(acc: dict) -> str:
    return acc.get("name") or acc.get("cloud_id") or acc.get("profile_id") or "?"


def login_one_timed(account: dict) -> dict:
    """Резолвит профиль, логинит и ЗАКРЫВАЕТ профиль (это замер, не прод).

    Важно: login_account браузер не закрывает. Если этого не делать, при прогоне
    на многих профилях открытые Chrome копятся и кладут VPS (CPU 100%). Поэтому
    после замера всегда останавливаем профиль. VK_BENCH_KEEP_OPEN=1 — не закрывать.
    """
    from core import undetectable
    ref = _ref(account)
    pid = resolve_account_profile_id(account)
    if pid is None:
        return {"ref": ref, "result": "skipped_not_found", "seconds": 0.0}
    keep_open = os.environ.get("VK_BENCH_KEEP_OPEN") == "1"
    t0 = time.perf_counter()
    try:
        result = login_account(account, profile_id=pid)
    except Exception as exc:
        result = f"error: {exc.__class__.__name__}: {exc}"
    finally:
        if not keep_open:
            try:
                undetectable.stop_profile(pid)   # освобождаем браузер профиля
            except Exception:
                pass
    return {"ref": ref, "result": result, "seconds": time.perf_counter() - t0}


def run(accounts: list[dict], concurrency: int) -> list[dict]:
    print(f"→ Логиню {len(accounts)} аккаунтов, по {concurrency} параллельно...")
    wall0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as ex:
        results = list(ex.map(login_one_timed, accounts))
    wall = time.perf_counter() - wall0

    print("\n=== Тайминги ===")
    for r in sorted(results, key=lambda x: x["seconds"], reverse=True):
        msg = RESULT_MESSAGES.get(r["result"], r["result"])
        print(f"  {r['ref']}: {msg} — {r['seconds']:.1f}s")

    logged = [r for r in results if r["seconds"] > 0 and not r["result"].startswith("skip")]
    times = [r["seconds"] for r in logged]
    print(f"\n→ Общее время волны (wall-clock): {wall:.1f}s")
    if times:
        print(f"→ Вход: мин {min(times):.1f}s | сред {sum(times) / len(times):.1f}s | "
              f"макс {max(times):.1f}s (n={len(times)})")
    ok = sum(1 for r in results if r["result"] in ("logged_in", "already_logged_in"))
    print(f"→ Успешно: {ok}/{len(results)}")
    return results


def main() -> None:
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else None
    concurrency = (int(sys.argv[2]) if len(sys.argv) > 2
                   else int(os.environ.get("VK_BENCH_CONCURRENCY", 3)))
    accounts = _load_accounts()
    if limit is not None:
        accounts = accounts[:limit]
    if not accounts:
        sys.exit("Нет аккаунтов для входа.")
    run(accounts, concurrency)


if __name__ == "__main__":
    main()
