"""Тесты проверки подписи Telegram Mini App (initData) — без сети."""

import time

import webauth

TOKEN = "123456:TEST_TOKEN_abcDEF"


def test_valid_init_data_round_trips():
    init = webauth.build_init_data(TOKEN, {"id": 555, "username": "Ivan"})
    data = webauth.verify_init_data(init, TOKEN)
    assert data is not None
    assert data["user"]["id"] == 555
    assert data["user"]["username"] == "Ivan"


def test_tampered_data_rejected():
    init = webauth.build_init_data(TOKEN, {"id": 555, "username": "ivan"})
    tampered = init.replace("555", "999")          # подменили id, hash не пересчитан
    assert webauth.verify_init_data(tampered, TOKEN) is None


def test_wrong_token_rejected():
    init = webauth.build_init_data(TOKEN, {"id": 1})
    assert webauth.verify_init_data(init, "999999:OTHER") is None


def test_expired_rejected():
    old = int(time.time()) - 100000               # старше суток
    init = webauth.build_init_data(TOKEN, {"id": 1}, auth_date=old)
    assert webauth.verify_init_data(init, TOKEN, max_age_sec=86400) is None
    # с отключённой проверкой возраста — проходит
    assert webauth.verify_init_data(init, TOKEN, max_age_sec=0) is not None


def test_signature_field_is_ignored():
    # Telegram добавляет поле signature, которое НЕ входит в HMAC-проверку.
    init = webauth.build_init_data(TOKEN, {"id": 42}, extra={"signature": "abc123"})
    data = webauth.verify_init_data(init, TOKEN)
    assert data is not None and data["user"]["id"] == 42


def test_missing_or_empty():
    assert webauth.verify_init_data("", TOKEN) is None
    assert webauth.verify_init_data("user=%7B%7D", TOKEN) is None   # нет hash
