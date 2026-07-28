"""Бронь профиля за человеком: метёлка бота не должна закрывать открытое окно."""

from datetime import datetime, timedelta, timezone

import pytest

import bot
import manual_hold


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
    import undetectable
    monkeypatch.setattr(undetectable, "started_profiles", lambda: started)
    monkeypatch.setattr(undetectable, "stop_profile", lambda pid: stopped.append(pid))

    manual_hold.hold("held-one", minutes=30)
    assert bot._sweep_started_profiles() == ["stale-one"]
    assert stopped == ["2"]                     # забронированный не закрыт
