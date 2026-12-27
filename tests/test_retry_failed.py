"""Тесты выбора аккаунтов для ретрая и кулдауна после флуда."""

from datetime import datetime, timedelta, timezone

from vk import retry_failed as r


def _acc(name, status, mins_ago=0):
    ts = (datetime.now(timezone.utc) - timedelta(minutes=mins_ago)).isoformat(timespec="seconds")
    return {"name": name, "status": status, "updated_at": ts}


def test_failed_selected():
    accs = [_acc("a", "failed"), _acc("b", "logged_in"), _acc("c", "captcha")]
    chosen, cooling = r.select("--failed", accs)
    assert chosen == ["a"] and cooling == []


def test_all_includes_failed_flood_captcha_error():
    accs = [_acc("a", "failed"), _acc("b", "flood_control", mins_ago=60),
            _acc("c", "captcha"), _acc("d", "error: X"), _acc("e", "logged_in")]
    chosen, _ = r.select("--all", accs)
    assert set(chosen) == {"a", "b", "c", "d"}


def test_flood_cooldown_skips_recent():
    accs = [_acc("fresh", "flood_control", mins_ago=2),
            _acc("old", "flood_control", mins_ago=60)]
    chosen, cooling = r.select("--flood", accs)
    assert chosen == ["old"]                       # старый флуд можно
    assert [n for n, _ in cooling] == ["fresh"]    # свежий — на кулдауне


def test_flood_cooldown_force_overrides():
    accs = [_acc("fresh", "flood_control", mins_ago=2)]
    chosen, cooling = r.select("--flood", accs, force=True)
    assert chosen == ["fresh"] and cooling == []
