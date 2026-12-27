"""Тесты загрузки аккаунтов в main.py."""

import json

import pytest

from vk import main
from core import undetectable


def _write_accounts(tmp_path, data):
    f = tmp_path / "accounts.json"
    f.write_text(json.dumps(data), encoding="utf-8")
    return f


def test_load_account_default_first(tmp_path, monkeypatch):
    f = _write_accounts(tmp_path, {"accounts": [
        {"profile_id": "A", "vk_login": "a"},
        {"profile_id": "B", "vk_login": "b"},
    ]})
    monkeypatch.setattr(main, "ACCOUNTS_FILE", f)
    assert main.load_account(None)["profile_id"] == "A"


def test_load_account_by_profile_id(tmp_path, monkeypatch):
    f = _write_accounts(tmp_path, {"accounts": [
        {"profile_id": "A", "vk_login": "a"},
        {"profile_id": "B", "vk_login": "b"},
    ]})
    monkeypatch.setattr(main, "ACCOUNTS_FILE", f)
    assert main.load_account("B")["vk_login"] == "b"


def test_load_account_by_name(tmp_path, monkeypatch):
    f = _write_accounts(tmp_path, {"accounts": [
        {"profile_id": "A", "name": "alpha", "vk_login": "a"},
        {"profile_id": "B", "name": "beta", "vk_login": "b"},
    ]})
    monkeypatch.setattr(main, "ACCOUNTS_FILE", f)
    assert main.load_account("beta")["profile_id"] == "B"


def test_load_account_unknown_exits(tmp_path, monkeypatch):
    f = _write_accounts(tmp_path, {"accounts": [{"profile_id": "A"}]})
    monkeypatch.setattr(main, "ACCOUNTS_FILE", f)
    with pytest.raises(SystemExit):
        main.load_account("missing")


def test_load_account_empty_exits(tmp_path, monkeypatch):
    f = _write_accounts(tmp_path, {"accounts": []})
    monkeypatch.setattr(main, "ACCOUNTS_FILE", f)
    with pytest.raises(SystemExit):
        main.load_account(None)


# --- resolve_account_profile_id: портабельный поиск профиля -------------------

def _fake_resolver(mapping):
    """resolve_profile_id, который знает только ключи mapping, остальное — ошибка."""
    def fake(ref):
        if ref in mapping:
            return mapping[ref]
        raise undetectable.UndetectableError(f"no {ref}")
    return fake


def test_resolve_prefers_cloud_id(monkeypatch):
    calls = []
    def fake(ref):
        calls.append(ref)
        if ref == "CID":
            return "REAL"
        raise undetectable.UndetectableError("no")
    monkeypatch.setattr(main.undetectable, "resolve_profile_id", fake)
    acc = {"cloud_id": "CID", "name": "N", "profile_id": "PID"}
    assert main.resolve_account_profile_id(acc) == "REAL"
    assert calls[0] == "CID"  # cloud_id пробуется первым


def test_resolve_falls_back_to_name(monkeypatch):
    # cloud_id нет, локальный profile_id чужой — должен найтись по name
    monkeypatch.setattr(main.undetectable, "resolve_profile_id",
                        _fake_resolver({"N": "REAL"}))
    acc = {"cloud_id": None, "name": "N", "profile_id": "local-pc-id"}
    assert main.resolve_account_profile_id(acc) == "REAL"


def test_resolve_none_when_unresolvable(monkeypatch):
    monkeypatch.setattr(main.undetectable, "resolve_profile_id",
                        _fake_resolver({}))
    assert main.resolve_account_profile_id({"name": "x", "profile_id": "y"}) is None


# --- login_account: закрытие профиля после входа ------------------------------

class _FakePW:
    """Минимальная заглушка sync_playwright() — контекст-менеджер с chromium."""
    def __enter__(self):
        class _Page: pass
        class _Ctx:
            pages = [_Page()]
        class _Browser:
            contexts = [_Ctx()]
        class _Chromium:
            def connect_over_cdp(self, *a, **k): return _Browser()
        class _P:
            chromium = _Chromium()
        return _P()
    def __exit__(self, *a): return False


def _patch_login(monkeypatch, stop_calls):
    monkeypatch.setattr(main.undetectable, "start_profile", lambda pid: {})
    monkeypatch.setattr(main.undetectable, "cdp_endpoint", lambda d: "ws://x")
    monkeypatch.setattr(main.undetectable, "stop_profile",
                        lambda pid: stop_calls.append(pid))
    # По умолчанию не трогаем сеть: профиль не запущен, unlock — заглушка.
    monkeypatch.setattr(main.undetectable, "is_started", lambda pid: False)
    monkeypatch.setattr(main.undetectable, "wait_unlocked", lambda pid: "available")
    monkeypatch.setattr(main.undetectable, "release_lock", lambda pid: True)
    monkeypatch.setattr(main.undetectable, "unlock_profile",
                        lambda pid: pytest.fail("замок вслепую не снимаем"))
    monkeypatch.setattr(main, "sync_playwright", lambda: _FakePW())
    monkeypatch.setattr(main, "ensure_logged_in", lambda *a, **k: "logged_in")


def test_login_account_closes_profile_when_close_after(monkeypatch):
    stop_calls = []
    _patch_login(monkeypatch, stop_calls)
    acc = {"name": "vk-1", "vk_login": "+1", "vk_password": "p"}
    res = main.login_account(acc, profile_id="PID", close_after=True)
    assert res == "logged_in"
    assert stop_calls == ["PID"]            # профиль закрыт


def test_login_account_keeps_open_when_not_close_after(monkeypatch):
    stop_calls = []
    _patch_login(monkeypatch, stop_calls)
    acc = {"name": "vk-1", "vk_login": "+1", "vk_password": "p"}
    main.login_account(acc, profile_id="PID", close_after=False)
    assert stop_calls == []                 # профиль остался открытым


def test_login_restarts_a_hung_profile_before_login(monkeypatch):
    """Профиль завис в Started → перед входом гасим его (свежий старт), потом входим."""
    stop_calls = []
    _patch_login(monkeypatch, stop_calls)
    monkeypatch.setattr(main.undetectable, "is_started", lambda pid: True)
    ev = []
    monkeypatch.setattr(main.undetectable, "stop_profile_verified",
                        lambda pid, **k: ev.append("stop") or True)
    monkeypatch.setattr(main, "ensure_logged_in",
                        lambda *a, **k: ev.append("login") or "logged_in")
    main.login_account({"name": "vk-1", "vk_login": "+1", "vk_password": "p"},
                       profile_id="PID", close_after=True)
    assert ev[0] == "stop" and "login" in ev   # сначала остановили, потом входили


def test_interactive_does_not_restart_open_profile(monkeypatch):
    """`python -m vk.main` цепляется к уже открытому окну — гасить его не должны."""
    stop_calls = []
    _patch_login(monkeypatch, stop_calls)
    monkeypatch.setattr(main.undetectable, "is_started", lambda pid: True)
    pre = []
    monkeypatch.setattr(main.undetectable, "stop_profile_verified",
                        lambda pid, **k: pre.append(pid) or True)
    main.login_account({"name": "vk-1", "vk_login": "+1", "vk_password": "p"},
                       profile_id="PID", close_after=False)
    assert pre == []                        # интерактивный режим окно не трогает


def test_login_releases_cloud_profile_after_stop(monkeypatch):
    """После сессии профиль должен освободиться: замок ждём и снимаем только зависший."""
    ev = []
    _patch_login(monkeypatch, [])
    monkeypatch.setattr(main.undetectable, "stop_profile_verified",
                        lambda pid, **k: ev.append("stop") or True)
    monkeypatch.setattr(main.undetectable, "release_lock",
                        lambda pid: ev.append("release") or True)
    main.login_account({"name": "vk-1", "vk_login": "+1", "vk_password": "p"},
                       profile_id="PID", close_after=True)
    assert ev == ["stop", "release"]


def test_login_leaves_a_profile_open_elsewhere_alone(monkeypatch):
    """Профиль открыт у сотрудника: замок не снимаем и не запускаем — иначе его сессия
    не сохранится («The profile status must be Locked»)."""
    from service import worker
    _patch_login(monkeypatch, [])
    monkeypatch.setattr(main.undetectable, "wait_unlocked", lambda pid: "locked")
    monkeypatch.setattr(main.undetectable, "start_profile", lambda pid: pytest.fail("запустили"))
    with pytest.raises(main.undetectable.ProfileLockedError) as e:
        main.login_account({"name": "vk-1", "vk_login": "+1", "vk_password": "p"},
                           profile_id="PID", close_after=True)
    assert worker._classify_error(e.value) == "profile_locked"


def test_login_no_unlock_when_not_close_after(monkeypatch):
    ev = []
    _patch_login(monkeypatch, [])
    monkeypatch.setattr(main.undetectable, "unlock_profile", lambda pid: ev.append("unlock"))
    monkeypatch.setattr(main.undetectable, "release_lock", lambda pid: ev.append("release"))
    main.login_account({"name": "vk-1", "vk_login": "+1", "vk_password": "p"},
                       profile_id="PID", close_after=False)
    assert ev == []                         # интерактивный режим блокировку не трогает


def test_login_injects_cookies_before_start(monkeypatch):
    """Куки из аккаунта кладутся в профиль ПЕРЕД стартом (вход без пароля),
    и именно до start_profile."""
    import json as _json
    ev = []
    _patch_login(monkeypatch, [])
    monkeypatch.setattr(main.undetectable, "set_cookies",
                        lambda pid, cookies: ev.append(("cookies", len(cookies))))
    monkeypatch.setattr(main.undetectable, "start_profile",
                        lambda pid: ev.append(("start", pid)) or {})
    acc = {"name": "vk-1", "vk_login": "+1", "vk_password": "p",
           "cookies": _json.dumps([{"name": "remixsid", "value": "x"}])}
    main.login_account(acc, profile_id="PID", close_after=True)
    assert ("cookies", 1) in ev
    assert ev.index(("cookies", 1)) < ev.index(("start", "PID"))   # до старта


def test_login_no_cookies_no_set(monkeypatch):
    ev = []
    _patch_login(monkeypatch, [])
    monkeypatch.setattr(main.undetectable, "set_cookies", lambda pid, cookies: ev.append("set"))
    main.login_account({"name": "vk-1", "vk_login": "+1", "vk_password": "p"},
                       profile_id="PID", close_after=True)
    assert ev == []

def _dead_session_login(sid):
    def login(*a, **k):
        k["on_dead_session"]({sid})     # VK не пустил по куке сессии sid
        return "logged_in"
    return login


def _cookies_acc():
    import json as _json
    return {"name": "vk-1", "vk_login": "+1", "vk_password": "p",
            "cookies": _json.dumps([{"name": "remixsid", "value": "x"},
                                    {"name": "other", "value": "y"}])}


def test_login_marks_injected_cookies_dead(monkeypatch):
    """VK не пустил по куке, которую подложили из базы — помечаем аккаунт."""
    _patch_login(monkeypatch, [])
    monkeypatch.setattr(main.undetectable, "set_cookies", lambda pid, cookies: None)
    monkeypatch.setattr(main, "ensure_logged_in", _dead_session_login("x"))
    acc = _cookies_acc()
    main.login_account(acc, profile_id="PID", close_after=True)
    assert acc.get("cookies_dead") is True


def test_login_no_mark_when_profile_own_cookie_died(monkeypatch):
    # протухла собственная кука профиля, а не подложенная из базы — базу не трогаем
    _patch_login(monkeypatch, [])
    monkeypatch.setattr(main.undetectable, "set_cookies", lambda pid, cookies: None)
    monkeypatch.setattr(main, "ensure_logged_in", _dead_session_login("other-sid"))
    acc = _cookies_acc()
    main.login_account(acc, profile_id="PID", close_after=True)
    assert "cookies_dead" not in acc


def test_login_no_mark_without_injected_cookies(monkeypatch):
    _patch_login(monkeypatch, [])
    monkeypatch.setattr(main, "ensure_logged_in", _dead_session_login("x"))
    acc = {"name": "vk-1", "vk_login": "+1", "vk_password": "p"}
    main.login_account(acc, profile_id="PID", close_after=True)
    assert "cookies_dead" not in acc



def test_login_skips_cookies_of_other_login(monkeypatch):
    """Строка из базы, куки от прежнего логина (выдали новые креды) — в профиль их не
    кладём, иначе он открылся бы в старом аккаунте."""
    import json as _json
    ev = []
    _patch_login(monkeypatch, [])
    monkeypatch.setattr(main.undetectable, "set_cookies", lambda pid, cookies: ev.append("set"))
    acc = {"name": "vk-1", "vk_login": "+7000", "vk_password": "p",
           "cookies": _json.dumps([{"name": "remixsid", "value": "x"}]),
           "cookies_login": "+5519", "old_login": "+5519", "request": None, "status": "replaced"}
    main.login_account(acc, profile_id="PID", close_after=True)
    assert ev == []
    acc["cookies_login"] = "7000"                       # куки нового логина — кладём
    main.login_account(acc, profile_id="PID", close_after=True)
    assert ev == ["set"]
