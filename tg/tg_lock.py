"""Замки между ПРОЦЕССАМИ для работы с Telegram-аккаунтами.

Файл сессии — это база SQLite, а ключ авторизации в нём один: два процесса на одном
файле дают «database is locked», а два одновременных подключения с одним ключом
Telegram может счесть угоном и сбросить сессию. Замок в памяти (tg_code.lock_for)
от этого не спасает там, где процессов больше одного:

* у сайта бывает вторая копия на той же базе (тестовая);
* при перезапуске сайта дочерний скрипт может ещё минуту-другую работать с сессией,
  а новый процесс о нём уже ничего не знает.

Поэтому замок — файл, занятый на всё время работы. Снимает его сама ОС, когда
процесс умирает: «забытых» замков не бывает, чистить нечего.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from core.paths import ROOT


class ProcessLock:
    """Файл, занятый процессом. acquire() не ждёт: либо взяли, либо занято."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._fh = None

    def acquire(self) -> bool:
        if self._fh:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        return True

    def release(self) -> None:
        fh, self._fh = self._fh, None
        if not fh:
            return
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        fh.close()                       # на POSIX замок уходит вместе с дескриптором


def lock_dir() -> Path:
    """Где лежат замки аккаунтов. НЕ рядом с сессией: занятый файл в папке аккаунта
    не дал бы Windows ни перенести эту папку, ни убрать её в корзину.

    И не во временной папке: она у каждого пользователя Windows своя. Сайт работает
    от SYSTEM, а скрипт, запущенный человеком из RDP, искал бы замок в другом месте,
    не находил его и открывал занятую сессию. Поэтому — рядом с базой (тот же
    расчёт пути, что в db.DB_PATH): эта папка у всех процессов одна.
    """
    explicit = os.environ.get("VK_TG_LOCK_DIR")
    if explicit:
        return Path(explicit)
    base = Path(os.environ.get("VK_DB_PATH") or ROOT / "data" / "ads.db")
    return base.parent / "tg-locks"


def session_lock(session_path) -> ProcessLock:
    """Замок на один аккаунт — по пути к его файлу сессии.

    Его берёт каждый, кто открывает сессию или двигает её файлы: скрипты ops/tg_*.py
    и get_code.py — на всё время своей работы, сайт — на время загрузки, переноса и
    удаления файлов.
    """
    path = Path(session_path)
    if path.suffix.lower() != ".session":
        path = path.with_name(path.name + ".session")
    key = os.path.normcase(os.path.abspath(str(path)))
    return ProcessLock(lock_dir() / (hashlib.sha1(key.encode("utf-8")).hexdigest() + ".lock"))
