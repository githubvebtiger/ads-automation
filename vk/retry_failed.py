"""Сбрасывает статус аккаунтов в 'created', чтобы воркер залогинил их заново.

Воркер логинит только профили в статусах created/replaced. После failed/flood/captcha
аккаунт «застывает» — этим скриптом возвращаем его в очередь на вход.

БЭК-ОФФ: аккаунт в flood_control НЕ ретраится раньше кулдауна (по умолчанию 50 мин),
иначе VK снова даст флуд. Перебить кулдаун — флаг --force.

Запуск (на VPS):
    python -m vk.retry_failed vk-16023844688          # конкретные имена (без кулдауна)
    python -m vk.retry_failed --failed                # все failed
    python -m vk.retry_failed --flood                 # все flood (с учётом кулдауна)
    python -m vk.retry_failed --exhausted             # те, у кого кончились попытки
    python -m vk.retry_failed --all                   # failed + flood + captcha + bad_proxy + error* + exhausted
    python -m vk.retry_failed --all --force           # и не ждать кулдаун флуда
"""

import os
import sys
from datetime import datetime, timezone

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

from core import db
from service import worker

# Сколько минут после flood не трогать аккаунт (VK снимает ограничение по времени).
# Значение берём у воркера, чтобы ручной и авто-ретрай не разъезжались.
FLOOD_COOLDOWN_MIN = int(os.environ.get(
    "VK_FLOOD_COOLDOWN_MIN", worker.RETRY_COOLDOWN_MIN["flood_control"]))


def _minutes_since(iso: str | None) -> float:
    """Минут прошло с updated_at. Нечитаемое/пустое — считаем «давно»."""
    if not iso:
        return 1e9
    try:
        t = datetime.fromisoformat(iso)
    except ValueError:
        return 1e9
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - t).total_seconds() / 60


def _match(flag: str, status: str) -> bool:
    if flag == "--failed":
        return status == "failed"
    if flag == "--flood":
        return status == "flood_control"
    if flag == "--exhausted":
        return status == worker.EXHAUSTED_STATUS
    if flag == "--all":
        return (status in ("failed", "flood_control", "captcha", "bad_proxy",
                           worker.EXHAUSTED_STATUS)
                or status.startswith("error"))
    return False


def select(flag: str, accounts: list[dict], force: bool = False):
    """Возвращает (chosen, cooling) — кого ретраить и кто ещё на кулдауне после флуда."""
    chosen, cooling = [], []
    for a in accounts:
        status = a.get("status") or ""
        if not _match(flag, status):
            continue
        if status == "flood_control" and not force:
            mins = _minutes_since(a.get("updated_at"))
            if mins < FLOOD_COOLDOWN_MIN:
                cooling.append((a["name"], FLOOD_COOLDOWN_MIN - mins))
                continue
        chosen.append(a["name"])
    return chosen, cooling


def reset(names: list[str]) -> int:
    with db.connect() as conn:
        for n in names:
            if db.resume_action(conn, n):     # замена не закончена — повторяем её, а не вход
                continue
            db.set_status(conn, n, "created")
            db.reset_attempts(conn, n)        # ручной ретрай — даём попытки заново
    return len(names)


def main() -> None:
    args = sys.argv[1:]
    if not args:
        sys.exit("Укажи имена или --failed / --flood / --exhausted / --all [--force]")
    force = "--force" in args
    flag = args[0]

    if flag.startswith("--"):
        with db.connect() as conn:
            accounts = db.list_accounts(conn)
        names, cooling = select(flag, accounts, force=force)
        for nm, left in cooling:
            print(f"  ⏳ {nm}: ещё ~{left:.0f} мин кулдауна после флуда (пропущен; --force чтобы всё равно)")
        if not names:
            sys.exit("Нет подходящих аккаунтов для ретрая.")
    else:
        names = [a for a in args if not a.startswith("--")]   # явные имена — без кулдауна

    n = reset(names)
    print(f"→ Сброшено в 'created' (воркер перелогинит на следующей волне): {n}")
    for nm in names:
        print("  " + nm)


if __name__ == "__main__":
    main()
