"""Бронь профиля за человеком: метёлка бота не должна закрывать открытое окно."""

from datetime import datetime, timedelta, timezone

import pytest

from service import bot
from profiles import manual_hold


@pytest.fixture(autouse=True)
def tmp_hold_file(tmp_path, monkeypatch):
    monkeypatch.setattr(manual_hold, "FILE", tmp_path / "manual_hold.json")


def test_hold_then_held():
    manual_hold.hold("5.4.1 Андрей", minutes=30)
    assert manual_hold.held() == {"5.4.1 Андрей"}


def test_hold_many_and_release_one():
    manual_hold.hold(["a", "b"], minutes=30)
    manual_hold.release("a")
    assert manual_hold.held() == {"b"}


def test_release_all():
    manual_hold.hold(["a", "b"], minutes=30)
    manual_hold.release()
    assert manual_hold.held() == set()


def test_expired_hold_is_ignored():
    """Забытая бронь не должна навсегда отключать метёлку — иначе вернётся
    утечка браузеров, ради которой метёлку и делали."""
    manual_hold.hold("a", minutes=10)
    later = datetime.now(timezone.utc) + timedelta(minutes=11)
    assert manual_hold.held(now=later) == set()


def test_missing_file_is_empty():
    assert manual_hold.held() == set()


def test_broken_file_is_empty(tmp_path):
    manual_hold.FILE.parent.mkdir(parents=True, exist_ok=True)
    manual_hold.FILE.write_text("{не json", encoding="utf-8")
    assert manual_hold.held() == set()


def test_sweep_skips_held_profile(monkeypatch):
    """Главное: метёлка обходит забронированный профиль и гасит остальные."""
    accounts = [{"name": "held-one"}, {"name": "stale-one"}]
    started = [{"id": "1", "name": "held-one"}, {"id": "2", "name": "stale-one"}]
    stopped = []

    class FakeConn:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(bot.db, "connect", lambda *a, **k: FakeConn())
    monkeypatch.setattr(bot.db, "list_accounts", lambda conn: accounts)
    from core import undetectable
    monkeypatch.setattr(undetectable, "started_profiles", lambda: started)
    monkeypatch.setattr(undetectable, "stop_profile", lambda pid: stopped.append(pid))

    manual_hold.hold("held-one", minutes=30)
    assert bot._sweep_started_profiles() == ["stale-one"]
    assert stopped == ["2"]                     # забронированный не закрыт


def test_two_processes_do_not_erase_each_other(tmp_path):
    """Два скрипта правки бронируют и снимают разом — чужая бронь цела всё время."""
    import subprocess
    import sys
    from pathlib import Path
    code = ("import sys; from profiles import manual_hold as m; from pathlib import Path\n"
            "m.FILE = Path(sys.argv[1]); me = sys.argv[2]\n"
            "m.hold('keep-' + me, 30)\n"
            "for i in range(60):\n"
            "    m.hold(me, 30); got = m.held()\n"
            "    assert me in got and 'keep-' + me in got, got\n"
            "    m.release(me)\n")
    root = Path(manual_hold.__file__).parent.parent
    ps = [subprocess.Popen([sys.executable, "-c", code, str(manual_hold.FILE), n], cwd=root,
                           stderr=subprocess.PIPE, text=True) for n in ("a", "b", "c")]
    errs = [p.communicate(timeout=60)[1] for p in ps]
    assert [p.returncode for p in ps] == [0, 0, 0], errs
    assert manual_hold.held() == {"keep-a", "keep-b", "keep-c"}
