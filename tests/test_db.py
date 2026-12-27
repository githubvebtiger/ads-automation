"""Тесты слоя БД — на временной SQLite-базе (без сети, без побочных эффектов)."""

import sqlite3

import pytest

from core import db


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


# --- один логин — один аккаунт (защита от дублей при выдаче) -------------------

def test_login_index_owners_ignores_plus_case_and_self(conn):
    db.upsert_account(conn, acc("A", vk_login="+5519"), now="T1")
    db.upsert_account(conn, acc("B", vk_login="Mail@X.ru"), now="T1")
    idx = db.LoginIndex(conn)
    assert idx.owners("5519") == ["A"]                         # без «+» — тот же логин
    assert idx.owners("+5519", exclude_name="A") == []         # сам себе не конфликт
    assert idx.owners("mail@x.RU") == ["B"]                    # регистр почты не важен
    assert idx.owners("") == []


def test_queue_replacement_refuses_login_of_another_account(conn):
    db.queue_replacement(conn, "1.1.1 A", "+5519", "p", now="T1")
    with pytest.raises(db.LoginTakenError) as e:
        db.queue_replacement(conn, "1.7.1 B", "5519", "p", now="T2")
    assert e.value.owners == ["1.1.1 A"]
    assert db.get_account(conn, "1.7.1 B") is None             # строку не создали


def test_fulfill_refuses_login_of_another_account(conn):
    db.queue_replacement(conn, "A", "+5519", "p", now="T1")
    db.upsert_account(conn, acc("B", vk_login="+old"), now="T1")
    db.request_replacement(conn, "B", now="T1")
    with pytest.raises(db.LoginTakenError):
        db.fulfill_request(conn, "B", "+5519", "p", now="T2")
    got = db.get_account(conn, "B")
    assert got["vk_login"] == "+old" and got["request"] == "requested"   # ничего не поменяли


def test_reissue_same_login_to_same_account_is_allowed(conn):
    db.queue_replacement(conn, "A", "+5519", "p", now="T1")
    assert db.queue_replacement(conn, "A", "+5519", "p2", now="T2") is True


def test_freed_login_can_be_issued_again(conn):
    """После замены у старого аккаунта креды перезаписаны — его прежний логин свободен."""
    db.queue_replacement(conn, "A", "+5519", "p", now="T1")
    db.queue_replacement(conn, "A", "+7777", "p", now="T2")   # A получил новый аккаунт
    assert db.queue_replacement(conn, "B", "+5519", "p", now="T3") is True


def test_duplicate_logins_lists_shared(conn):
    db.upsert_account(conn, acc("A", vk_login="+5519"), now="T1")
    db.upsert_account(conn, acc("B", vk_login="5519"), now="T1")   # старый дубль в данных
    db.upsert_account(conn, acc("C", vk_login="+7777"), now="T1")
    assert db.duplicate_logins(conn) == {"5519": ["A", "B"]}


def test_draft_on_pending_request_does_not_block_issue(conn):
    """Черновик выдающего в пендинг-заявке — не выданный аккаунт: выдаче не мешает."""
    db.upsert_account(conn, acc("B", vk_login="+old"), now="T1")
    db.request_replacement(conn, "B")
    db.save_draft(conn, "B", "+5519", "p")                   # ошибочно вписали не в ту строку
    assert db.queue_replacement(conn, "A", "+5519", "p", now="T2") is True
    assert db.duplicate_logins(conn) == {}                    # и сверка не считает это дублем


def test_deleted_account_does_not_hold_login(conn):
    db.queue_replacement(conn, "A", "+5519", "p", now="T1")
    db.set_status(conn, "A", "deleted", "T2")                 # профиль снят, строка осталась
    assert db.queue_replacement(conn, "B", "+5519", "p", now="T3") is True


def test_deleted_account_being_readded_holds_login(conn):
    """Удалённый аккаунт добавляют заново (action=create) — до пересоздания профиля его
    логин уже занят: второму аккаунту тот же логин выдать нельзя."""
    db.upsert_account(conn, acc("A", vk_login="+5519"), now="T1")
    conn.execute("UPDATE accounts SET status='deleted', action='create' WHERE name='A'")
    assert db.LoginIndex(conn).new_duplicate_owners("B", "+5519") == ["A"]


def test_is_removed():
    assert db.is_removed({"status": "deleted", "action": None}) is True
    assert db.is_removed({"status": " Deleted ", "action": ""}) is True
    assert db.is_removed({"status": "deleted", "action": "create"}) is False   # восстанавливают
    assert db.is_removed({"status": "logged_in", "action": None}) is False


def test_existing_duplicate_row_can_still_be_updated(conn):
    """Старый дубль в данных (A и B держат один логин) не должен «замораживать» строки:
    перевыдать тот же логин A можно — новый дубль от этого не появляется."""
    db.upsert_account(conn, acc("A", vk_login="+5519"), now="T1")
    db.upsert_account(conn, acc("B", vk_login="+5519"), now="T1")
    assert db.LoginIndex(conn).new_duplicate_owners("A", "5519") == []
    assert db.queue_replacement(conn, "A", "+5519", "p2", now="T2") is True
    assert db.LoginIndex(conn).new_duplicate_owners("C", "+5519") == ["A", "B"]   # а новому — нельзя


def test_fulfill_typo_name_reports_not_found_not_taken(conn):
    db.queue_replacement(conn, "A", "+5519", "p", now="T1")
    assert db.fulfill_request(conn, "нет-такой-заявки", "+5519", "p", now="T2") == 0


def test_same_phone_in_other_format_is_a_duplicate(conn):
    db.queue_replacement(conn, "A", "+79990000000", "p", now="T1")
    with pytest.raises(db.LoginTakenError):
        db.queue_replacement(conn, "B", "+7 999 000-00-00", "p", now="T2")


def test_login_index_batch_blocks_second_new_row_with_same_login(conn):
    idx = db.LoginIndex(conn)
    assert idx.new_duplicate_owners("A", "+5519") == []
    idx.record("A", "+5519")                                    # первую записали
    assert idx.new_duplicate_owners("B", "5519") == ["A"]       # вторая в той же пачке — дубль


def test_names_are_compared_exactly_as_stored(conn):
    """«A » и «A» — разные строки в базе: запись под другим написанием имени создала бы
    вторую строку с тем же логином, поэтому это дубль. А под тем же именем — нет."""
    db.upsert_account(conn, acc("1.1.1 A ", vk_login="+5519"), now="T1")   # старое имя с пробелом
    idx = db.LoginIndex(conn)
    assert idx.new_duplicate_owners("1.1.1 A ", "+5519") == []
    assert idx.new_duplicate_owners("1.1.1 A", "+5519") == ["1.1.1 A "]


def test_batch_recreating_deleted_row_blocks_second_row_with_same_login(conn):
    """Удалённую строку заводят заново (action=create) — в снимке она сразу держит логин,
    и вторая строка с тем же логином в той же пачке получает отказ."""
    db.upsert_account(conn, acc("A", vk_login="+5519"), now="T1")
    db.set_status(conn, "A", "deleted", "T1")
    skipped = []
    n = db.upsert_accounts_checked(conn, [acc("A", vk_login="+5519", action="create"),
                                          acc("C", vk_login="5519", action="create")],
                                   now="T2", skipped=skipped)
    assert n == 1 and skipped == [("C", ["A"])]


def test_batch_issue_with_shared_index_blocks_repeat(conn):
    db.lock_writes(conn)
    idx = db.LoginIndex(conn)
    db.queue_replacement(conn, "A", "+5519", "p", now="T1", idx=idx)
    with pytest.raises(db.LoginTakenError):
        db.queue_replacement(conn, "B", "5519", "p", now="T1", idx=idx)


def test_status_requested_row_without_request_column_does_not_hold(conn):
    """Строка из импорта со status='requested' (без колонки request) — тоже «ждёт
    выдачи», как и в остальном коде: выдачу её старого логина не блокирует."""
    db.upsert_account(conn, acc("A", vk_login="+5519"), now="T1")
    db.set_status(conn, "A", "requested", "T1")
    assert db.queue_replacement(conn, "B", "+5519", "p", now="T2") is True


class _Gone:
    """Снимок антика для тестов: осколки — перечисленные имена."""
    def __init__(self, *names):
        self.names = set(names)
    def is_orphan(self, row):
        return row["name"] in self.names


def test_orphan_row_does_not_hold_login(conn):
    """Профиль строки удалён в антике (осколок) — логин она не держит: выдаче живому
    аккаунту не мешает и в дубли не попадает."""
    db.queue_replacement(conn, "1.7.1 A", "+5519", "p", now="T1")
    idx = db.LoginIndex(conn, _Gone("1.7.1 A"))
    assert idx.owners("5519") == []
    assert db.queue_replacement(conn, "1.3.1 B", "5519", "p", now="T2", idx=idx) is True
    assert db.duplicate_logins(conn, _Gone("1.7.1 A")) == {}
    assert db.duplicate_logins(conn) == {"5519": ["1.3.1 B", "1.7.1 A"]}   # без антика — дубль


def test_sheet_delete_of_duplicate_row_is_not_blocked(conn):
    """Лишнюю копию с занятым логином можно снять через таблицу (action=delete)."""
    db.queue_replacement(conn, "1.3.1 B", "+5519", "p", now="T1")
    db.upsert_account(conn, acc("1.7.1 A", vk_login="+7777"), now="T1")
    skipped = []
    n = db.upsert_accounts_checked(conn, [acc("1.7.1 A", vk_login="+5519", action="delete")],
                                   now="T2", skipped=skipped)
    assert n == 1 and skipped == []
    assert db.get_account(conn, "1.7.1 A")["action"] == "delete"


def test_sheet_delete_row_releases_its_old_login_in_batch(conn):
    """Строка уходит на удаление со сменой логина: её старый логин в той же пачке свободен."""
    db.queue_replacement(conn, "X", "+1111", "p", now="T1")
    skipped = []
    n = db.upsert_accounts_checked(conn, [acc("X", vk_login="+2222", action="delete"),
                                          acc("Y", vk_login="+1111", action="create")],
                                   now="T2", skipped=skipped)
    assert n == 2 and skipped == []



# --- куки принадлежат логину (cookies_login) -----------------------------------

_CK = '[{"name": "remixsid", "value": "s"}]'


def _with_ck(conn, name, login="+5519", ck_login=None):
    db.upsert_account(conn, acc(name, vk_login=login), now="T1")
    db.set_cookies(conn, name, _CK, now="T1", login=ck_login)


def test_cookies_remember_whose_login():
    import sqlite3
    c = sqlite3.connect(":memory:"); c.row_factory = sqlite3.Row; db.init(c)
    _with_ck(c, "A")                                    # логин не указан — логин строки
    assert db.get_account(c, "A")["cookies_login"] == "+5519"
    db.set_cookies(c, "A", _CK, login="+7 000")         # из файла куков
    assert db.get_account(c, "A")["cookies_login"] == "+7 000"
    db.set_cookies(c, "A", None)
    a = db.get_account(c, "A")
    assert a["cookies"] is None and a["cookies_login"] is None


def test_request_hides_old_account_cookies_without_deleting(conn):
    """Заявка на замену: куки заменяемого аккаунта в новый профиль не идут (значок
    «вход по кукам» пропадает), но не удаляются — отмена заявки их возвращает."""
    _with_ck(conn, "A")
    assert db.cookies_usable(db.get_account(conn, "A")) is True
    db.request_replacement(conn, "A", now="T2")
    a = db.get_account(conn, "A")
    assert a["old_login"] == "+5519" and a["cookies"] == _CK
    assert db.cookies_usable(a) is False
    db.cancel_request(conn, "A", now="T3")              # ошибочная заявка
    assert db.cookies_usable(db.get_account(conn, "A")) is True


def test_old_cookies_not_used_after_new_login_issued(conn):
    _with_ck(conn, "A")
    db.request_replacement(conn, "A", now="T2")
    assert db.fulfill_request(conn, "A", "+7000", "p", now="T3") == 1
    assert db.cookies_usable(db.get_account(conn, "A")) is False   # куки от +5519


def test_cookies_of_new_login_loaded_before_issue_are_used(conn):
    """Выдающий вписал новый логин, загрузил под него куки и выдал — куки нового
    аккаунта идут в профиль (телефон в любом написании)."""
    _with_ck(conn, "A")
    db.request_replacement(conn, "A", now="T2")
    db.save_draft(conn, "A", "+7 000", "p")
    db.set_cookies(conn, "A", _CK, login="7000")
    assert db.cookies_usable(db.get_account(conn, "A")) is True     # заявка, но куки нового
    db.fulfill_request(conn, "A", "+7000", "p", now="T3")
    assert db.cookies_usable(db.get_account(conn, "A")) is True


def test_draft_typo_does_not_lose_cookies(conn):
    """Опечатка в черновике не стирает куки: исправили логин — куки снова подходят."""
    _with_ck(conn, "A")
    db.request_replacement(conn, "A", now="T2")
    db.save_draft(conn, "A", "+7000", "p")
    db.set_cookies(conn, "A", _CK, login="+7000")
    db.save_draft(conn, "A", "+700", "p")
    assert db.cookies_usable(db.get_account(conn, "A")) is False
    db.save_draft(conn, "A", "+7000", "p")
    assert db.cookies_usable(db.get_account(conn, "A")) is True


def test_repeat_request_keeps_old_login_and_draft_cookies(conn):
    _with_ck(conn, "A")
    db.request_replacement(conn, "A", now="T2")
    db.save_draft(conn, "A", "+7000", "p")
    db.set_cookies(conn, "A", _CK, login="+7000")
    db.request_replacement(conn, "A", now="T3")         # перезапросили ждущую строку
    a = db.get_account(conn, "A")
    assert a["old_login"] == "+5519" and db.cookies_usable(a) is True


def test_fresh_request_cookies_need_a_login(conn):
    """Строки не было — старого логина нет. Куки по имени аккаунта (без логина) — чьи,
    неизвестно (могли выгрузить из старого профиля): не подкладываем. Куки под логин из
    файла — подходят, когда этот логин выдан."""
    db.request_replacement(conn, "N", now="T1")
    assert db.get_account(conn, "N")["old_login"] == ""
    db.set_cookies(conn, "N", _CK)
    assert db.cookies_usable(db.get_account(conn, "N")) is False
    db.set_cookies(conn, "N", _CK, login="+7000")
    db.fulfill_request(conn, "N", "+7000", "p", now="T2")
    assert db.cookies_usable(db.get_account(conn, "N")) is True


def test_request_from_before_old_login_column(conn):
    """Заявка подана до обновления (old_login неизвестен): куки по имени — владелец
    неизвестен; куки под логин — по совпадению, и после выдачи другого логина не идут."""
    _with_ck(conn, "A")
    db.request_replacement(conn, "A", now="T2")
    conn.execute("UPDATE accounts SET old_login=NULL WHERE name='A'")
    db.set_cookies(conn, "A", _CK)                                    # по имени
    assert db.get_account(conn, "A")["cookies_login"] == db.UNKNOWN_COOKIES_LOGIN
    db.set_cookies(conn, "A", _CK, login="+5519")                     # под старый логин
    db.fulfill_request(conn, "A", "+7000", "p", now="T3")
    assert db.cookies_usable(db.get_account(conn, "A")) is False


def test_migration_trusts_only_cookies_loaded_after_last_request(tmp_path):
    """Миграция: куки, загруженные ПОСЛЕ последней заявки, — текущего логина; ДО неё
    (или без записи в журнале) — от заменяемого аккаунта или неизвестно чьи."""
    import sqlite3
    p = tmp_path / "old.db"
    c = sqlite3.connect(str(p))
    c.execute("CREATE TABLE accounts (name TEXT PRIMARY KEY, vk_login TEXT, cookies TEXT, "
              "status TEXT, updated_at TEXT)")
    c.execute("CREATE TABLE account_log (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, "
              "ts TEXT, kind TEXT, detail TEXT)")
    for n in ("new", "stale", "cancelled", "nolog", "issued", "batch_old"):
        c.execute("INSERT INTO accounts VALUES (?, '+7000', ?, 'logged_in', 'T')", (n, _CK))
    c.execute("INSERT INTO accounts VALUES ('pending', '+7000', ?, 'requested', 'T')", (_CK,))
    c.executemany("INSERT INTO account_log(name, ts, kind, detail) VALUES (?,?,?,?)", [
        ("new", "2026-10-01T10:00:00+00:00", "fulfilled", "креды выданы"),
        ("new", "2026-10-01T11:00:00+00:00", "cookies", "импорт куков (5 шт) — x"),
        ("stale", "2026-09-01T10:00:00+00:00", "cookies", "импорт куков (5 шт) — x"),
        ("stale", "2026-10-01T10:00:00+00:00", "request", ""),
        ("stale", "2026-10-01T12:00:00+00:00", "fulfilled", "креды выданы"),
        # обычный порядок: заявка → куки нового аккаунта → выдача в ту же минуту
        ("issued", "2026-10-01T10:00:00+00:00", "request", ""),
        ("issued", "2026-10-01T12:00:10+00:00", "cookies", "импорт куков (5 шт) — x"),
        ("issued", "2026-10-01T12:00:40+00:00", "fulfilled", "креды выданы"),
        # пакетная замена без заявки: куки пролежали неделю — от прежнего аккаунта
        ("batch_old", "2026-09-20T10:00:00+00:00", "cookies", "импорт куков (5 шт) — x"),
        ("batch_old", "2026-10-01T12:00:00+00:00", "fulfilled", "пакетная замена"),
        ("cancelled", "2026-10-01T10:00:00+00:00", "request", ""),
        ("cancelled", "2026-10-01T10:05:00+00:00", "cancelled", ""),
        ("cancelled", "2026-10-01T11:00:00+00:00", "cookies", "загружены куки (5 шт) — x"),
        ("pending", "2026-10-01T11:00:00+00:00", "cookies", "загружены куки (5 шт) — x"),
    ])
    c.commit(); c.close()
    with db.connect(p) as c:
        assert db.cookies_usable(db.get_account(c, "new")) is True       # после выдачи
        assert db.cookies_usable(db.get_account(c, "stale")) is False    # до заявки
        assert db.cookies_usable(db.get_account(c, "issued")) is True    # под выдачу
        assert db.cookies_usable(db.get_account(c, "batch_old")) is False
        assert db.cookies_usable(db.get_account(c, "cancelled")) is True # загружены после отмены
        assert db.cookies_usable(db.get_account(c, "nolog")) is False    # неизвестно чьи
        assert db.get_account(c, "pending")["cookies_login"] == db.UNKNOWN_COOKIES_LOGIN
    with db.connect(p) as c:                                              # повторный запуск
        assert db.cookies_usable(db.get_account(c, "new")) is True



def test_migration_distrusts_cookies_before_cancel_and_rows_without_login(tmp_path):
    """Куки по имени в заявку → черновик нового логина → отмена: в строке остался новый
    логин, а куки — старого аккаунта. Миграция не должна приписать их новому логину.
    Строка без логина — владелец «неизвестен», и миграция больше не запускается."""
    import sqlite3
    p = tmp_path / "old.db"
    c = sqlite3.connect(str(p))
    c.execute("CREATE TABLE accounts (name TEXT PRIMARY KEY, vk_login TEXT, cookies TEXT, "
              "status TEXT, updated_at TEXT)")
    c.execute("CREATE TABLE account_log (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, "
              "ts TEXT, kind TEXT, detail TEXT)")
    c.execute("INSERT INTO accounts VALUES ('A', '+7000', ?, 'cancelled', 'T')", (_CK,))
    c.execute("INSERT INTO accounts VALUES ('B', NULL, ?, 'cancelled', 'T')", (_CK,))
    c.executemany("INSERT INTO account_log(name, ts, kind, detail) VALUES (?,?,?,?)", [
        ("A", "2026-10-01T10:00:00+00:00", "request", ""),
        ("A", "2026-10-01T10:10:00+00:00", "cookies", "загружены куки (5 шт) — x"),
        ("A", "2026-10-01T10:20:00+00:00", "cancelled", ""),
        ("B", "2026-10-01T10:10:00+00:00", "cookies", "загружены куки (5 шт) — x"),
    ])
    c.commit(); c.close()
    with db.connect(p) as c:
        assert db.cookies_usable(db.get_account(c, "A")) is False
        assert db.get_account(c, "B")["cookies_login"] == db.UNKNOWN_COOKIES_LOGIN
        assert db.get_setting(c, "migration_cookies_owner_v2") == "1"



def test_migration_v2_revisits_rows_marked_unknown_by_v1(conn):
    """Первая версия миграции пометила «неизвестен» и куки, загруженные под выдачу.
    v2 пересматривает такие строки по новому правилу."""
    db.upsert_account(conn, acc("A", vk_login="+7000"), now="T1")
    conn.execute("UPDATE accounts SET cookies=?, cookies_login=?, status='logged_in' "
                 "WHERE name='A'", (_CK, db.UNKNOWN_COOKIES_LOGIN))
    conn.executemany("INSERT INTO account_log(name, ts, kind, detail) VALUES (?,?,?,?)", [
        ("A", "2026-10-01T10:00:00+00:00", "request", ""),
        ("A", "2026-10-01T12:00:10+00:00", "cookies", "импорт куков (5 шт) — x"),
        ("A", "2026-10-01T12:00:40+00:00", "fulfilled", "креды выданы"),
    ])
    conn.execute("DELETE FROM settings WHERE key='migration_cookies_owner_v2'")
    db.init(conn)
    assert db.cookies_usable(db.get_account(conn, "A")) is True



def _migrate_one(conn, events, login="+7000"):
    db.upsert_account(conn, acc("M", vk_login=login), now="T1")
    conn.execute("UPDATE accounts SET cookies=?, cookies_login=NULL, status='logged_in' "
                 "WHERE name='M'", (_CK,))
    conn.executemany("INSERT INTO account_log(name, ts, kind, detail) VALUES ('M',?,?,?)", events)
    conn.execute("DELETE FROM settings WHERE key='migration_cookies_owner_v2'")
    db.init(conn)
    return db.get_account(conn, "M")["cookies_login"]


def test_migration_distrusts_cookies_when_login_issued_twice_after(conn):
    owner = _migrate_one(conn, [
        ("2026-10-01T10:00:00+00:00", "cookies", "импорт куков (5 шт) — x"),
        ("2026-10-01T10:30:00+00:00", "fulfilled", "креды выданы"),
        ("2026-10-01T11:00:00+00:00", "fulfilled", "пакетная замена"),
    ])
    assert owner == db.UNKNOWN_COOKIES_LOGIN


def test_migration_survives_mixed_timestamp_formats(conn):
    owner = _migrate_one(conn, [
        ("2026-10-01T10:00:00", "cookies", "импорт куков (5 шт) — x"),          # без зоны
        ("2026-10-01T10:30:00+00:00", "fulfilled", "креды выданы"),
    ])
    assert owner == db.UNKNOWN_COOKIES_LOGIN                  # не падаем, не доверяем


def test_migration_unlink_does_not_reset_trust(conn):
    owner = _migrate_one(conn, [
        ("2026-10-01T10:00:00+00:00", "request", ""),
        ("2026-10-01T12:00:00+00:00", "cookies", "импорт куков (5 шт) — x"),
        ("2026-10-01T12:01:00+00:00", "fulfilled", "креды выданы"),
        ("2026-10-02T09:00:00+00:00", "unlinked", "снят с доски заявок"),
    ])
    assert owner == "+7000"


def _ask(c, names, ticket, at):
    for i, n in enumerate(names):
        db.request_replacement(c, n, "u", "5", now=at, ticket=ticket, pos=i)


def test_queues_go_strictly_by_request(conn):
    """Раньше подали заявку — раньше вся она и обрабатывается, внутри — как вписали.
    Когда выдали и когда последний раз меняли строку, на порядок не влияет."""
    _ask(conn, ["10.1.1 А", "2.1.1 Б", "1.1.1 В"], "t1", "2026-12-01T10:00:00+00:00")
    _ask(conn, ["1.2.1 Г", "2.2.1 Д"], "t2", "2026-12-01T11:00:00+00:00")
    want = ["10.1.1 А", "2.1.1 Б", "1.1.1 В", "1.2.1 Г", "2.2.1 Д"]
    for i, n in enumerate(["2.2.1 Д", "1.1.1 В", "1.2.1 Г", "10.1.1 А", "2.1.1 Б"]):
        db.fulfill_request(conn, n, f"7900000000{i}", "p", now=f"2026-12-02T1{i}:00:00+00:00")
    db.queue_replacement(conn, "0.0.1 Без заявки", "79000000009", "p", now="2026-12-03T10:00:00+00:00")
    assert [a["name"] for a in db.pending_actions(conn)] == want + ["0.0.1 Без заявки"]
    for n in reversed(want + ["0.0.1 Без заявки"]):
        db.clear_action(conn, n)
        db.set_status(conn, n, "created")
    assert [a["name"] for a in db.accounts_needing_login(conn)] == want + ["0.0.1 Без заявки"]


def test_request_keeps_its_place_when_one_row_is_asked_again(conn):
    """Имя из старой заявки попросили заново — оно уходит в новую, старая не сдвигается."""
    _ask(conn, ["а", "б"], "t1", "2026-12-01T10:00:00+00:00")
    _ask(conn, ["в"], "t2", "2026-12-01T11:00:00+00:00")
    _ask(conn, ["а"], "t3", "2026-12-01T12:00:00+00:00")
    rows = [{"name": n} for n in ("нет в журнале", "а", "в", "б")]
    assert [a["name"] for a in db.by_request(conn, rows)] == ["б", "в", "а", "нет в журнале"]


def test_cleared_draft_stays_cleared(conn):
    db.request_replacement(conn, "x", "u", "5")
    db.save_draft(conn, "x", "79990000000", "p")
    db.save_draft(conn, "x", "", "")                      # пустое поле само по себе не стирает
    assert db.get_account(conn, "x")["vk_password"] == "p"
    db.save_draft(conn, "x", "", "", clear=True)
    assert not db.get_account(conn, "x")["vk_login"] and not db.get_account(conn, "x")["vk_password"]


def test_clearing_a_draft_keeps_the_live_account_creds(conn):
    """Стёрли старые данные, а заявку отменили — пароль рабочего аккаунта не пропал."""
    db.upsert_account(conn, {"name": "x", "vk_login": "79990000000", "vk_password": "live"})
    db.request_replacement(conn, "x", "u", "5")
    assert db.save_draft(conn, "x", "", "", clear=True) == 0
    db.cancel_request(conn, "x")
    assert db.get_account(conn, "x")["vk_password"] == "live"
