"""Журнал замен: одна запись на замену, стадии и итог."""

from core import db


def _use(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")


def test_request_opens_replacement(tmp_path, monkeypatch):
    _use(tmp_path, monkeypatch)
    with db.connect() as c:
        db.request_replacement(c, "vk-1", requested_by="ivan", requested_chat="5")
        items = db.replacements_for(c, "vk-1")
    assert len(items) == 1
    assert items[0]["requested_by"] == "ivan" and items[0]["finished_at"] is None


def test_fulfill_then_login_finishes(tmp_path, monkeypatch):
    _use(tmp_path, monkeypatch)
    with db.connect() as c:
        db.request_replacement(c, "vk-1", requested_by="ivan", requested_chat="5")
        db.fulfill_request(c, "vk-1", "+79990000000", "p")
        db.set_status(c, "vk-1", "logged_in")
        r = db.replacements_for(c, "vk-1")[0]
    assert r["fulfilled_at"] and r["finished_at"] and r["result"] == "logged_in"


def test_second_request_is_separate(tmp_path, monkeypatch):
    _use(tmp_path, monkeypatch)
    with db.connect() as c:
        db.request_replacement(c, "vk-1")
        db.set_status(c, "vk-1", "logged_in")                 # первая завершена
        db.request_replacement(c, "vk-1")                     # вторая — отдельная
        items = db.replacements_for(c, "vk-1")
    assert len(items) == 2 and items[0]["finished_at"] is None   # свежая открыта


def test_double_request_no_duplicate(tmp_path, monkeypatch):
    _use(tmp_path, monkeypatch)
    with db.connect() as c:
        db.request_replacement(c, "vk-1")
        db.request_replacement(c, "vk-1")                     # повторный запрос, замена ещё идёт
        items = db.replacements_for(c, "vk-1")
    assert len(items) == 1


def test_cancel_finishes(tmp_path, monkeypatch):
    _use(tmp_path, monkeypatch)
    with db.connect() as c:
        db.request_replacement(c, "vk-1")
        db.cancel_request(c, "vk-1")
        r = db.replacements_for(c, "vk-1")[0]
    assert r["result"] == "cancelled" and r["finished_at"]


def test_proactive_queue_creates_fulfilled(tmp_path, monkeypatch):
    _use(tmp_path, monkeypatch)
    with db.connect() as c:
        db.queue_replacement(c, "vk-x", "+79990000000", "p")   # без заявки
        items = db.replacements_for(c, "vk-x")
    assert len(items) == 1 and items[0]["fulfilled_at"] and items[0]["requested_by"] is None
