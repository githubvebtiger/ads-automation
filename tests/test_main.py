"""Тесты загрузки аккаунтов в main.py."""

import json

import pytest

import main
import undetectable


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
