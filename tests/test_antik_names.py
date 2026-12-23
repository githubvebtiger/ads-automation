"""«Взять имя из антика»: профиль переименовали в антике — то же имя в панели."""
import pytest

import antik_names
import db
import manual_hold

OLD, NEW = "5.1.1 Валерий Антонович", "5.1.1 Роман Антонович"


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(manual_hold, "FILE", tmp_path / "hold.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    with db.connect() as c:
        yield c


def _row(c, name, status="logged_in", pid=None, **kw):
    db.upsert_account(c, {"name": name, "vk_login": "+1" + name, "vk_password": "p",
                          "proxy": "1.1.1.1:1:u:p", "action": kw.pop("action", ""), "sheet": "s"})
    for k, v in {"status": status, "profile_id": pid, **kw}.items():
        c.execute(f"UPDATE accounts SET {k}=? WHERE name=?", (v, name))


def _p(pid, name, group="[Гоблин] Демвос 1"):
    return {"id": pid, "name": name, "cloud_group": group}


def _why(c, profiles, name=OLD):
    got = antik_names.plan(c, profiles, [name])
    assert not got["rename"]
    return got["skipped"][0]["why"]


def test_rename_keeps_data_and_history(conn):
    _row(conn, OLD, pid="P1", vk_id="42", folder="Ф")
    db.request_replacement(conn, OLD, "Тест", "777")
    db.vk_edit_finish(conn, db.vk_edit_add(conn, "b", [(OLD, {"sex": "m"})])[0], "ok", {})
    before, log = db.get_account(conn, OLD), db.account_log(conn, OLD)
    p = [_p("P1", NEW)]
    plan = antik_names.plan(conn, p)
    assert plan["rename"] == [{"name": OLD, "new": NEW, "resumes": False}]
    assert db.get_account(conn, OLD)                             # показ ничего не меняет

    assert antik_names.take(conn, p, [(OLD, NEW)], by="Тест")["renamed"] == plan["rename"]
    after = db.get_account(conn, NEW)
    assert db.get_account(conn, OLD) is None
    skip = ("name", "updated_at", "old_pw_hash")
    assert {k: v for k, v in after.items() if k not in skip} == \
           {k: v for k, v in before.items() if k not in skip}
    assert after["old_pw_hash"] == db.pw_print(NEW, "p") != before["old_pw_hash"]
    assert db.account_log(conn, NEW)[1:] == log and OLD in db.account_log(conn, NEW)[0]["detail"]
    assert len(db.replacements_for(conn, NEW)) == 1 and not db.replacements_for(conn, OLD)
    assert NEW in db.vk_edit_latest(conn) and OLD not in db.vk_edit_latest(conn)
    assert antik_names.plan(conn, p) == {"rename": [], "skipped": [], "same": [NEW]}


def test_every_table_with_account_name_is_renamed(conn):
    """Новая таблица с именем аккаунта должна попасть и в rename_account."""
    # names — имена людей, tg_* — телеграм-клиенты: имена аккаунтов VK там не хранятся
    other = {"names", "tg_clients", "tg_job_items"}
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                         "AND name NOT LIKE 'sqlite_%'")}
    has_name = {t for t in tables if any(c[1] == "name" for c in conn.execute(f"PRAGMA table_info({t})"))}
    assert has_name - other == {"accounts", "replacements", "account_log", "vk_edits"}


def test_double_spaces(conn):
    _row(conn, "4.1.1  Иван Ильич", pid="P1")                     # лишний пробел в панели
    _row(conn, "4.1.2 Пётр Ильич", pid="P2")                      # лишний — в антике: менять нечего
    got = antik_names.plan(conn, [_p("P1", "4.1.1 Иван Ильич"), _p("P2", "4.1.2  Пётр Ильич")])
    assert [(r["name"], r["new"]) for r in got["rename"]] == [("4.1.1  Иван Ильич", "4.1.1 Иван Ильич")]
    assert got["same"] == ["4.1.2 Пётр Ильич"]
    assert antik_names.plan(conn, [_p("P1", "4.1.1 Иван Ильич")], ["4.1.1 Иван Ильич"])["rename"]


def test_profile_given_to_someone_else_is_not_taken(conn):
    _row(conn, OLD, pid="P1")
    assert "номер другой" in _why(conn, [_p("P1", "7.2.1 Роман Антонович")])
    assert "номер другой" in _why(conn, [_p("P1", "Роман Антонович")])
    _row(conn, "9.9.9 Чужой", pid="P1")
    assert "другому аккаунту" in _why(conn, [_p("P1", NEW)])


@pytest.mark.parametrize("status", ["logged_in", "deleted"])
def test_name_already_in_panel(conn, status):
    _row(conn, OLD, pid="P1")
    _row(conn, "5.1.1  роман Антонович", status)
    assert "уже есть запись" in _why(conn, [_p("P1", NEW)])


def test_two_accounts_cannot_get_one_name(conn):
    _row(conn, OLD, pid="P1")
    _row(conn, "5.1.1 Виктор Антонович", pid="P2")
    got = antik_names.plan(conn, [_p("P1", NEW), _p("P2", NEW)])
    assert not got["rename"] and len(got["skipped"]) == 2


@pytest.mark.parametrize("status,action", [("created", ""), ("fulfilled", "replace"), ("flood_control", ""),
                                           ("captcha", ""), ("paused", ""), ("logged_in", "create"),
                                           ("error: X", "replace")])
def test_account_in_work_is_left_alone(conn, status, action):
    _row(conn, OLD, status, pid="P1", action=action)
    assert "в работе" in _why(conn, [_p("P1", NEW)])


def test_pending_deletion_edit_and_hold_block(conn):
    p = [_p("P1", NEW)]
    _row(conn, OLD, "profile_conflict", pid="P1", action="delete")
    assert "удаления" in _why(conn, p)
    conn.execute("UPDATE accounts SET action='', status='logged_in'")
    manual_hold.hold(OLD)
    assert "вручную" in _why(conn, p)
    manual_hold.release()
    db.vk_edit_add(conn, "b", [(OLD, {"sex": "m"})])
    assert "правка" in _why(conn, p)


def test_without_id_matches_by_number_in_same_folder(conn):
    _row(conn, OLD, folder="[Гоблин] Демвос 1")
    good, far = _p("P1", NEW), _p("P2", "5.1.1 Роман Антонович", "[Нокс] Альва 1")
    assert antik_names.plan(conn, [good, far])["rename"][0]["new"] == NEW
    assert "не нашёлся" in _why(conn, [far])
    assert "не нашёлся" in _why(conn, [good, _p("P3", "5.1.1 Олег Антонович")])
    assert "не нашёлся" in _why(conn, [_p("P1", "5.1.1 Роман Петрович")])
    assert antik_names.plan(conn, [far]) == {"rename": [], "skipped": [], "same": []}


def test_own_name_in_antik_wins_over_stale_id(conn):
    _row(conn, OLD, pid="P1")
    assert antik_names.plan(conn, [_p("P1", NEW), _p("P2", OLD)])["same"] == [OLD]


def test_take_checks_again(conn):
    _row(conn, OLD, pid="P1")
    r = antik_names.take(conn, [_p("P1", "5.1.1 Олег Антонович")], [(OLD, NEW)])
    assert not r["renamed"] and "другое" in r["skipped"][0]["why"]
    conn.execute("UPDATE accounts SET status='created'")
    r = antik_names.take(conn, [_p("P1", NEW)], [(OLD, NEW), ("нет такого", "x")])
    assert not r["renamed"] and len(r["skipped"]) == 2 and db.get_account(conn, OLD)


TWO, ONE = "2.2.1  Иван Ильич", "2.2.1 Иван Ильич"            # два пробела и один


def _twin(c):
    _row(c, TWO, pid="P1")
    db.request_replacement(c, ONE, "Тест", "777")
    db.cancel_request(c, ONE)


def test_blank_cancelled_twin_does_not_block_rename(conn):
    _twin(conn)
    p = [_p("P1", TWO)]
    want = [{"name": TWO, "new": ONE, "resumes": False, "drops": [ONE]}]
    assert antik_names.plan(conn, p, [TWO])["rename"] == want
    assert db.get_account(conn, ONE)                              # показ ничего не удаляет
    assert antik_names.take(conn, p, [(TWO, ONE)])["renamed"] == want
    assert [(a["name"], a["profile_id"]) for a in db.list_accounts(conn)] == [(ONE, "P1")]


@pytest.mark.parametrize("field,value", [
    ("vk_login", "+1"), ("profile_id", "P9"), ("cloud_id", "C9"), ("cookies", "[]"),
    ("request", "requested"), ("action", "replace"), ("status", "failed"), ("vk_id", "7")])
def test_twin_with_anything_inside_is_kept(conn, field, value):
    _twin(conn)
    conn.execute(f"UPDATE accounts SET {field}=? WHERE name=?", (value, ONE))
    assert "уже есть запись" in _why(conn, [_p("P1", TWO)], TWO)


def test_known_names(conn):
    _twin(conn)
    ask = lambda *n: db.known_names(conn, n)  # noqa: E731
    assert ask(ONE) == {ONE: TWO}                                 # пустой дубль — не аккаунт
    assert ask("2.2.1 иван ильич", "9.9.9 Нет") == {"2.2.1 иван ильич": TWO, "9.9.9 Нет": "9.9.9 Нет"}
    conn.execute("UPDATE accounts SET vk_login='+1' WHERE name=?", (ONE,))
    assert ask(ONE, TWO) == {ONE: ONE, TWO: TWO}                  # обе живые — буква в букву
