"""Тесты загрузки аккаунтов в main.py."""

import json

import pytest

import main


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
