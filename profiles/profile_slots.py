"""Общий потолок: сколько профилей антика система держит открытыми одновременно.

Профили открывают разные процессы: бот (входы), сайт (правки VK, вход в Telegram),
проверка аккаунтов. У каждого свой предел «по два», но друг о друге они не знали — вместе
выходило три и больше. Поэтому мест на сервере общее число: перед запуском профиля
занимаем место, после закрытия отдаём. Место — файл, занятый процессом (tg_lock):
процесс умер — ОС его освободила, забытых мест не бывает.

Очередь по важности: вход — правки и Telegram — проверка. Кому места не досталось, тот
занимает «заявку» своего ранга: освободившееся место менее важные не берут, пока он ждёт.
Иначе долгая проверка перехватывала бы его каждый раз.

Окна, открытые человеком (руками, ops/manual_login.py, vk.main), в счёт не идут.

    python -m profiles.profile_slots      # сколько можно сразу
    python -m profiles.profile_slots 3    # поменять, действует сразу
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

from core import db
from tg.tg_lock import ProcessLock

SETTING = "profiles_max"
DEFAULT, TOP = 2, 4
LOGIN, WORK, CHECK = 0, 1, 2            # ранги: меньше — важнее


def _dir() -> Path:
    return Path(os.environ.get("VK_SLOTS_DIR") or Path(db.DB_PATH).parent / "antik-slots")


def limit() -> int:
    """Сколько профилей можно открыть сразу. Спрашивают раз в секунду-другую, поэтому
    читаем настройку напрямую, без сверки схемы; не прочиталась — умолчание."""
    try:
        if not Path(db.DB_PATH).exists():
            return DEFAULT
        with closing(sqlite3.connect(str(db.DB_PATH), timeout=5)) as conn:
            row = conn.execute("SELECT value FROM settings WHERE key=?", (SETTING,)).fetchone()
        return max(1, min(int(row[0]), TOP)) if row and row[0] else DEFAULT
    except (sqlite3.Error, ValueError):
        return DEFAULT


def _claim_lock(rank: int) -> ProcessLock:
    return ProcessLock(_dir() / f"want-{rank}.lock")


class Slots:
    """Один ждущий. take() не ждёт: место (отдать — .release()) или None."""

    def __init__(self, rank: int):
        self.rank = rank
        self._claim: ProcessLock | None = None

    def take(self, claim: bool = True) -> ProcessLock | None:
        """claim=False — не досталось и не надо: в очередь не встаём."""
        if not self._yield_to_others():
            for i in range(limit()):
                lock = ProcessLock(_dir() / f"slot-{i}.lock")
                if lock.acquire():
                    self.drop()
                    return lock
        if claim:
            self._stand()
        return None

    @property
    def waiting(self) -> bool:
        return self._claim is not None

    def drop(self) -> None:
        """Места больше не ждём."""
        claim, self._claim = self._claim, None
        if claim:
            claim.release()

    def _yield_to_others(self) -> bool:
        """Ждёт ли места кто-то важнее."""
        for rank in range(self.rank):
            lock = _claim_lock(rank)
            if not lock.acquire():
                return True
            lock.release()
        return False

    def _stand(self) -> None:
        if self._claim:
            return
        claim = _claim_lock(self.rank)
        for _ in range(5):                  # на миг файл занимает и тот, кто проверяет очередь
            if claim.acquire():
                self._claim = claim
                return
            time.sleep(0.01)


def main(argv: list[str]) -> int:
    if len(argv) > 1 or (argv and argv[0] not in [str(n + 1) for n in range(TOP)]):
        print(f"Укажите число от 1 до {TOP}: python -m profiles.profile_slots 2")
        return 2
    if argv:
        with db.connect() as conn:
            db.set_setting(conn, SETTING, argv[0], by="console")
    print(f"Профилей одновременно на весь сервер: не больше {limit()}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
