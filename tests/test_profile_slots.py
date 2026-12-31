"""Общий предел открытых профилей: входы, правки, проверка и Telegram вместе."""

import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from core import db, undetectable
from profiles import profile_slots as ps
from service import worker
from tg import tg_jobs
from vk import main, vk_edit

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def base(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "s.db")


def test_two_by_default_and_the_command_changes_it(base, capsys):
    assert ps.limit() == 2                                  # базы ещё нет
    a, b = ps.Slots(ps.LOGIN).take(), ps.Slots(ps.WORK).take()
    assert a and b and ps.Slots(ps.LOGIN).take(claim=False) is None
    assert ps.main(["3"]) == 0 and "не больше 3" in capsys.readouterr().out
    c = ps.Slots(ps.CHECK).take()                           # действует сразу
    assert c and ps.Slots(ps.LOGIN).take(claim=False) is None
    assert ps.main(["9"]) == 2 and ps.limit() == 3
    with db.connect() as conn:
        db.set_setting(conn, ps.SETTING, "чушь")
    assert ps.limit() == ps.DEFAULT
    for x in (a, b, c):
        x.release()


def test_freed_place_goes_to_the_more_important(base):
    held = [ps.Slots(ps.CHECK).take() for _ in range(2)]
    login, edit, check = ps.Slots(ps.LOGIN), ps.Slots(ps.WORK), ps.Slots(ps.CHECK)
    assert login.take() is None and login.waiting and edit.take() is None
    held.pop().release()
    assert check.take(claim=False) is None and edit.take() is None     # место есть, но его ждёт вход
    got = login.take()
    assert got and not login.waiting
    held.pop().release()
    assert check.take(claim=False) is None                  # следующими — правки
    place = edit.take()
    assert place and not edit.waiting
    got.release()
    last = check.take(claim=False)
    assert last                                             # важных нет — и проверка
    last.release()
    place.release()


def test_limit_holds_between_processes(base, tmp_path, monkeypatch):
    """Пять процессов разных рангов: одновременно не больше двух, дошли все."""
    log = tmp_path / "log.txt"
    code = ("import sys,time\nfrom pathlib import Path\n"
            "from profiles import profile_slots as ps\n"
            "s=ps.Slots(int(sys.argv[2]))\n"
            "for _ in range(3):\n"
            "    while not (p:=s.take()): time.sleep(0.01)\n"
            "    a=time.time(); time.sleep(0.08); b=time.time()\n"
            "    p.release()\n"
            "    Path(sys.argv[1]+sys.argv[3]).open('a').write(f'{a} {b}\\n')\n")
    monkeypatch.setenv("VK_DB_PATH", str(tmp_path / "s.db"))
    procs = [subprocess.Popen([sys.executable, "-c", code, str(log), str(i % 3), str(i)], cwd=ROOT)
             for i in range(5)]
    assert [p.wait(60) for p in procs] == [0] * 5
    spans = [tuple(map(float, line.split())) for i in range(5)
             for line in Path(f"{log}{i}").read_text().splitlines()]
    assert len(spans) == 15
    assert max(sum(a <= t < b for a, b in spans) for t, _ in spans) == 2


def test_dead_process_leaves_no_place_taken(base, tmp_path, monkeypatch):
    code = ("import os\nfrom profiles import profile_slots as ps\n"
            "keep=[ps.Slots(0).take(), ps.Slots(0).take()]\nw=ps.Slots(0)\nw.take()\n"
            "assert all(keep) and w.waiting\nos._exit(0)\n")
    monkeypatch.setenv("VK_DB_PATH", str(tmp_path / "s.db"))
    assert subprocess.run([sys.executable, "-c", code], cwd=ROOT, timeout=60).returncode == 0
    place = ps.Slots(ps.CHECK).take()
    assert place
    place.release()


def test_login_wave_takes_only_free_places(base, monkeypatch):
    acc = [{"name": n, "vk_login": n, "vk_password": "p"} for n in "AB"]
    monkeypatch.setattr(db, "accounts_needing_login", lambda conn: list(acc))
    slots, ran = ps.Slots(ps.LOGIN), []
    other = [ps.Slots(ps.WORK).take(), ps.Slots(ps.WORK).take()]

    def login(a):
        ran.append(a["name"])
        return "logged_in"
    with db.connect() as conn:
        assert worker.login_batch(conn, login, concurrency=2, slots=slots) == []
        assert ran == [] and slots.waiting                  # правки заняли оба места — ждём
        other.pop().release()
        assert len(worker.login_batch(conn, login, concurrency=2, slots=slots)) == 1
        assert ran == ["A"] and not slots.waiting
        other.pop().release()
        assert len(worker.login_batch(conn, login, concurrency=2, slots=slots)) == 2
        assert ps.Slots(ps.CHECK).take(claim=False).release() is None      # места отданы
        acc.clear()
        slots._stand()
        assert worker.login_batch(conn, login, concurrency=2, slots=slots) == []
        assert not slots.waiting                            # очередь пуста — место не держим


def test_edit_waits_for_a_place(base, monkeypatch):
    with db.connect() as c:
        db.upsert_account(c, {"name": "A"})
        db.vk_edit_add(c, "b1", [("A", {"city": "X"})])
    r = vk_edit.Runner(pause=lambda: 0)
    done = []
    monkeypatch.setattr(r, "_item", lambda row, acc, slot: done.append(row["name"]) or
                        {"status": "ok", "stage": "steps", "done": ["city"]})
    monkeypatch.setattr(r, "_sleep", lambda left: True)
    busy = [ps.Slots(ps.LOGIN).take(), ps.Slots(ps.LOGIN).take()]
    assert r.run_next() and done == []
    with db.connect() as c:
        assert db.vk_edit_latest(c)["A"]["status"] == "queued"      # не начата, просто ждёт
    busy.pop().release()
    assert r.run_next() and done == ["A"]
    assert not r.run_next() and not r._slots[0].waiting
    place = ps.Slots(ps.CHECK).take(claim=False)
    assert place                                            # место отдали
    place.release()
    busy.pop().release()


def test_telegram_waits_and_can_be_cancelled(base, monkeypatch):
    monkeypatch.setattr(tg_jobs, "SLOT_POLL", 0.01)
    r = tg_jobs.Runner(pause=lambda k: 0)
    busy = [ps.Slots(ps.LOGIN).take(), ps.Slots(ps.LOGIN).take()]
    halts = iter(["", "", "cancelled"])
    monkeypatch.setattr(r, "_halt", lambda job: next(halts))
    assert r._place(1) == ("cancelled", None)
    monkeypatch.setattr(r, "_halt", lambda job: "")
    threading.Timer(0.1, busy.pop().release).start()
    halt, place = r._place(1)
    assert not halt and place
    place.release()
    busy.pop().release()


@pytest.mark.parametrize("parallel", [1, 2])
def test_check_shares_places_with_logins(base, tmp_path, monkeypatch, parallel):
    from ops import check_vk as cv
    monkeypatch.setattr(cv, "_disk_low", lambda: False)
    monkeypatch.setattr(cv.vk_check, "stop_asked", lambda: False)
    monkeypatch.setattr(cv, "busy_reason", lambda *a: "")
    login = ps.Slots(ps.LOGIN).take()                       # одно место занял вход
    now, peak = [0], [0]

    def one(p):
        now[0] += 1
        peak[0] = max(peak[0], now[0])
        time.sleep(0.02)
        now[0] -= 1
        return cv.ALIVE, ""
    res = {}
    todo = [{"id": str(i), "name": f"1.{i} А", "folder": "F"} for i in range(3)]
    cv.run(todo, res, tmp_path / "c.csv", one, lambda s: None, parallel=parallel)
    assert len(res[cv.ALIVE]) == 3 and peak[0] == 1
    # мест нет вовсе и просят остановить — выходим, а не ждём вечно
    second = ps.Slots(ps.LOGIN).take()
    asked = iter([False] * parallel + [True] * 99)
    monkeypatch.setattr(cv.vk_check, "stop_asked", lambda: next(asked))
    res = {}
    cv.run(todo, res, tmp_path / "d.csv", one, lambda s: None, parallel=parallel)
    assert res == {}
    login.release()
    second.release()


# --- антик не ответил на запуск, а окно открылось -----------------------------------

def _late(monkeypatch, exc, opens_after):
    seen = {"asked": 0, "stopped": [], "t": 0.0}
    u = main.undetectable

    def start(pid):
        seen["tried"] = True
        raise exc

    def is_started(pid):
        if not seen.get("tried"):
            return False
        seen["asked"] += 1
        return seen["asked"] > opens_after
    monkeypatch.setattr(u, "start_profile", start)
    monkeypatch.setattr(u, "is_started", is_started)
    monkeypatch.setattr(u, "wait_unlocked", lambda pid: "available")
    monkeypatch.setattr(u, "release_lock", lambda pid: True)
    monkeypatch.setattr(u, "stop_profile_verified", lambda pid: seen["stopped"].append(pid) or True)

    def sleep(s):
        seen["t"] += s
    monkeypatch.setattr(main, "time", types.SimpleNamespace(
        monotonic=lambda: seen["t"], sleep=sleep, perf_counter=time.perf_counter))
    return seen


ACC = {"name": "A", "vk_login": "+1", "vk_password": "p"}


@pytest.mark.parametrize("exc,opens_after,stopped", [
    (undetectable.UndetectableTransportError("нет ответа"), 4, ["PID"]),       # открылось позже
    (undetectable.UndetectableTransportError("нет ответа"), 999, []),          # так и не открылось
    (undetectable.UndetectableTransportError("отказ", not_sent=True), 0, []),  # запрос не дошёл
    (undetectable.UndetectableError("нет debug_port"), 0, ["PID"]),            # открылось без порта
    (undetectable.ProfileLockedError("is locked"), 0, []),                     # открыт не у нас
])
def test_window_opened_after_a_failed_start_is_closed(monkeypatch, exc, opens_after, stopped):
    seen = _late(monkeypatch, exc, opens_after)
    with pytest.raises(type(exc)):
        main.login_account(dict(ACC), profile_id="PID", close_after=True)
    assert seen["stopped"] == stopped and seen["t"] <= main.LATE_START_SEC + 3


def test_telegram_closes_a_late_window_too(monkeypatch):
    sys.path.insert(0, str(ROOT / "ops"))
    import tg_antik
    calls = []
    u = types.SimpleNamespace(
        ProfileStartedError=undetectable.ProfileStartedError,
        ProfileLockedError=undetectable.ProfileLockedError,
        UndetectableTransportError=undetectable.UndetectableTransportError,
        is_started=lambda pid: True,
        stop_profile_verified=lambda pid: calls.append(pid) or True, release_lock=lambda pid: True)

    def start(pid, **kw):
        raise undetectable.UndetectableTransportError("нет ответа")
    u.start_profile = start
    monkeypatch.setattr(tg_antik, "pick_profile", lambda u, n: {"id": "p1", "status": "Available"})
    with pytest.raises(undetectable.UndetectableTransportError):
        tg_antik._open_profile(u, "x", {})
    assert calls == ["p1"]
