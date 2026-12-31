"""Общий потолок: сколько профилей антика система держит открытыми одновременно.

Профили открывают разные процессы: бот (входы), сайт (правки VK, вход в Telegram),
проверка аккаунтов. У каждого свой предел «по два», но друг о друге они не знали — вместе
выходило три и больше. Поэтому мест на сервере общее число: перед запуском профиля
занимаем место, после закрытия отдаём. Место — файл, занятый процессом (tg_lock):
процесс умер — ОС его освободила, забытых мест не бывает.

Очередь по важности: вход — правки и Telegram — проверка. Кому места не досталось, тот
занимает «заявку» своего ранга: освободившееся место менее важные не берут, пока он ждёт.
Иначе долгая проверка перехватывала бы его каждый раз.

Одних мест мало: процесс убили (перезапуск бота) — место свободно, а окно в антике висит.
Поэтому, взяв место, сверяемся с самим антиком: открытые там окна, которых нет ни за одним
занятым местом (остались от прежнего процесса, не закрылись, открыты руками), тоже идут в
счёт. Чьё окно за каким местом — в файле slot-N.who, его пишет занявший (Place.mark).

    python -m profiles.profile_slots      # сколько можно сразу и что открыто сейчас
    python -m profiles.profile_slots 3    # поменять, действует сразу
"""

from __future__ import annotations

import json
import logging
import os
import random
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

from core import db, undetectable
from tg.tg_lock import ProcessLock

SETTING = "profiles_max"
DEFAULT, TOP = 2, 4
LOGIN, WORK, CHECK = 0, 1, 2            # ранги: меньше — важнее
LABEL = {LOGIN: "вход", WORK: "правка или Telegram", CHECK: "проверка"}
LIST_TIMEOUT = 15.0                     # список профилей у антика
AGAIN = (3.0, 6.0)                      # окна заняли места — спросим антик снова через
UNKNOWN_SEC = 60.0                      # антик молчит дольше — решают одни места, как без сверки
log = logging.getLogger("vkbot.slots")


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


def _keys(who) -> set[str]:
    """По чему узнаём профиль: id, cloud_id и имя. who — строка базы, запись /list или имя."""
    if not who:
        return set()
    if not isinstance(who, dict):
        who = {"name": who}
    out = {str(who[k]) for k in ("id", "profile_id", "cloud_id") if who.get(k)}
    name = undetectable.norm_name(who.get("name"))
    return out | ({"имя:" + name} if name else set())


class Place(ProcessLock):
    """Занятое место. mark(who) — чей профиль за ним откроют."""

    def __init__(self, n: int, rank: int = WORK):
        super().__init__(_dir() / f"slot-{n}.lock")
        self.n, self.rank = n, rank

    def mark(self, who) -> None:
        try:
            self.path.with_suffix(".who").write_text(json.dumps(
                {"keys": sorted(_keys(who)), "label": LABEL.get(self.rank, "")},
                ensure_ascii=False), encoding="utf-8")
        except OSError:                     # не записали — окно посчитают лишним, это безопасно
            pass

    def owner(self) -> dict | None:
        """None — место свободно; иначе запись занявшего (пустая — ещё не подписал)."""
        if self.acquire():
            self.release()
            return None
        try:
            data = json.loads(self.path.with_suffix(".who").read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}


def _started() -> list[dict]:
    """Окна, открытые на этом сервере: по антику и те наши, которые он потерял, когда
    падал (undetectable.open_browsers). Антик не запущен — только вторые."""
    try:
        windows = [p for p in undetectable.list_profiles(timeout=LIST_TIMEOUT)
                   if isinstance(p, dict) and str(p.get("status")).lower() == "started"]
    except undetectable.UndetectableTransportError as exc:
        if not exc.not_sent:
            raise
        windows = []
    ids = {str(p.get("id")) for p in windows}
    return windows + [b for b in undetectable.open_browsers() if b["id"] not in ids]


def leftovers() -> list[dict]:
    """Открытые нами окна, за которыми уже нет занятого места: работу оборвали."""
    windows = undetectable.open_browsers()
    if not windows:
        return []
    known = set().union(*(o.get("keys") or [] for i in range(TOP)
                          for o in [Place(i).owner()] if o is not None))
    return [b for b in windows if not _keys(b) & known]


def _count(skip: int | None = None, own=None) -> tuple[int, list[dict]]:
    """(занято мест, открытые окна не за ними). skip — своё место, own — свой профиль:
    его окно, если осталось, перед работой закроют или откажутся от него."""
    windows = _started()                    # сначала окна: место занимают раньше, чем открывают
    owners = [o for i in range(TOP) if i != skip
              for o in [Place(i).owner()] if o is not None]
    known = set(_keys(own)).union(*(o.get("keys") or [] for o in owners))
    return len(owners), [p for p in windows if not _keys(p) & known]


class Slots:
    """Один ждущий. take() не ждёт: место (отдать — .release()) или None."""

    def __init__(self, rank: int):
        self.rank = rank
        self._claim: ProcessLock | None = None
        self._again = 0.0                   # раньше этого антик не спрашиваем
        self._silent: float | None = None   # с какого времени он не отвечает
        self._said: list[str] = []          # о каких окнах уже написали в лог

    def take(self, claim: bool = True, who=None) -> Place | None:
        """claim=False — не досталось и не надо: в очередь не встаём. who — чей профиль
        откроем (можно позже: place.mark)."""
        if time.monotonic() >= self._again and not self._yield_to_others():
            for i in range(limit()):
                place = Place(i, self.rank)
                if not place.acquire():
                    continue
                try:
                    place.mark(who)         # и стираем запись прежнего
                    fits = self._fits(i, who)
                except BaseException:
                    place.release()
                    raise
                if fits:
                    self.drop()
                    return place
                place.release()
                self._again = time.monotonic() + random.uniform(*AGAIN)
                break
        if claim:
            self._stand()
        return None

    def _fits(self, n: int, who) -> bool:
        """Не выйдет ли вместе с уже открытыми окнами больше предела."""
        now = time.monotonic()
        try:
            held, extra = _count(n, who)
        except undetectable.UndetectableError as exc:
            if self._silent is None:
                self._silent = now
                log.warning("не узнал у антика, что открыто: %s", type(exc).__name__)
            return now - self._silent >= UNKNOWN_SEC
        self._silent = None
        if held + len(extra) < limit():
            self._said = []
            return True
        names = sorted(str(p.get("name") or "без имени") for p in extra)
        if names and names != self._said:
            self._said = names
            log.warning("новый профиль ждёт: в антике уже открыты окна вне очереди: %s",
                        ", ".join(names))
        return False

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
    try:
        windows = _started()
    except undetectable.UndetectableError:
        print("Что открыто сейчас — неизвестно: антик не ответил")
        return 0
    owners = [o for i in range(TOP) for o in [Place(i).owner()] if o is not None]
    print(f"Открыто сейчас: {len(windows)}, занято мест: {len(owners)}")
    for p in windows:
        label = next((o.get("label") for o in owners if _keys(p) & set(o.get("keys") or [])), "")
        print(f"  {p.get('name') or 'без имени'} — "
              + (label or "вне очереди: открыто руками или осталось незакрытым"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
