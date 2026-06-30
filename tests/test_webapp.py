"""Тесты веб-API Mini App. Требуют FastAPI (на CI есть; локально — пропускаются)."""

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient   # noqa: E402

import bot                                   # noqa: E402
import db                                    # noqa: E402
import webauth                               # noqa: E402
import webapp                                # noqa: E402

TOKEN = "123456:TEST_TOKEN_abcDEF"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    # никаких файловых/env ролей — только то, что зададим в БД
    for env in ("TELEGRAM_ADMINS", "TELEGRAM_ISSUERS", "TELEGRAM_USERS"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setattr(bot, "ADMINS_FILE", tmp_path / "noadm.txt")
    monkeypatch.setattr(bot, "ISSUERS_FILE", tmp_path / "noiss.txt")
    monkeypatch.setattr(bot, "USERS_FILE", tmp_path / "nousr.txt")
    monkeypatch.setattr(webapp, "_bot_token", lambda: TOKEN)
    return TestClient(webapp.app)


def _hdr(user):
    return {"X-Telegram-Init-Data": webauth.build_init_data(TOKEN, user)}


def test_index_served(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "Замены аккаунтов" in r.text          # страница Mini App отдаётся


def test_me_returns_role(client):
    with db.connect() as c:
        db.set_role(c, "555", "admin")
    r = client.get("/api/me", headers=_hdr({"id": 555, "username": "ivan"}))
    assert r.status_code == 200
    assert r.json()["role"] == "admin"


def test_no_initdata_is_401(client):
    assert client.get("/api/me").status_code == 401


def test_request_and_board_flow(client):
    with db.connect() as c:
        db.set_role(c, "555", "user")
    h = _hdr({"id": 555, "username": "ivan"})
    r = client.post("/api/request", json={"names": "vk-1 vk-2"}, headers=h)
    assert r.status_code == 200 and r.json()["created"] == 2
    board = client.get("/api/board", headers=h).json()["items"]
    assert {i["name"] for i in board} == {"vk-1", "vk-2"}
    assert all(i["label"] for i in board)            # есть человекочитаемый статус


def test_pending_requires_issuer_or_admin(client):
    with db.connect() as c:
        db.set_role(c, "555", "user")
    # сотрудник не видит чужую очередь выдачи
    assert client.get("/api/pending", headers=_hdr({"id": 555})).status_code == 403


def test_fulfill_sets_replace_action(client):
    with db.connect() as c:
        db.set_role(c, "555", "user")
        db.set_role(c, "777", "issuer")
    # сотрудник просит замену
    client.post("/api/request", json={"names": "vk-9"}, headers=_hdr({"id": 555}))
    # выдающий вписывает креды
    r = client.post("/api/fulfill",
                    json={"items": [{"name": "vk-9", "login": "79990000000", "password": "p"}]},
                    headers=_hdr({"id": 777, "username": "issuer1"}))
    assert r.status_code == 200 and r.json()["done"] == ["vk-9"]
    with db.connect() as c:
        acc = db.get_account(c, "vk-9")
    assert acc["action"] == "replace" and acc["vk_login"] == "+79990000000"
