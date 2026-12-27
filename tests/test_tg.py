"""Телеграм-модуль: учёт групп/клиентов в БД и файлы на диске.

Хранилище подменяем на временную папку — тесты не должны трогать боевое.
"""

import importlib
import json
import sqlite3

import pytest

from core import db
from tg import tg_store


# Конфиг, с которым аккаунт считается готовым (правила — в tg_config).
GOOD_CONFIG = {"app_id": 2040, "app_hash": "0123456789abcdef", "device": "PC",
               "app_version": "5.0 x64", "sdk": "Windows 10", "lang_pack": "en",
               "system_lang_pack": "en-US", "proxy_attach": "10.0.0.1:8000:login:secret"}
GOOD_JSON = json.dumps(GOOD_CONFIG).encode()


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    db.init(c)
    yield c
    c.close()


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setattr(tg_store, "STORAGE", tmp_path / "storage_tg")
    return tg_store.STORAGE


# --- разбор наименования ------------------------------------------------------

def test_parse_name_takes_group_from_second_number():
    assert tg_store.parse_name("1.2.3 Имя клиента") == ("1.2.3 Имя клиента", 2)


def test_parse_name_rejects_bad_format():
    for bad in ("1.2 Имя", "1.A.3 Имя", "1.2.3", "", "просто текст"):
        with pytest.raises(tg_store.TgStoreError):
            tg_store.parse_name(bad)


def test_safe_part_keeps_a_normal_name():
    assert tg_store.safe_part("  1.2.3 Имя клиента.  ") == "1.2.3 Имя клиента"


def test_safe_part_rejects_dangerous_characters():
    for bad in ('Имя/x', "Имя\\x", "Имя:x", "Имя*", 'Имя"', "Имя|x", "Имя?"):
        with pytest.raises(tg_store.TgStoreError):
            tg_store.safe_part(bad)


def test_safe_part_rejects_traversal():
    for bad in ("..", ".", "  ", "///"):
        with pytest.raises(tg_store.TgStoreError):
            tg_store.safe_part(bad)


def test_client_path_stays_inside_storage(storage):
    """Имя с «..» не должно вывести запись за пределы хранилища."""
    with pytest.raises(tg_store.TgStoreError):
        tg_store.client_dir("рилликс", 2, "../../etc")


# --- группы в БД --------------------------------------------------------------

def test_group_number_unique_per_employee(conn):
    db.tg_add_group(conn, 2, "рилликс")
    with pytest.raises(ValueError):
        db.tg_add_group(conn, 2, "рилликс")


def test_same_number_allowed_for_different_employees(conn):
    a = db.tg_add_group(conn, 2, "рилликс")
    b = db.tg_add_group(conn, 2, "эссенс")
    assert a != b


def test_group_can_exist_without_employee(conn):
    gid = db.tg_add_group(conn, 3)
    assert db.tg_get_group(conn, gid)["owner"] is None


def test_assign_rejects_taken_number(conn):
    db.tg_add_group(conn, 2, "эссенс")
    gid = db.tg_add_group(conn, 2, "рилликс")
    with pytest.raises(ValueError):
        db.tg_assign_group(conn, gid, "эссенс")


def test_assign_moves_group_to_new_owner(conn):
    gid = db.tg_add_group(conn, 2, "рилликс")
    assert db.tg_assign_group(conn, gid, "эссенс")["owner"] == "эссенс"


def test_delete_group_removes_its_clients(conn):
    gid = db.tg_add_group(conn, 2, "рилликс")
    db.tg_upsert_client(conn, gid, "1.2.3 Иван")
    db.tg_delete_group(conn, gid)
    assert db.tg_clients(conn, gid) == []


def test_my_groups_are_filtered_by_employee(conn):
    db.tg_add_group(conn, 2, "рилликс")
    db.tg_add_group(conn, 4, "эссенс")
    assert [g["number"] for g in db.tg_groups(conn, "рилликс")] == [2]


def test_group_counts_problem_accounts(conn):
    """В списке групп видно, сколько аккаунтов требуют внимания: файлы не в порядке
    или проверка сессии не прошла. Живые и ещё не проверенные проблемой не считаются."""
    gid = db.tg_add_group(conn, 2, "рилликс")
    db.tg_upsert_client(conn, gid, "1.2.1 Жив", "ready", "")
    db.tg_upsert_client(conn, gid, "1.2.2 Новый", "ready", "")
    db.tg_upsert_client(conn, gid, "1.2.3 Мёртв", "ready", "")
    db.tg_upsert_client(conn, gid, "1.2.4 Сеть", "ready", "")
    db.tg_upsert_client(conn, gid, "1.2.5 Файлы", "error", "не хватает файлов: json")
    ids = {c["name"]: c["id"] for c in db.tg_clients(conn, gid)}
    db.tg_set_check(conn, ids["1.2.1 Жив"], "alive")
    db.tg_set_check(conn, ids["1.2.3 Мёртв"], "dead", "сессия отозвана")
    db.tg_set_check(conn, ids["1.2.4 Сеть"], "network", "прокси не ответил")
    g = db.tg_groups(conn)[0]
    assert (g["clients"], g["problems"]) == (5, 3)


# --- файлы --------------------------------------------------------------------

def test_save_files_makes_client_ready(storage):
    status, error = tg_store.save_client_files(
        "рилликс", 2, "1.2.3 Иван", {"session": b"S", "json": GOOD_JSON})
    assert (status, error) == ("ready", "")
    assert tg_store.session_file("рилликс", 2, "1.2.3 Иван").read_bytes() == b"S"


def test_missing_json_marks_error(storage):
    status, error = tg_store.save_client_files("рилликс", 2, "1.2.3 Иван", {"session": b"S"})
    assert status == "error" and "json" in error


def test_empty_file_rejected(storage):
    with pytest.raises(tg_store.TgStoreError):
        tg_store.save_client_files("рилликс", 2, "1.2.3 Иван", {"session": b""})


def test_oversized_file_rejected(storage):
    big = b"x" * (tg_store.MAX_FILE_BYTES + 1)
    with pytest.raises(tg_store.TgStoreError):
        tg_store.save_client_files("рилликс", 2, "1.2.3 Иван", {"session": big})


def test_no_part_files_left_behind(storage):
    tg_store.save_client_files("рилликс", 2, "1.2.3 Иван", {"session": b"S", "json": GOOD_JSON})
    left = [p.name for p in tg_store.client_dir("рилликс", 2, "1.2.3 Иван").iterdir()]
    assert sorted(left) == ["1.2.3 Иван.json", "1.2.3 Иван.session"]


def test_move_group_carries_the_files(storage):
    tg_store.save_client_files("рилликс", 2, "1.2.3 Иван", {"session": b"S", "json": GOOD_JSON})
    tg_store.move_group("рилликс", "эссенс", 2)
    assert tg_store.session_file("эссенс", 2, "1.2.3 Иван").is_file()
    assert not tg_store.group_dir("рилликс", 2).exists()


def test_move_group_refuses_when_target_folder_exists(storage):
    tg_store.ensure_group("рилликс", 2)
    tg_store.ensure_group("эссенс", 2)
    with pytest.raises(tg_store.TgStoreError):
        tg_store.move_group("рилликс", "эссенс", 2)


def test_move_group_without_old_folder_just_creates(storage):
    tg_store.move_group(None, "эссенс", 5)
    assert tg_store.group_dir("эссенс", 5).is_dir()


def test_delete_group_moves_to_trash_not_oblivion(storage):
    """Сессия это доступ к аккаунту — удаление не должно быть безвозвратным."""
    tg_store.save_client_files("рилликс", 2, "1.2.3 Иван", {"session": b"S", "json": GOOD_JSON})
    tg_store.delete_group("рилликс", 2)
    assert not tg_store.group_dir("рилликс", 2).exists()
    trash = list((tg_store.STORAGE / "_deleted").rglob("*.session"))
    assert trash and trash[0].read_bytes() == b"S"


def test_second_delete_does_not_clobber_the_first(storage):
    for blob in (b"first", b"second"):
        tg_store.save_client_files("рилликс", 2, "1.2.3 Иван", {"session": blob, "json": GOOD_JSON})
        tg_store.delete_client("рилликс", 2, "1.2.3 Иван")
    kept = sorted(p.read_bytes() for p in (tg_store.STORAGE / "_deleted").rglob("*.session"))
    assert kept == [b"first", b"second"]


def test_scan_group_reports_what_is_on_disk(storage):
    tg_store.save_client_files("рилликс", 2, "1.2.3 Иван", {"session": b"S", "json": GOOD_JSON})
    tg_store.save_client_files("рилликс", 2, "1.2.4 Пётр", {"session": b"S"})
    scan = {c["name"]: c["status"] for c in tg_store.scan_group("рилликс", 2)}
    assert scan == {"1.2.3 Иван": "ready", "1.2.4 Пётр": "error"}


# --- эндпоинты -----------------------------------------------------------------
# Отдельный клиент: тут важны права и разбор загрузки, а не файлы сами по себе.

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient          # noqa: E402

from service import bot                                          # noqa: E402
from core import undetectable                                 # noqa: E402
from panel import webapp                                       # noqa: E402
from panel import webauth                                      # noqa: E402

TOKEN = "123456:TEST_TOKEN_abcDEF"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(tg_store, "STORAGE", tmp_path / "storage_tg")
    for env in ("TELEGRAM_ADMINS", "TELEGRAM_ISSUERS", "TELEGRAM_USERS"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setattr(bot, "ADMINS_FILE", tmp_path / "noadm.txt")
    monkeypatch.setattr(bot, "ISSUERS_FILE", tmp_path / "noiss.txt")
    monkeypatch.setattr(bot, "USERS_FILE", tmp_path / "nousr.txt")
    monkeypatch.setattr(webapp, "_bot_token", lambda: TOKEN)
    with db.connect() as c:
        db.set_role(c, "999", "admin")
        db.set_role(c, "55", "user")
        db.set_role(c, "77", "user")
    return TestClient(webapp.app, base_url="https://testserver")


def _hdr(chat):
    return {"X-Telegram-Init-Data": webauth.build_init_data(TOKEN, {"id": chat})}


def _files(*names):
    """Пары для загрузки. В .json кладём годный конфиг: сайт проверяет его содержимое."""
    return [("files", (n, GOOD_JSON if n.endswith(".json") else b"BODY",
                       "application/octet-stream")) for n in names]


def test_employee_cannot_manage_groups(client):
    assert client.get("/api/tg/groups", headers=_hdr(55)).status_code == 403
    assert client.post("/api/tg/groups", json={"number": 2},
                       headers=_hdr(55)).status_code == 403


def test_admin_creates_group_and_assigns(client):
    r = client.post("/api/tg/groups", json={"number": 2, "owner": "рилликс"}, headers=_hdr(999))
    assert r.status_code == 200
    assert tg_store.group_dir("рилликс", 2).is_dir()      # папка появилась сразу


def test_group_without_employee_has_no_folder(client):
    client.post("/api/tg/groups", json={"number": 7}, headers=_hdr(999))
    assert not (tg_store.STORAGE / "Сотрудник None").exists()


def test_upload_needs_an_employee(client):
    gid = client.post("/api/tg/groups", json={"number": 2},
                      headers=_hdr(999)).json()["id"]
    r = client.post("/api/tg/upload", data={"group_id": gid},
                    files=_files("1.2.3 Иван.session"), headers=_hdr(999))
    assert r.status_code == 400 and "сотрудник" in r.json()["detail"].lower()


def test_upload_pairs_files_by_name(client):
    gid = client.post("/api/tg/groups", json={"number": 2, "owner": "рилликс"},
                      headers=_hdr(999)).json()["id"]
    r = client.post("/api/tg/upload", data={"group_id": gid},
                    files=_files("1.2.3 Иван.session", "1.2.3 Иван.json"),
                    headers=_hdr(999))
    assert r.json() == {"ok": True, "saved": 1, "errors": []}
    items = client.get(f"/api/tg/clients?group_id={gid}", headers=_hdr(999)).json()["items"]
    assert [(i["name"], i["status"]) for i in items] == [("1.2.3 Иван", "ready")]


def test_upload_rejects_wrong_group_and_bad_names(client):
    """Файл чужой группы не должен молча уехать не тому сотруднику."""
    gid = client.post("/api/tg/groups", json={"number": 2, "owner": "рилликс"},
                      headers=_hdr(999)).json()["id"]
    r = client.post("/api/tg/upload", data={"group_id": gid},
                    files=_files("1.9.1 Чужой.session", "мусор.session", "1.2.4 Пётр.txt"),
                    headers=_hdr(999)).json()
    assert r["saved"] == 0 and len(r["errors"]) == 3
    assert any("группа 9" in e for e in r["errors"])


def test_upload_without_json_marks_problem(client):
    gid = client.post("/api/tg/groups", json={"number": 2, "owner": "рилликс"},
                      headers=_hdr(999)).json()["id"]
    r = client.post("/api/tg/upload", data={"group_id": gid},
                    files=_files("1.2.3 Иван.session"), headers=_hdr(999)).json()
    assert r["saved"] == 1 and any("json" in e for e in r["errors"])


def test_employee_sees_only_own_accounts(client):
    a = client.post("/api/tg/groups", json={"number": 2, "owner": "рилликс"},
                    headers=_hdr(999)).json()["id"]
    b = client.post("/api/tg/groups", json={"number": 3, "owner": "эссенс"},
                    headers=_hdr(999)).json()["id"]
    for gid, name in ((a, "1.2.3 Мой"), (b, "1.3.1 Чужой")):
        client.post("/api/tg/upload", data={"group_id": gid},
                    files=_files(f"{name}.session", f"{name}.json"), headers=_hdr(999))
    with db.connect() as c:
        db.set_nick(c, "55", "рилликс")          # ник сотрудника — как в панели
    mine = client.get("/api/tg/my", headers=_hdr(55)).json()["groups"]
    assert [g["number"] for g in mine] == [2]
    assert [c["name"] for c in mine[0]["items"]] == ["1.2.3 Мой"]


def test_code_endpoint_calls_the_script_and_returns_the_code(client, monkeypatch):
    """Эндпоинт связывает аккаунт со скриптом: путь к сессии он обязан собрать сам."""
    from tg import tg_code
    gid = client.post("/api/tg/groups", json={"number": 2, "owner": "рилликс", "title": "Рилликс"},
                      headers=_hdr(999)).json()["id"]
    client.post("/api/tg/upload", data={"group_id": gid},
                files=_files("1.2.3 Иван.session", "1.2.3 Иван.json"), headers=_hdr(999))
    cid = client.get(f"/api/tg/clients?group_id={gid}",
                     headers=_hdr(999)).json()["items"][0]["id"]
    seen = {}

    def fake(session, json_path=None, **kw):
        seen["session"] = str(session)
        return "01234"

    monkeypatch.setattr(tg_code, "request_code", fake)
    r = client.post(f"/api/tg/code/{cid}", headers=_hdr(999))
    assert r.json() == {"ok": True, "code": "01234"}
    assert seen["session"].endswith("1.2.3 Иван.session")
    assert "Группа 2 - Рилликс" in seen["session"]


def test_code_failure_is_shown_as_text(client, monkeypatch):
    from tg import tg_code
    gid = client.post("/api/tg/groups", json={"number": 2, "owner": "рилликс"},
                      headers=_hdr(999)).json()["id"]
    client.post("/api/tg/upload", data={"group_id": gid},
                files=_files("1.2.3 Иван.session", "1.2.3 Иван.json"), headers=_hdr(999))
    cid = client.get(f"/api/tg/clients?group_id={gid}",
                     headers=_hdr(999)).json()["items"][0]["id"]

    def boom(*a, **k):
        raise tg_code.CodeError("сессия отозвана")

    monkeypatch.setattr(tg_code, "request_code", boom)
    r = client.post(f"/api/tg/code/{cid}", headers=_hdr(999))
    assert r.status_code == 400 and r.json()["detail"] == "сессия отозвана"


def test_code_request_is_logged_without_the_code(client, monkeypatch):
    """Кто и когда брал код — разбирать придётся; сам код одноразовый и не хранится."""
    from tg import tg_code
    gid = client.post("/api/tg/groups", json={"number": 2, "owner": "рилликс"},
                      headers=_hdr(999)).json()["id"]
    client.post("/api/tg/upload", data={"group_id": gid},
                files=_files("1.2.3 Иван.session", "1.2.3 Иван.json"), headers=_hdr(999))
    cid = client.get(f"/api/tg/clients?group_id={gid}",
                     headers=_hdr(999)).json()["items"][0]["id"]
    monkeypatch.setattr(tg_code, "request_code", lambda *a, **k: "98765")
    client.post(f"/api/tg/code/{cid}", headers=_hdr(999))
    with db.connect() as c:
        events = [dict(r) for r in db.account_log(c, "1.2.3 Иван")]
    assert any(e["kind"] == "tg_code" for e in events)
    assert all("98765" not in (e["detail"] or "") for e in events)


def test_employee_cannot_ask_code_for_foreign_account(client, monkeypatch):
    from tg import tg_code
    monkeypatch.setattr(tg_code, "request_code", lambda *a, **k: "01234")
    gid = client.post("/api/tg/groups", json={"number": 3, "owner": "эссенс"},
                      headers=_hdr(999)).json()["id"]
    client.post("/api/tg/upload", data={"group_id": gid},
                files=_files("1.3.1 Чужой.session", "1.3.1 Чужой.json"), headers=_hdr(999))
    cid = client.get(f"/api/tg/clients?group_id={gid}",
                     headers=_hdr(999)).json()["items"][0]["id"]
    with db.connect() as c:
        db.set_nick(c, "55", "рилликс")          # чужой ник
        db.set_nick(c, "77", "эссенс")           # владелец пачки
    assert client.post(f"/api/tg/code/{cid}", headers=_hdr(55)).status_code == 403
    assert client.post(f"/api/tg/code/{cid}", headers=_hdr(77)).status_code == 200


def test_assign_to_busy_number_leaves_db_untouched(client):
    """При отказе БД не должна разойтись с диском."""
    client.post("/api/tg/groups", json={"number": 2, "owner": "эссенс"}, headers=_hdr(999))
    gid = client.post("/api/tg/groups", json={"number": 2, "owner": "рилликс"},
                      headers=_hdr(999)).json()["id"]
    r = client.post(f"/api/tg/groups/{gid}/assign", json={"owner": "эссенс"}, headers=_hdr(999))
    assert r.status_code == 400
    with db.connect() as c:
        assert db.tg_get_group(c, gid)["owner"] == "рилликс"
    assert tg_store.group_dir("рилликс", 2).is_dir()


def test_delete_group_clears_db_and_disk(client):
    gid = client.post("/api/tg/groups", json={"number": 2, "owner": "рилликс"},
                      headers=_hdr(999)).json()["id"]
    client.post("/api/tg/upload", data={"group_id": gid},
                files=_files("1.2.3 Иван.session", "1.2.3 Иван.json"), headers=_hdr(999))
    assert client.delete(f"/api/tg/groups/{gid}", headers=_hdr(999)).status_code == 200
    assert not tg_store.group_dir("рилликс", 2).exists()
    with db.connect() as c:
        assert db.tg_groups(c) == []


# --- названия пачек -------------------------------------------------------------

def test_folder_name_keeps_the_number(storage):
    assert tg_store.group_folder_name(4) == "Группа 4"
    assert tg_store.group_folder_name(4, "Рилликс") == "Группа 4 - Рилликс"


def test_folder_name_rejects_slashes_in_title(storage):
    """Название идёт в имя папки — разделители пути туда пускать нельзя."""
    with pytest.raises(tg_store.TgStoreError):
        tg_store.group_folder_name(4, "Рилликс/../..")


def test_files_land_in_the_named_folder(storage):
    tg_store.save_client_files("рилликс", 4, "1.4.1 Иван", {"session": b"S", "json": GOOD_JSON},
                               "Рилликс")
    assert tg_store.session_file("рилликс", 4, "1.4.1 Иван", "Рилликс").is_file()
    assert not tg_store.group_dir("рилликс", 4).exists()      # безымянной папки не появилось


def test_rename_moves_the_folder_with_its_files(storage):
    tg_store.save_client_files("рилликс", 4, "1.4.1 Иван", {"session": b"S", "json": GOOD_JSON})
    tg_store.rename_group("рилликс", 4, "", "Рилликс")
    assert tg_store.session_file("рилликс", 4, "1.4.1 Иван", "Рилликс").read_bytes() == b"S"
    assert not tg_store.group_dir("рилликс", 4).exists()


def test_rename_refuses_when_target_exists(storage):
    tg_store.ensure_group("рилликс", 4)
    tg_store.ensure_group("рилликс", 4, "Рилликс")
    with pytest.raises(tg_store.TgStoreError):
        tg_store.rename_group("рилликс", 4, "", "Рилликс")


def test_rename_without_folder_is_harmless(storage):
    tg_store.rename_group(None, 4, "", "Рилликс")        # группа ничья — папки нет
    tg_store.rename_group("рилликс", 4, "", "Рилликс")        # папку ещё не заводили


def test_title_survives_in_db(conn):
    gid = db.tg_add_group(conn, 4, "рилликс", "Рилликс")
    assert db.tg_get_group(conn, gid)["title"] == "Рилликс"
    db.tg_set_title(conn, gid, "")
    assert db.tg_get_group(conn, gid)["title"] is None    # пустое = названия нет


def test_title_is_optional(conn):
    gid = db.tg_add_group(conn, 4, "рилликс")
    assert db.tg_get_group(conn, gid)["title"] is None


def test_old_database_gets_the_title_column(tmp_path):
    """Тестовая копия уже создана без названия — миграция должна её добить."""
    import sqlite3
    path = tmp_path / "old.db"
    old = sqlite3.connect(str(path))
    old.execute("CREATE TABLE tg_groups (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "number INTEGER, chat_id TEXT, created_at TEXT)")
    old.commit()
    old.close()
    with db.connect(path) as c:
        gid = db.tg_add_group(c, 4, "55", "Рилликс")
        assert db.tg_get_group(c, gid)["title"] == "Рилликс"


def test_rename_endpoint_moves_folder_and_record(client):
    gid = client.post("/api/tg/groups", json={"number": 4, "owner": "рилликс"},
                      headers=_hdr(999)).json()["id"]
    client.post("/api/tg/upload", data={"group_id": gid},
                files=_files("1.4.1 Иван.session", "1.4.1 Иван.json"), headers=_hdr(999))
    r = client.post(f"/api/tg/groups/{gid}/title", json={"title": "Рилликс"},
                    headers=_hdr(999))
    assert r.status_code == 200
    assert tg_store.session_file("рилликс", 4, "1.4.1 Иван", "Рилликс").is_file()
    groups = client.get("/api/tg/groups", headers=_hdr(999)).json()["items"]
    assert groups[0]["title"] == "Рилликс"


def test_rename_failure_leaves_the_record_alone(client, monkeypatch):
    """Если папку переименовать не вышло, база не должна врать про диск."""
    gid = client.post("/api/tg/groups", json={"number": 4, "owner": "рилликс", "title": "Старое"},
                      headers=_hdr(999)).json()["id"]

    def boom(*a, **k):
        raise tg_store.TgStoreError("папка занята")

    monkeypatch.setattr(tg_store, "rename_group", boom)
    r = client.post(f"/api/tg/groups/{gid}/title", json={"title": "Новое"}, headers=_hdr(999))
    assert r.status_code == 400
    with db.connect() as c:
        assert db.tg_get_group(c, gid)["title"] == "Старое"


def test_upload_still_checks_the_number_with_a_title(client):
    """Название — только для людей: аккаунты по-прежнему сверяются по номеру."""
    gid = client.post("/api/tg/groups", json={"number": 4, "owner": "рилликс", "title": "Рилликс"},
                      headers=_hdr(999)).json()["id"]
    r = client.post("/api/tg/upload", data={"group_id": gid},
                    files=_files("1.9.1 Чужой.session"), headers=_hdr(999)).json()
    assert r["saved"] == 0 and any("группа 9" in e for e in r["errors"])


def test_owners_come_from_folder_names(client, monkeypatch):
    """Ники берутся из НАЗВАНИЙ ПАПОК: «Рилликс 2 пачка» → «Рилликс».

    Роли для этого не годятся — на проде их почти нет, и список был бы пуст."""
    monkeypatch.setattr(undetectable, "list_profiles",
                        lambda **k: [{"name": "1.2.3 Иван", "folder": "Рилликс 2 пачка"}])
    items = client.get("/api/tg/owners", headers=_hdr(999)).json()["items"]
    assert [(i["owner"], i["name"]) for i in items] == [("рилликс", "Рилликс")]


def test_owners_work_without_undetectable(client, monkeypatch):
    """Антик недоступен — берём папки, записанные в нашей базе."""
    def boom():
        raise RuntimeError("нет связи")

    monkeypatch.setattr(undetectable, "list_profiles", boom)
    with db.connect() as c:
        db.upsert_account(c, {"name": "1.2.3 Иван"})
        db.set_folder(c, "1.2.3 Иван", "Эссенс 4")
    items = client.get("/api/tg/owners", headers=_hdr(999)).json()["items"]
    assert [i["owner"] for i in items] == ["эссенс"]


def test_owners_flag_nicks_nobody_is_bound_to(client, monkeypatch):
    """Ник без привязки к человеку помечается: иначе сотрудник войдёт и не увидит
    свою пачку, а по интерфейсу это выглядело бы нормально."""
    monkeypatch.setattr(undetectable, "list_profiles",
                        lambda **k: [{"name": "x", "folder": "Рилликс 2"},
                                 {"name": "y", "folder": "Эссенс 3"}])
    with db.connect() as c:
        db.set_nick(c, "55", "рилликс")
    got = {i["owner"]: i["bound"] for i in
           client.get("/api/tg/owners", headers=_hdr(999)).json()["items"]}
    assert got == {"рилликс": True, "эссенс": False}


def test_owners_closed_to_employees(client):
    assert client.get("/api/tg/owners", headers=_hdr(55)).status_code == 403


def test_client_names_differing_only_by_case_are_one_account(client):
    """На диске Windows «Васич» и «ВасИч» — одна папка. В базе они тоже обязаны
    быть одним аккаунтом, иначе вторая загрузка молча затирает файлы первой."""
    gid = client.post("/api/tg/groups", json={"number": 1, "owner": "алва"},
                      headers=_hdr(999)).json()["id"]
    for nm in ("1.1.1 Вась Васич", "1.1.1 Вась ВасИч"):
        client.post("/api/tg/upload", data={"group_id": gid},
                    files=_files(f"{nm}.session", f"{nm}.json"), headers=_hdr(999))
    items = client.get(f"/api/tg/clients?group_id={gid}", headers=_hdr(999)).json()["items"]
    assert len(items) == 1


# --- содержимое JSON: проверка при загрузке и дописывание названий полей ---------

def _seller_json(**change):
    """Конфиг в виде «от продавца»: язык системы назван system_lang_code."""
    data = {k: v for k, v in GOOD_CONFIG.items() if k != "system_lang_pack"}
    data.update(system_lang_code="en-US", spamblock="free", username=None)
    data.update(change)
    return json.dumps({k: v for k, v in data.items() if v != "<нет>"}).encode()


def _upload(client, json_body, name="1.2.3 Иван"):
    gid = client.post("/api/tg/groups", json={"number": 2, "owner": "рилликс"},
                      headers=_hdr(999)).json()["id"]
    r = client.post("/api/tg/upload", data={"group_id": gid}, headers=_hdr(999),
                    files=[("files", (name + ".session", b"S", "application/octet-stream")),
                           ("files", (name + ".json", json_body, "application/octet-stream"))])
    item = client.get(f"/api/tg/clients?group_id={gid}", headers=_hdr(999)).json()["items"][0]
    return r.json(), item


def test_upload_writes_the_missing_field_name_into_the_json(client):
    """Тот случай, на котором падала сторонняя проверка: поле есть, но названо иначе."""
    answer, item = _upload(client, _seller_json())
    assert answer["errors"] == [] and item["status"] == "ready"
    on_disk = json.loads(tg_store.file_path(
        tg_store.client_dir("рилликс", 2, "1.2.3 Иван"), "json").read_text(encoding="utf-8"))
    assert on_disk["system_lang_pack"] == "en-US"
    assert on_disk["system_lang_code"] == "en-US" and on_disk["spamblock"] == "free"


def test_upload_flags_json_without_system_language(client, monkeypatch):
    """Языка нет ни под одним названием: не подставляем, а сразу говорим об этом."""
    from tg import tg_code
    answer, item = _upload(client, _seller_json(system_lang_code="<нет>"))
    assert item["status"] == "error" and "язык системы" in item["error"]
    assert any("язык системы" in e for e in answer["errors"])
    monkeypatch.setattr(tg_code, "request_code", lambda *a, **k: pytest.fail("скрипт не зовём"))
    r = client.post(f"/api/tg/code/{item['id']}", headers=_hdr(999))
    assert r.status_code == 400 and "язык системы" in r.json()["detail"]


def test_upload_flags_broken_json(client):
    answer, item = _upload(client, b"{oops")
    assert item["status"] == "error" and "повреждён" in item["error"]


def test_upload_flags_bad_proxy_without_showing_it(client):
    answer, item = _upload(client, _seller_json(proxy_attach="login:TOPSECRET:10.0.0.1:8000"))
    assert item["status"] == "error" and item["error"].startswith("прокси:")
    assert "TOPSECRET" not in json.dumps(answer, ensure_ascii=False) + item["error"]


def test_reupload_of_a_fixed_json_clears_the_problem(client):
    answer, item = _upload(client, _seller_json(system_lang_code="<нет>"))
    assert item["status"] == "error"
    gid = client.get("/api/tg/groups", headers=_hdr(999)).json()["items"][0]["id"]
    client.post("/api/tg/upload", data={"group_id": gid}, headers=_hdr(999),
                files=[("files", ("1.2.3 Иван.json", _seller_json(), "application/octet-stream"))])
    item = client.get(f"/api/tg/clients?group_id={gid}", headers=_hdr(999)).json()["items"][0]
    assert item["status"] == "ready" and not item["error"]


# --- сверка уже загруженных аккаунтов (ops/tg_json_audit.py) ---------------------

def _audit_module():
    import importlib.util
    import pathlib
    path = pathlib.Path(__file__).resolve().parent.parent / "ops" / "tg_json_audit.py"
    spec = importlib.util.spec_from_file_location("tg_json_audit_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _old_account(conn, gid, name, json_body):
    """Аккаунт, загруженный ДО проверки JSON: файлы на диске, в базе «ready»."""
    folder = tg_store.client_dir("рилликс", 2, name)
    folder.mkdir(parents=True, exist_ok=True)
    tg_store.file_path(folder, "session").write_bytes(b"S")
    tg_store.file_path(folder, "json").write_bytes(json_body)
    db.tg_upsert_client(conn, gid, name, "ready", "")
    return tg_store.file_path(folder, "json")


def test_audit_only_counts_until_told_to_apply(client):
    audit = _audit_module()
    with db.connect() as conn:
        gid = db.tg_add_group(conn, 2, "рилликс")
        good = _old_account(conn, gid, "1.2.1 Готов", GOOD_JSON)
        seller = _old_account(conn, gid, "1.2.2 Продавец", _seller_json())
        nolang = _old_account(conn, gid, "1.2.3 Без языка", _seller_json(system_lang_code="<нет>"))
        before = {p: p.read_bytes() for p in (good, seller, nolang)}

        res = audit.audit(conn)
        assert res["total"] == 3 and res["clean"] == 1
        assert [f for _, f in res["to_fill"]] == [["system_lang_pack"]]
        assert len(res["broken"]) == 1 and "язык системы" in res["broken"][0][1]
        assert [(w, s) for _, w, s in res["status_changes"]] == [("ready", "error")]
        assert {p: p.read_bytes() for p in before} == before          # диск не тронут
        assert {c["status"] for c in db.tg_clients(conn, gid)} == {"ready"}   # и база

        text = audit.report(res, apply=False, names=True)
        assert "Ничего не изменено" in text and "1.2.2 Продавец" in text
        # сколько аккаунтов при пересоздании получат новое устройство, а сколько нет
        assert sum(res["systems"].values()) == 3 == sum(res["apps"].values())
        assert "Windows — устройство сменится" in text and "app_id в JSON" in text
        assert "secret" not in text                                    # прокси не печатаем

        audit.audit(conn, apply=True)
        assert json.loads(seller.read_text(encoding="utf-8"))["system_lang_pack"] == "en-US"
        assert good.read_bytes() == before[good] and nolang.read_bytes() == before[nolang]
        by_name = {c["name"]: c for c in db.tg_clients(conn, gid)}
        assert by_name["1.2.2 Продавец"]["status"] == "ready"
        assert by_name["1.2.3 Без языка"]["status"] == "error"
        assert "язык системы" in by_name["1.2.3 Без языка"]["error"]

        again = audit.audit(conn)                                      # второй проход пуст
        assert again["to_fill"] == [] and again["status_changes"] == []


def test_audit_apply_reports_what_it_could_not_write_and_skips_busy(client, monkeypatch):
    from tg import tg_config
    audit = _audit_module()
    with db.connect() as conn:
        gid = db.tg_add_group(conn, 2, "рилликс")
        locked = _old_account(conn, gid, "1.2.1 Занят файл", _seller_json())
        in_job = _old_account(conn, gid, "1.2.2 В задаче", _seller_json())
        busy_id = next(c["id"] for c in db.tg_clients(conn, gid) if c["name"] == "1.2.2 В задаче")
        db.tg_job_create(conn, "check", [(busy_id, "1.2.2 В задаче")])
        before = {p: p.read_bytes() for p in (locked, in_job)}

        def boom(path):
            raise PermissionError("файл открыт сайтом")

        monkeypatch.setattr(tg_config, "fill_file", boom)
        res = audit.audit(conn, apply=True)
        assert res["to_fill"] == [] and res["busy"] == 1
        assert [name for name, _ in res["write_failed"]] == ["рилликс / группа 2 / 1.2.1 Занят файл"]
        assert {p: p.read_bytes() for p in before} == before
        text = audit.report(res, apply=True, names=False)
        assert "не удалось записать" in text and "идёт фоновая задача" in text


def test_employee_without_nick_sees_no_groups(client):
    """Пустой ник для tg_groups значил «все группы» — человек видел чужие аккаунты."""
    gid = _group_with_client(client)
    with db.connect() as c:
        db.set_role(c, "77", "user")
    assert gid and client.get("/api/tg/my", headers=_hdr(77)).json() == {"groups": []}


def _group_with_client(client):
    gid = client.post("/api/tg/groups", json={"number": 2, "owner": "ivan"}, headers=_hdr(999)).json()["id"]
    r = client.post("/api/tg/upload", data={"group_id": gid}, headers=_hdr(999),
                    files=_files("1.2.1 A.session", "1.2.1 A.json"))
    assert r.json()["saved"] == 1
    return gid


def test_group_with_accounts_keeps_its_employee(client):
    """Файлы лежат в папке сотрудника: снять его с полной группы нельзя."""
    gid = _group_with_client(client)
    r = client.post(f"/api/tg/groups/{gid}/assign", json={"owner": ""}, headers=_hdr(999))
    assert r.status_code == 409
    with db.connect() as c:
        assert db.tg_get_group(c, gid)["owner"] == "ivan"


def test_orphaned_group_returns_only_to_its_files(client):
    """Группу, с которой сотрудника успели снять раньше, можно вернуть ему, а другому —
    только после этого: файлы остались в прежней папке."""
    gid = _group_with_client(client)
    with db.connect() as c:
        db.tg_assign_group(c, gid, None)
        cid = db.tg_clients(c, gid)[0]["id"]
    assert client.post(f"/api/tg/code/{cid}", headers=_hdr(999)).status_code == 400   # а не 500
    other = client.post(f"/api/tg/groups/{gid}/assign", json={"owner": "petr"}, headers=_hdr(999))
    assert other.status_code == 400 and "прежнего сотрудника" in other.json()["detail"]
    with db.connect() as c:
        assert not db.tg_get_group(c, gid)["owner"]
    for owner in ("ivan", "petr"):
        assert client.post(f"/api/tg/groups/{gid}/assign", json={"owner": owner},
                           headers=_hdr(999)).status_code == 200
        assert tg_store.session_file(owner, 2, "1.2.1 A", "").exists()


def test_renamed_orphan_group_still_returns_to_its_files(client):
    gid = _group_with_client(client)
    with db.connect() as c:
        db.tg_assign_group(c, gid, None)
    assert client.post(f"/api/tg/groups/{gid}/title", json={"title": "Test"}, headers=_hdr(999)).status_code == 200
    assert client.post(f"/api/tg/groups/{gid}/assign", json={"owner": "ivan"}, headers=_hdr(999)).status_code == 200
    assert tg_store.session_file("ivan", 2, "1.2.1 A", "Test").exists()


def test_orphan_group_does_not_take_a_foreign_folder(client):
    """Пустая папка с тем же номером — не файлы группы; непустую чужую не занимаем."""
    gid = _group_with_client(client)
    with db.connect() as c:
        db.tg_assign_group(c, gid, None)
        free = db.tg_add_group(c, 7, None, "")
    tg_store.ensure_group("petr", 2)
    r = client.post(f"/api/tg/groups/{gid}/assign", json={"owner": "petr"}, headers=_hdr(999))
    assert r.status_code == 400 and "прежнего сотрудника" in r.json()["detail"]
    tg_store.ensure_group("petr", 7)                       # пустая осталась — не мешает
    assert client.post(f"/api/tg/groups/{free}/assign", json={"owner": "petr"}, headers=_hdr(999)).status_code == 200
    with db.connect() as c:
        db.tg_assign_group(c, free, None)
    (tg_store.group_dir("petr", 7) / "x.txt").write_text("x")
    assert client.post(f"/api/tg/groups/{free}/assign", json={"owner": "petr"}, headers=_hdr(999)).status_code == 400


def test_code_requests_do_not_use_the_common_threads(client, monkeypatch):
    """Код ждут минутами: такие запросы не должны занимать общий пул сайта."""
    import threading
    gid = _group_with_client(client)
    with db.connect() as c:
        cl = db.tg_clients(c, gid)[0]
        db.tg_upsert_client(c, gid, cl["name"], "ready", "")
    seen = []
    monkeypatch.setattr(webapp.tg_code, "request_code",
                        lambda *a, **k: seen.append(threading.current_thread().name) or "12345")
    r = client.post(f"/api/tg/code/{cl['id']}", headers=_hdr(999))
    assert r.json()["code"] == "12345" and seen[0].startswith("tg-slow")
