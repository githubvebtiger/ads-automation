"""Тесты фонового воркера — на :memory:-БД и инъекциях (без сети/Playwright)."""

import sqlite3

import pytest

import db
import worker


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    db.init(c)
    yield c
    c.close()


def _ready(conn, name, status="replaced", chat="555"):
    db.upsert_account(conn, {"name": name, "vk_login": "+1", "vk_password": "p",
                             "proxy": "", "action": "", "sheet": "s"}, now="T1")
    db.set_status(conn, name, status, now="T1")
    if chat:
        conn.execute("UPDATE accounts SET requested_chat=? WHERE name=?", (chat, name))


def test_login_next_nothing_to_do(conn):
    assert worker.login_next(conn, login_fn=lambda a: "logged_in") is None


def test_login_next_success_sets_status_and_notify(conn):
    _ready(conn, "vk-1", status="replaced", chat="555")
    res = worker.login_next(conn, login_fn=lambda a: "logged_in", now="T2")
    assert res["name"] == "vk-1" and res["result"] == "logged_in"
    assert res["notify"] == ("555", "✅ Замена готова: профиль vk-1 залогинен.")
    assert db.get_account(conn, "vk-1")["status"] == "logged_in"


def test_login_next_no_notify_on_failure(conn):
    _ready(conn, "vk-1", status="created", chat="555")
    res = worker.login_next(conn, login_fn=lambda a: "failed", now="T2")
    assert res["result"] == "failed"
    assert res["notify"] is None
    assert db.get_account(conn, "vk-1")["status"] == "failed"


def test_login_next_no_notify_without_chat(conn):
    _ready(conn, "vk-1", status="replaced", chat=None)
    res = worker.login_next(conn, login_fn=lambda a: "logged_in", now="T2")
    assert res["notify"] is None             # некого уведомлять


def test_login_next_one_at_a_time(conn):
    _ready(conn, "vk-1", status="created", chat="1")
    _ready(conn, "vk-2", status="created", chat="2")
    calls = []
    worker.login_next(conn, login_fn=lambda a: calls.append(a["name"]) or "logged_in", now="T2")
    assert len(calls) == 1                    # ровно один за вызов


def test_recreate_pending_runs_queue(conn):
    db.upsert_account(conn, {"name": "vk-new", "vk_login": "+1", "vk_password": "p",
                             "proxy": "1.2.3.4:1:u:pw", "action": "create", "sheet": "s"}, now="T1")
    res = worker.recreate_pending(
        conn,
        create_profile=lambda cfg: "PID",
        to_cloud=lambda ids: None,
        get_profile=lambda pid: {"cloud_id": "CID"},
    )
    assert res[0]["result"] == "created"
    assert db.get_account(conn, "vk-new")["status"] == "created"
