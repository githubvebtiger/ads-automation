"""Тесты слоя БД — на временной SQLite-базе (без сети, без побочных эффектов)."""

import sqlite3

import pytest

import db


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    db.init(c)
    yield c
    c.close()


def acc(name, **kw):
    base = {"name": name, "vk_login": "+1", "vk_password": "p",
            "proxy": "1.2.3.4:11223:u:pw", "action": "", "sheet": "emp1"}
    base.update(kw)
    return base


def test_upsert_and_get(conn):
    db.upsert_account(conn, acc("vk-1"), now="T1")
    got = db.get_account(conn, "vk-1")
    assert got["vk_login"] == "+1"
    assert got["sheet"] == "emp1"
    assert got["updated_at"] == "T1"
    assert got["status"] is None


def test_get_missing_returns_none(conn):
    assert db.get_account(conn, "nope") is None


def test_upsert_updates_input_fields_only(conn):
    db.upsert_account(conn, acc("vk-1"), now="T1")
    # система проставила системные поля
    db.set_cloud_id(conn, "vk-1", "CID", now="T2")
    db.set_profile_id(conn, "vk-1", "PID", now="T2")
    db.set_status(conn, "vk-1", "logged_in", now="T2")
    # повторный ингест из таблицы с новым паролем/прокси
    db.upsert_account(conn, acc("vk-1", vk_password="newpass", proxy="9.9.9.9:1:u:pw"), now="T3")
    got = db.get_account(conn, "vk-1")
    assert got["vk_password"] == "newpass"     # поле ввода обновилось
    assert got["proxy"].startswith("9.9.9.9")
    assert got["cloud_id"] == "CID"            # системные поля сохранены
    assert got["profile_id"] == "PID"
    assert got["status"] == "logged_in"


def test_list_accounts_sorted(conn):
    db.upsert_account(conn, acc("vk-b"))
    db.upsert_account(conn, acc("vk-a"))
    names = [a["name"] for a in db.list_accounts(conn)]
    assert names == ["vk-a", "vk-b"]


def test_pending_actions_only_nonempty(conn):
    db.upsert_account(conn, acc("vk-1", action="create"))
    db.upsert_account(conn, acc("vk-2", action=""))
    db.upsert_account(conn, acc("vk-3", action="delete"))
    pend = db.pending_actions(conn)
    assert {a["name"] for a in pend} == {"vk-1", "vk-3"}


def test_set_status_and_clear_action(conn):
    db.upsert_account(conn, acc("vk-1", action="create"))
    db.set_status(conn, "vk-1", "created", now="T2")
    db.clear_action(conn, "vk-1", now="T2")
    got = db.get_account(conn, "vk-1")
    assert got["status"] == "created"
    assert got["action"] is None
    assert db.pending_actions(conn) == []


def test_set_field_rejects_unknown_field(conn):
    db.upsert_account(conn, acc("vk-1"))
    with pytest.raises(ValueError):
        db._set_field(conn, "vk-1", "vk_password", "hack")   # ввод нельзя менять так


def test_upsert_normalizes_empty_action_to_null(conn):
    db.upsert_account(conn, acc("vk-1", action="  "), now="T1")   # пробелы = нет команды
    assert db.get_account(conn, "vk-1")["action"] is None


def test_connect_rolls_back_on_exception(tmp_path):
    p = tmp_path / "ads.db"
    with pytest.raises(RuntimeError):
        with db.connect(p) as c:
            db.upsert_account(c, acc("vk-1"), now="T1")
            raise RuntimeError("boom")
    with db.connect(p) as c:
        assert db.get_account(c, "vk-1") is None      # запись откатилась


def test_request_replacement_creates_and_marks(conn):
    db.request_replacement(conn, "vk-1", requested_by="emp42", now="T1")
    got = db.get_account(conn, "vk-1")
    assert got["request"] == "requested"
    assert got["requested_by"] == "emp42"
    assert [a["name"] for a in db.pending_requests(conn)] == ["vk-1"]


def test_delete_request_by_status_only_deletes(conn):
    # аккаунт со status='requested' БЕЗ request (импорт/сид) — панель зовёт его
    # «ждёт выдачи»; удаление должно сработать по status, а не только по request
    conn.execute("INSERT INTO accounts(name, status) VALUES('vk-imp', 'requested')")
    assert db.delete_request(conn, "vk-imp") == "deleted"   # нет профиля → строку удалили
    assert db.get_account(conn, "vk-imp") is None


def test_delete_request_by_status_cancels_when_profile(conn):
    conn.execute("INSERT INTO accounts(name, status, cloud_id) VALUES('vk-imp2','requested','cid')")
    assert db.delete_request(conn, "vk-imp2") == "cancelled"   # есть профиль → отменили
    got = db.get_account(conn, "vk-imp2")
    assert got is not None and got["status"] == "cancelled"


def test_remove_from_board_unlinks_real_profile_any_status(conn):
    # реальный профиль в НЕ-пендинг статусе (failed) на доске — «Удалить заявку»
    # снимает с доски, но аккаунт и профиль остаются
    db.request_replacement(conn, "vk-r", requested_by="@e", requested_chat="900", now="T1")
    conn.execute("UPDATE accounts SET cloud_id='cid', status='failed', request=NULL WHERE name='vk-r'")
    assert db.remove_from_board(conn, "vk-r") == "unlinked"
    a = db.get_account(conn, "vk-r")
    assert a is not None                       # аккаунт остался
    assert a["requested_chat"] is None         # снят с доски заявок
    assert a["status"] == "failed"             # статус не тронут


def test_remove_from_board_deletes_junk(conn):
    conn.execute("INSERT INTO accounts(name, status, requested_chat) VALUES('vk-junk','requested','900')")
    assert db.remove_from_board(conn, "vk-junk") == "deleted"   # нет профиля → удалили
    assert db.get_account(conn, "vk-junk") is None


def test_fulfill_request_sets_creds_and_queues_replace(conn):
    db.request_replacement(conn, "vk-1", requested_by="emp42", now="T1")
    n = db.fulfill_request(conn, "vk-1", "+79990000000", "newpass", now="T2")
    assert n == 1
    got = db.get_account(conn, "vk-1")
    assert got["vk_login"] == "+79990000000"
    assert got["vk_password"] == "newpass"
    assert got["action"] == "replace"
    assert got["request"] is None
    assert db.pending_requests(conn) == []          # заявка снята
    assert {a["name"] for a in db.pending_actions(conn)} == {"vk-1"}  # в очереди replace


def test_fulfill_without_request_does_nothing(conn):
    db.upsert_account(conn, acc("vk-1"), now="T1")   # есть, но заявки нет
    n = db.fulfill_request(conn, "vk-1", "+7", "p", now="T2")
    assert n == 0
    assert db.get_account(conn, "vk-1")["action"] is None


def test_request_sets_stage_and_chat(conn):
    db.request_replacement(conn, "vk-1", requested_by="vasya", requested_chat="555", now="T1")
    got = db.get_account(conn, "vk-1")
    assert got["status"] == "requested"
    assert got["requested_chat"] == "555"


def test_fulfill_sets_fulfilled_stage(conn):
    db.request_replacement(conn, "vk-1", requested_by="v", requested_chat="555", now="T1")
    db.fulfill_request(conn, "vk-1", "+7", "p", now="T2")
    assert db.get_account(conn, "vk-1")["status"] == "fulfilled"


def test_accounts_needing_login(conn):
    db.upsert_account(conn, acc("vk-created"), now="T1")
    db.set_status(conn, "vk-created", "created", now="T2")
    db.upsert_account(conn, acc("vk-replaced"), now="T1")
    db.set_status(conn, "vk-replaced", "replaced", now="T2")
    db.upsert_account(conn, acc("vk-done"), now="T1")
    db.set_status(conn, "vk-done", "logged_in", now="T2")
    db.upsert_account(conn, acc("vk-queued", action="replace"), now="T1")
    db.set_status(conn, "vk-queued", "created", now="T2")   # ещё в очереди action — пропустить
    names = {a["name"] for a in db.accounts_needing_login(conn)}
    assert names == {"vk-created", "vk-replaced"}           # done и queued исключены


def test_pause_account(conn):
    db.upsert_account(conn, acc("vk-1", action="replace"), now="T1")
    db.set_status(conn, "vk-1", "flood_control", now="T1")
    assert db.pause_account(conn, "vk-1", now="T2") is True
    a = db.get_account(conn, "vk-1")
    assert a["status"] == "paused" and (a["action"] or "") == ""   # снят с очереди
    assert db.pause_account(conn, "vk-1", now="T3") is False        # уже paused
    # завершённые не паузим
    db.upsert_account(conn, acc("vk-done"), now="T1")
    db.set_status(conn, "vk-done", "logged_in", now="T1")
    assert db.pause_account(conn, "vk-done", now="T2") is False
    assert db.pause_account(conn, "нет-такого", now="T2") is False


def test_save_draft_does_not_wipe_with_empty(conn):
    db.request_replacement(conn, "vk-1")
    db.save_draft(conn, "vk-1", "+79990001122", "secret")
    db.save_draft(conn, "vk-1", "+79990001122", "")     # только логин — пароль не терять
    a = db.get_account(conn, "vk-1")
    assert a["vk_login"] == "+79990001122" and a["vk_password"] == "secret"
    db.save_draft(conn, "vk-1", "", "newpass")          # только пароль — логин не терять
    a = db.get_account(conn, "vk-1")
    assert a["vk_login"] == "+79990001122" and a["vk_password"] == "newpass"


def test_migration_adds_columns_to_old_db(tmp_path):
    import sqlite3
    p = tmp_path / "old.db"
    # старая схема без request/requested_by
    c = sqlite3.connect(str(p))
    c.execute("CREATE TABLE accounts (name TEXT PRIMARY KEY, status TEXT, updated_at TEXT)")
    c.commit()
    c.close()
    # init должен добить колонки
    with db.connect(p) as c:
        db.request_replacement(c, "vk-1", requested_by="x", now="T1")
        assert db.get_account(c, "vk-1")["request"] == "requested"


def test_connect_creates_db_file(tmp_path):
    p = tmp_path / "sub" / "ads.db"
    with db.connect(p) as c:
        db.upsert_account(c, acc("vk-1"), now="T1")
    assert p.exists()
    # переоткрываем — данные на месте (коммит сработал)
    with db.connect(p) as c:
        assert db.get_account(c, "vk-1")["vk_login"] == "+1"


def test_ticket_groups_one_request_not_the_minute(conn):
    """Две заявки, поданные в одну и ту же минуту, — РАЗНЫЕ пачки.
    Раньше группировка шла по времени с точностью до минуты, и вторая заявка
    подмешивалась к первой."""
    t1, t2 = db.new_ticket(), db.new_ticket()
    assert t1 != t2
    db.request_replacement(conn, "a-1", requested_chat="1", now="2026-07-28T10:00:01",
                           ticket=t1)
    db.request_replacement(conn, "a-2", requested_chat="1", now="2026-07-28T10:00:02",
                           ticket=t1)
    db.request_replacement(conn, "b-1", requested_chat="1", now="2026-07-28T10:00:40",
                           ticket=t2)
    got = db.latest_requests(conn)
    assert got["a-1"]["ticket"] == got["a-2"]["ticket"] == t1
    assert got["b-1"]["ticket"] == t2


def test_ticket_moves_account_to_the_new_request(conn):
    """Перезапрос того же профиля переносит его в свежую пачку, а не оставляет в старой."""
    t1, t2 = db.new_ticket(), db.new_ticket()
    db.request_replacement(conn, "a-1", requested_chat="1", now="T1", ticket=t1)
    db.request_replacement(conn, "a-1", requested_chat="1", now="T2", ticket=t2)
    assert db.latest_requests(conn)["a-1"]["ticket"] == t2


def test_migration_adds_ticket_to_old_replacements(tmp_path):
    """Старая БД без колонки ticket: init её добивает, заявки продолжают работать."""
    import sqlite3
    p = tmp_path / "old2.db"
    c = sqlite3.connect(str(p))
    c.execute("CREATE TABLE replacements (id INTEGER PRIMARY KEY AUTOINCREMENT, "
              "name TEXT, requested_by TEXT, requested_chat TEXT, requested_at TEXT, "
              "fulfilled_at TEXT, finished_at TEXT, result TEXT, updated_at TEXT)")
    c.commit()
    c.close()
    with db.connect(p) as c:
        tk = db.new_ticket()
        db.request_replacement(c, "vk-1", requested_chat="1", now="T1", ticket=tk)
        assert db.latest_requests(c)["vk-1"]["ticket"] == tk
