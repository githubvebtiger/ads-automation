"""«Взять имя из антика»: профиль переименовали в антике — то же имя в панели."""
import pytest

from profiles import antik_names
from core import db
from profiles import manual_hold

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


# --- лишние пробелы и слитный номер правятся сами ----------------------------------------

class _Antik:
    """Антик, который переименовывает: ignore — отвечает «успешно», но имя не меняет."""

    def __init__(self, monkeypatch, profiles, ignore=(), locked=()):
        from core import undetectable as u
        self.profiles, self.sent = profiles, []

        def update(pid, cfg):
            assert list(cfg) == ["name"]                     # больше ничего в профиле не трогаем
            self.sent.append(pid)
            if pid in locked:
                raise u.UndetectableError("Profile is locked")
            if pid not in ignore and "*" not in ignore:
                next(p for p in profiles if p["id"] == pid)["name"] = cfg["name"]
        monkeypatch.setattr(u, "list_profiles", lambda **k: [dict(p) for p in profiles])
        monkeypatch.setattr(u, "update_profile", update)
        monkeypatch.setattr(u, "MOVE_VERIFY_PAUSE", 0)

    def names(self):
        return {p["id"]: p["name"] for p in self.profiles}


def test_tidy_fixes_names_in_antik_and_panel(conn, monkeypatch):
    a = _Antik(monkeypatch, [
        _p("P1", "7.5.2Игорь Владимирович"), _p("P2", "2.2.1  Иван  Петров"), _p("P3", "1.1.1 Олег"),
        {**_p("P4", "1.1.2  Открыт"), "status": "Started"}, {**_p("P5", "1.1.3Замок"), "status": "Locked"},
        _p("P6", "Заметки  команды"), _p("P7", "3.1.1  Дубль"), _p("P8", "3.1.1 Дубль", "другая"),
        _p("P9", "4.1.1  Бронь")])
    manual_hold.hold("4.1.1 Бронь", 5)
    _row(conn, "2.2.1  Иван  Петров", pid="P2")
    conn.commit()
    r = antik_names.tidy()
    assert a.names() == {"P1": "7.5.2 Игорь Владимирович", "P2": "2.2.1 Иван Петров", "P3": "1.1.1 Олег",
                         "P4": "1.1.2  Открыт", "P5": "1.1.3Замок", "P6": "Заметки  команды",
                         "P7": "3.1.1  Дубль", "P8": "3.1.1 Дубль", "P9": "4.1.1  Бронь"}
    assert a.sent == ["P1", "P2"] and len(r["antik"]) == 2
    assert r["panel"] == [["2.2.1  Иван  Петров", "2.2.1 Иван Петров"]]
    got = db.get_account(conn, "2.2.1 Иван Петров")
    assert got["profile_id"] == "P2" and "раньше" in db.account_log(conn, got["name"])[0]["detail"]
    assert antik_names.tidy() == {"antik": [], "panel": []} and a.sent == ["P1", "P2"]


def test_tidy_stops_when_antik_only_says_ok(conn, monkeypatch):
    a = _Antik(monkeypatch, [_p(f"P{i}", f"1.1.{i}  Имя") for i in range(1, 9)], ignore="*")
    assert antik_names.tidy()["antik"] == [] and len(a.sent) == antik_names.TIDY_PROBES


def test_tidy_stops_when_antik_starts_failing_midway(conn, monkeypatch):
    """С прода: облако антика стало отвечать 502, а правка имён шла до конца списка."""
    a = _Antik(monkeypatch, [_p(f"P{i}", f"1.1.{i}  Имя") for i in range(1, 10)],
               locked=[f"P{i}" for i in range(3, 10)])
    assert [n for _o, n in antik_names.tidy()["antik"]] == ["1.1.1 Имя", "1.1.2 Имя"]
    assert a.sent == ["P1", "P2", "P3", "P4", "P5"]


def test_tidy_goes_on_past_one_refusal_and_keeps_the_limit(conn, monkeypatch):
    a = _Antik(monkeypatch, [_p(f"P{i}", f"1.1.{i}  Имя") for i in range(1, 9)], locked=("P1", "P4"))
    assert [n for _o, n in antik_names.tidy(limit=5)["antik"]] == ["1.1.2 Имя", "1.1.3 Имя", "1.1.5 Имя"]
    assert a.sent == ["P1", "P2", "P3", "P4", "P5"]


def test_tidy_leaves_busy_waiting_and_twin_records(conn, monkeypatch):
    _Antik(monkeypatch, [_p("X", "9.9.9 Имя")])
    _row(conn, "1.1.1  Ждёт", status="requested", request="requested")
    _row(conn, "1.1.2  Входит", status="created", pid="A")
    _row(conn, "1.1.3  Замена", action="replace", pid="B")
    _row(conn, "1.1.4  Два", pid="C")
    _row(conn, "1.1.4 Два", pid="D")                          # живой двойник: решает человек
    _row(conn, "1.1.5  Пустой двойник", pid="E")
    conn.execute("INSERT INTO accounts(name, status) VALUES('1.1.5 Пустой двойник', 'cancelled')")
    conn.commit()
    assert antik_names.tidy()["panel"] == [["1.1.5  Пустой двойник", "1.1.5 Пустой двойник"]]
    assert db.get_account(conn, "1.1.5 Пустой двойник")["profile_id"] == "E"
    assert len(db.list_accounts(conn)) == 6


def test_tidy_survives_silent_antik_and_can_be_switched_off(conn, monkeypatch):
    from core import undetectable as u

    def down(**k):
        raise u.UndetectableError("нет связи")
    monkeypatch.setattr(u, "list_profiles", down)
    _row(conn, "2.2.1  Иван", pid="P2")
    conn.commit()
    monkeypatch.setattr(antik_names, "TIDY", False)
    assert antik_names.tidy() == {"antik": [], "panel": []}
    monkeypatch.setattr(antik_names, "TIDY", True)
    assert antik_names.tidy() == {"antik": [], "panel": [["2.2.1  Иван", "2.2.1 Иван"]]}


def test_new_records_are_created_with_a_clean_name(conn):
    _row(conn, "2.2.1  Иван", pid="P2")
    assert db.known_names(conn, ["2.2.1Иван", "7.5.2Игорь", "7.5.3  Пётр"]) == {
        "2.2.1Иван": "2.2.1  Иван", "7.5.2Игорь": "7.5.2 Игорь", "7.5.3  Пётр": "7.5.3 Пётр"}
    db.upsert_accounts_checked(conn, [{"name": "2.2.1Иван", "vk_login": "+5", "vk_password": "x"},
                                      {"name": "7.5.2Игорь", "vk_login": "+6", "vk_password": "x"}])
    assert {a["name"] for a in db.list_accounts(conn)} == {"2.2.1  Иван", "7.5.2 Игорь"}


def test_known_orphans_and_duplicates_are_not_reported_again_after_tidy(conn, monkeypatch):
    """Имя исправили — для сверок это та же запись, а не новая находка (2026-12)."""
    from service import bot
    from core import undetectable as u
    live = [_p(f"L{i}", f"1.1.{i} Жив") for i in range(1, 11)]
    monkeypatch.setattr(u, "list_profiles", lambda **k: [dict(p) for p in live])
    for i in range(1, 11):
        _row(conn, f"1.1.{i} Жив", pid=f"L{i}")
    _row(conn, "2.2.2  Нет", pid="GONE")
    live.append(_p("D1", "3.3.1 Дубль"))
    live.append(_p("D2", "3.3.2 Дубль"))
    _row(conn, "3.3.1  Дубль", pid="D1", vk_login="+500")
    _row(conn, "3.3.2 Дубль", pid="D2", vk_login="+500")
    conn.commit()
    assert bot._orphan_scan()[1] == {"2.2.2  Нет"} and bot._dup_scan()[1]
    assert len(antik_names.tidy()["panel"]) == 2
    assert bot._orphan_scan() == ({"2.2.2 Нет"}, set())
    dups, new = bot._dup_scan()
    assert list(dups.values()) == [["3.3.1 Дубль", "3.3.2 Дубль"]] and new == {}
