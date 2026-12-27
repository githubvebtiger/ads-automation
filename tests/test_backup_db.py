"""Тесты резервного копирования БД — на временных файлах, без сети."""

import sqlite3

import backup_db
from core import db


def _make_db(path):
    c = sqlite3.connect(str(path))
    c.row_factory = sqlite3.Row
    db.init(c)
    db.upsert_account(c, {"name": "vk-1", "vk_login": "+1", "vk_password": "p"}, now="T1")
    c.commit()
    c.close()


def test_backup_creates_consistent_copy(tmp_path):
    src = tmp_path / "ads.db"
    _make_db(src)
    dest, removed = backup_db.backup(src, tmp_path / "backups", stamp="20260630-120000")
    assert dest.exists()
    # копия читается и содержит данные
    c = sqlite3.connect(str(dest))
    c.row_factory = sqlite3.Row
    names = [r["name"] for r in c.execute("SELECT name FROM accounts").fetchall()]
    c.close()
    assert names == ["vk-1"]
    assert removed == []


def test_prune_keeps_last_n(tmp_path):
    bdir = tmp_path / "backups"
    bdir.mkdir()
    for stamp in ("20260601-000000", "20260602-000000", "20260603-000000",
                  "20260604-000000"):
        (bdir / f"ads-{stamp}.db").write_text("x", encoding="utf-8")
    removed = backup_db.prune(bdir, keep=2)
    assert set(removed) == {"ads-20260601-000000.db", "ads-20260602-000000.db"}
    left = sorted(p.name for p in bdir.glob("ads-*.db"))
    assert left == ["ads-20260603-000000.db", "ads-20260604-000000.db"]


def test_prune_keep_zero_is_noop(tmp_path):
    bdir = tmp_path / "backups"
    bdir.mkdir()
    (bdir / "ads-20260601-000000.db").write_text("x", encoding="utf-8")
    assert backup_db.prune(bdir, keep=0) == []
    assert len(list(bdir.glob("ads-*.db"))) == 1
