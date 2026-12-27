"""Темп и расписание входов (login_schedule)."""

from datetime import datetime, timezone

import pytest

from core import db
from vk import login_schedule as ls


def _msk(h, m=0):
    """Момент времени, который в Москве показывает h:m (UTC = МСК-3)."""
    return datetime(2026, 9, 27, (h - 3) % 24, m, tzinfo=timezone.utc)


def _cfg(**kw):
    return {**ls.DEFAULT, **kw}


@pytest.fixture
def conn(tmp_path):
    with db.connect(tmp_path / "t.db") as c:
        yield c


# --- окно --------------------------------------------------------------------

def test_window_off_is_always_open():
    assert ls.window_open(_cfg(window_on=False), _msk(14)) is True


def test_window_same_day():
    cfg = _cfg(window_on=True, window_from="01:00", window_to="07:00")
    assert ls.window_open(cfg, _msk(0, 59)) is False
    assert ls.window_open(cfg, _msk(1, 0)) is True       # начало включено
    assert ls.window_open(cfg, _msk(6, 59)) is True
    assert ls.window_open(cfg, _msk(7, 0)) is False      # конец не включён
    assert ls.window_open(cfg, _msk(15)) is False


def test_window_across_midnight():
    cfg = _cfg(window_on=True, window_from="22:00", window_to="06:00")
    assert ls.window_open(cfg, _msk(23)) is True
    assert ls.window_open(cfg, _msk(0, 30)) is True
    assert ls.window_open(cfg, _msk(5, 59)) is True
    assert ls.window_open(cfg, _msk(6)) is False
    assert ls.window_open(cfg, _msk(21, 59)) is False


def test_window_uses_moscow_time_not_utc():
    """Окно задаётся по МСК: 02:00 МСК — это 23:00 UTC прошлых суток."""
    cfg = _cfg(window_on=True, window_from="01:00", window_to="03:00")
    utc_23 = datetime(2026, 9, 26, 23, 0, tzinfo=timezone.utc)
    assert ls.window_open(cfg, utc_23) is True


def test_next_change_opens_and_closes():
    cfg = _cfg(window_on=True, window_from="01:00", window_to="07:00")
    assert ls.next_change(cfg, _msk(15)).strftime("%H:%M") == "01:00"   # закрыто → откроется
    assert ls.next_change(cfg, _msk(3)).strftime("%H:%M") == "07:00"    # открыто → закроется
    assert ls.next_change(_cfg(window_on=False), _msk(3)) is None


# --- темп --------------------------------------------------------------------

def test_gate_pace():
    cfg = _cfg(interval_sec=90)
    assert ls.gate(cfg, _msk(12), None, 1000.0) == (True, "ok")          # первый вход
    assert ls.gate(cfg, _msk(12), 1000.0, 1089.0) == (False, "pace")      # рано
    assert ls.gate(cfg, _msk(12), 1000.0, 1090.0) == (True, "ok")


def test_gate_window_beats_pace():
    cfg = _cfg(window_on=True, window_from="01:00", window_to="07:00")
    assert ls.gate(cfg, _msk(12), None, 1000.0) == (False, "window")


def test_default_pace_stays_under_forty_per_hour():
    """По логам лимит VK на первой попытке заметно реже, пока мы входим реже
    40 раз в час. Умолчание не должно тихо уехать выше."""
    assert ls.DEFAULT["interval_sec"] >= 90          # 3600/90 = не больше 40 в час


# --- валидация и хранение ----------------------------------------------------

@pytest.mark.parametrize("args", [
    (5, False, "01:00", "07:00"),        # слишком часто
    (99999, False, "01:00", "07:00"),    # слишком редко
    ("abc", False, "01:00", "07:00"),
    (90, True, "25:00", "07:00"),
    (90, True, "1:00pm", "07:00"),
    (90, True, "03:00", "03:00"),        # пустое/суточное окно — неоднозначно
])
def test_validate_rejects(args):
    with pytest.raises(ls.ScheduleError):
        ls.validate(*args)


def test_validate_normalizes_time():
    assert ls.validate(90, True, "1:05", "7:00")["window_from"] == "01:05"


def test_load_defaults_on_empty_db(conn):
    assert ls.load(conn) == ls.DEFAULT


def test_save_and_load_roundtrip(conn):
    ls.save(conn, {"interval_sec": 120, "window_on": True,
                   "window_from": "22:00", "window_to": "06:00"}, by="admin")
    got = ls.load(conn)
    assert got == {"interval_sec": 120, "window_on": True,
                   "window_from": "22:00", "window_to": "06:00"}


def test_load_survives_garbage(conn):
    """Битое значение в БД не должно останавливать входы — берём умолчание поля."""
    db.set_setting(conn, ls.KEY_INTERVAL, "не число")
    db.set_setting(conn, ls.KEY_WINDOW, "{сломанный json")
    assert ls.load(conn) == ls.DEFAULT


def test_describe_for_panel():
    cfg = _cfg(interval_sec=90, window_on=True, window_from="01:00", window_to="07:00")
    d = ls.describe(cfg, _msk(15, 20))
    assert d["open"] is False and d["now_msk"] == "15:20"
    assert d["next_change_msk"] == "01:00" and d["per_hour_max"] == 40


def test_parallel_logins_setting(monkeypatch, tmp_path, capsys):
    from core import db
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "p.db")
    monkeypatch.delenv("VK_LOGIN_CONCURRENCY", raising=False)
    with db.connect() as c:
        assert ls.parallel(c) == 1                       # по умолчанию по одному
    assert ls.main(["2"]) == 0 and "сразу 2" in capsys.readouterr().out
    with db.connect() as c:
        assert ls.parallel(c) == 2
        db.set_setting(c, ls.KEY_PARALLEL, "9", "x")
        assert ls.parallel(c) == 2                       # больше двух не бывает
        db.set_setting(c, ls.KEY_PARALLEL, "abc", "x")
        assert ls.parallel(c) == 1
    assert ls.main(["3"]) == 2 and ls.main(["1"]) == 0
