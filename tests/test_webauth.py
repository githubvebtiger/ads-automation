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


# --- Login Widget (вход через Telegram на сайте) ---

def test_login_widget_valid():
    payload = webauth.build_login_widget(TOKEN, {"id": 7, "username": "ivan", "first_name": "Ivan"})
    data = webauth.verify_login_widget(payload, TOKEN)
    assert data is not None and data["id"] == "7" and data["username"] == "ivan"


def test_login_widget_tampered():
    payload = webauth.build_login_widget(TOKEN, {"id": 7, "username": "ivan"})
    payload["id"] = "999"                                  # подмена без пересчёта hash
    assert webauth.verify_login_widget(payload, TOKEN) is None


def test_login_widget_wrong_token():
    payload = webauth.build_login_widget(TOKEN, {"id": 7})
    assert webauth.verify_login_widget(payload, "999999:OTHER") is None


# --- сессии сайта ---

def test_session_round_trip():
    tok = webauth.make_session({"chat_id": 5, "username": "ivan"}, "secret", now=1000)
    s = webauth.read_session(tok, "secret", max_age_sec=100, now=1050)
    assert s["chat_id"] == 5 and s["username"] == "ivan"


def test_session_expired():
    tok = webauth.make_session({"chat_id": 5}, "secret", now=1000)
    assert webauth.read_session(tok, "secret", max_age_sec=100, now=2000) is None


def test_session_tampered():
    tok = webauth.make_session({"chat_id": 5}, "secret", now=1000)
    assert webauth.read_session(tok + "x", "secret") is None


def test_session_secret_deterministic_and_override():
    # один и тот же токен → один и тот же секрет (бот и веб совпадут)
    assert webauth.session_secret(TOKEN) == webauth.session_secret(TOKEN)
    assert webauth.session_secret(TOKEN) != webauth.session_secret("999999:OTHER")
    # явный override имеет приоритет над производным от токена
    assert webauth.session_secret(TOKEN, "custom") == "custom"
