"""Папки антика в разделе Telegram: связь профилей с файлами сайта, перенос, загрузка."""

import json

import pytest
from fastapi.testclient import TestClient

from core import db
from tg import tg_folders, tg_store
from core import undetectable
from panel import webapp
from tests.test_tg import GOOD_JSON

FOLDER = "[Нокс] ТГ 1"


def prof(pid, name, folder=FOLDER, status="Available"):
    return {"id": pid, "name": name, "cloud_group": folder, "cloud_id": "c" + pid, "status": status}


@pytest.fixture
def site(tmp_path, monkeypatch):
    """Сайт с временной базой и антиком-заглушкой: (клиент, профили антика)."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(tg_store, "STORAGE", tmp_path / "storage_tg")
    monkeypatch.setattr(undetectable, "MOVE_VERIFY_PAUSE", 0)
    monkeypatch.setattr(webapp, "_list_last", None)
    monkeypatch.setattr(webapp, "_list_job", None)
    monkeypatch.setattr(webapp, "LIST_REUSE", 0.0)
    monkeypatch.setattr(webapp, "LIST_STALE", 0.0)
    monkeypatch.setattr(webapp, "_folder_moves", {})
    profiles = [prof("p1", "1.2.1 Анна"), prof("p2", "1.2.2  Борис"), prof("p3", "9.9.9 Чужой", "VK 1")]
    monkeypatch.setattr(undetectable, "list_profiles", lambda timeout=None: [dict(p) for p in profiles])
    monkeypatch.setattr(undetectable, "list_group_names", lambda: ["Пустая"])

    def update(pid, cfg):
        next(p for p in profiles if p["id"] == pid)["cloud_group"] = cfg["group"]
    monkeypatch.setattr(undetectable, "update_profile", update)
    webapp.app.dependency_overrides[webapp.current_user] = lambda: {
        "chat_id": 1, "username": "a", "name": "A", "role": "admin"}
    yield TestClient(webapp.app), profiles
    webapp.app.dependency_overrides.pop(webapp.current_user, None)


def add(owner, name, number=2):
    with db.connect() as c:
        g = db.tg_find_group(c, number, owner)
        gid = g["id"] if g else db.tg_add_group(c, number, owner)
        st, er = tg_store.save_client_files(owner, number, name, {"session": b"S", "json": GOOD_JSON})
        return db.tg_upsert_client(c, gid, name, st, er)


def items(http, folder=FOLDER):
    r = http.get("/api/tg/antik/profiles", params={"folder": folder})
    assert r.status_code == 200, r.text
    return {i["pid"]: i for i in r.json()["items"]}


def test_folder_hint_does_not_catch_other_words():
    assert all(tg_folders.looks_tg(n) for n in ("ТГ 1", "[Нокс] tg", "Telegram Альва", "Телеграм",
                                                      "ТГ1", "Рилликс_тг_2", "[Нокс] ТГ-3"))
    assert not any(tg_folders.looks_tg(n) for n in ("[Гоблин] Демвос 1", "Отгрузка", "Стгарт", ""))


def shown(http):
    return {i["name"] for i in http.get("/api/tg/antik/folders").json()["items"] if i["shown"]}


def test_tg_folders_appear_by_name_and_can_be_corrected_by_hand(site):
    http, profiles = site
    assert shown(http) == {FOLDER}                               # сама, по «ТГ» в названии
    http.post("/api/tg/antik/folders", json={"add": ["VK 1"], "remove": [FOLDER]})
    assert shown(http) == {"VK 1"}                               # убранная сама не возвращается
    http.post("/api/tg/antik/folders", json={"add": [FOLDER], "remove": ["VK 1"]})
    assert shown(http) == {FOLDER}
    profiles[0]["cloud_group"] = profiles[1]["cloud_group"] = "ТГ 2"
    assert shown(http) == {"ТГ 2"}                               # переименовали в антике


def test_forgotten_folder_comes_back_with_the_same_name(site):
    http, _ = site
    http.post("/api/tg/antik/folders", json={"remove": [FOLDER]})
    http.post("/api/tg/antik/folders", json={"forget": [FOLDER]})
    assert shown(http) == {FOLDER}


def test_marked_folders_are_kept_and_a_vanished_one_stays_visible(site):
    http, profiles = site
    assert http.post("/api/tg/antik/folders", json={"add": [FOLDER, "Старая"]}).status_code == 200
    d = http.get("/api/tg/antik/folders").json()
    got = {i["name"]: (i["count"], i["shown"]) for i in d["items"]}
    assert d["ok"] and got == {FOLDER: (2, True), "VK 1": (1, False), "Старая": (0, True)}
    http.post("/api/tg/antik/folders", json={"remove": ["Старая"]})
    assert "Старая" not in [i["name"] for i in http.get("/api/tg/antik/folders").json()["items"]]


def test_silent_antik_is_not_an_empty_folder(site, monkeypatch):
    http, profiles = site
    http.post("/api/tg/antik/folders", json={"add": ["VK 1"]})
    profiles.clear()                      # антик ещё грузится: отвечает пустым списком
    d = http.get("/api/tg/antik/folders").json()
    assert d["ok"] is False and d["items"][0]["count"] is None
    assert http.get("/api/tg/antik/profiles", params={"folder": FOLDER}).status_code == 503


def test_profile_gets_the_account_with_the_same_name(site):
    http, _ = site
    cid = add("рилликс", "1.2.2 Борис")            # в антике в имени два пробела
    got = items(http)
    assert set(got) == {"p1", "p2"}
    assert got["p2"]["id"] == cid and got["p2"]["status"] == "ready"
    assert got["p1"]["id"] == "p:p1" and got["p1"]["status"] == "none" and not got["p1"]["error"]


def test_same_name_at_two_employees_is_not_guessed(site):
    http, _ = site
    add("рилликс", "1.2.1 Анна")
    add("мартин", "1.2.1 Анна")
    assert items(http)["p1"]["status"] == "none" and "мартин, рилликс" in items(http)["p1"]["error"]
    mine = add("нокс", "1.2.1 Анна")
    assert items(http)["p1"]["id"] == mine         # папка этого сотрудника — его и аккаунт


def test_twin_profiles_in_a_folder_get_no_account(site):
    http, profiles = site
    add("рилликс", "1.2.1 Анна")
    profiles.append(prof("p4", "1.2.1 анна"))
    got = items(http)
    assert got["p1"]["status"] == got["p4"]["status"] == "none" and "несколько профилей" in got["p1"]["error"]


def test_move_shows_at_once_and_opens_the_new_folder(site):
    http, profiles = site
    r = http.post("/api/tg/antik/move", json={"ids": ["p1", "нет"], "folder": " ТГ  новая ", "new": True}).json()
    assert r["moved"] == 1 and r["gone"] == 1 and r["failed"] == [] and r["folder"] == "ТГ новая"
    assert profiles[0]["cloud_group"] == "ТГ новая"
    assert set(items(http, "ТГ новая")) == {"p1"} and set(items(http)) == {"p2"}
    assert shown(http) == {FOLDER, "ТГ новая"}
    http.post("/api/tg/antik/move", json={"ids": ["p2"], "folder": "VK 1"})
    assert "VK 1" in shown(http)                                 # иначе аккаунт пропал бы из раздела


def test_new_folder_never_merges_into_an_existing_one(site):
    http, profiles = site
    for name in ("vk 1", "Пустая"):
        assert http.post("/api/tg/antik/move", json={"ids": ["p1"], "folder": name, "new": True}).status_code == 409
    assert profiles[0]["cloud_group"] == FOLDER


def test_locked_and_twin_profiles_stay_where_they_are(site, monkeypatch):
    http, profiles = site
    monkeypatch.setattr(undetectable, "unlock_profile", lambda pid: pytest.fail("замок снимать нельзя"))
    profiles[0]["status"] = "Locked"
    profiles.append(prof("p4", "1.2.2 борис", "VK 1"))
    r = http.post("/api/tg/antik/move", json={"ids": ["p1", "p2"], "folder": "VK 1"}).json()
    assert r["moved"] == 0 and {f["name"]: f["reason"] for f in r["failed"]} == {
        "1.2.1 Анна": "locked", "1.2.2  Борис": "dups"}
    with db.connect() as c:
        assert tg_folders.shown(c) == []


def test_profile_known_to_vk_moves_with_its_record(site):
    http, profiles = site
    with db.connect() as c:
        db.request_replacement(c, "1.2.2 Борис", "М", "7", reason="ban_hook", ticket="t")
    assert items(http)["p2"]["vk"] and not items(http)["p1"]["vk"]
    r = http.post("/api/tg/antik/move", json={"ids": ["p2"], "folder": "VK 1"}).json()
    assert r["moved"] == 1 and set(items(http, "VK 1")) == {"p2", "p3"}
    with db.connect() as c:
        assert db.get_account(c, "1.2.2 Борис")["folder"] == "VK 1"


def up(http, *files, owner="рилликс", folder=FOLDER):
    return http.post("/api/tg/antik/upload", data={"folder": folder, "owner": owner},
                     files=[("files", f) for f in files])


def test_upload_from_a_folder_makes_the_group_itself(site):
    http, _ = site
    r = up(http, ("1.2.1 Анна.session", b"S"), ("1.2.1 Анна.json", GOOD_JSON),
           ("9.9.9 Чужой.session", b"S"), ("a.txt", b"x")).json()
    assert r["saved"] == 1 and len(r["errors"]) == 2
    got = items(http)["p1"]
    assert got["status"] == "ready" and got["group_owner"] == "рилликс"
    # замена файлов — у того же сотрудника, кого бы ни выбрали сейчас
    assert up(http, ("1.2.1 Анна.session", b"S2"), owner="мартин").json()["saved"] == 1
    with db.connect() as c:
        assert [(g["number"], g["owner"], g["clients"]) for g in db.tg_groups(c)] == [(2, "рилликс", 1)]


def test_failed_upload_leaves_no_empty_group(site):
    http, _ = site
    r = up(http, ("1.2.1 Анна.session", b"")).json()
    assert r["saved"] == 0 and r["errors"]
    with db.connect() as c:
        assert db.tg_groups(c) == []


def assign(http, ids, owner):
    return http.post("/api/tg/clients/assign", json={"ids": ids, "owner": owner})


def test_account_goes_to_another_employee_with_its_files(site):
    http, _ = site
    cid, other = add("рилликс", "1.2.1 Анна"), add("рилликс", "1.2.2 Борис")
    r = assign(http, [cid], "@Мартин").json()
    assert r["moved"] == ["1.2.1 Анна"] and r["errors"] == []
    with db.connect() as c:
        got = db.tg_get_client(c, cid)
        assert got["group_owner"] == "мартин" and got["group_number"] == 2
        assert db.tg_get_client(c, other)["group_owner"] == "рилликс"
    assert tg_store.session_file("мартин", 2, "1.2.1 Анна").read_bytes() == b"S"
    assert not tg_store.session_file("рилликс", 2, "1.2.1 Анна").exists()
    assert assign(http, [cid], "мартин").json()["same"] == 1


def test_assign_never_overwrites_and_respects_a_running_job(site):
    http, _ = site
    cid, busy = add("рилликс", "1.2.1 Анна"), add("рилликс", "1.3.1 Вера", 3)
    add("мартин", "1.2.1 анна")
    with db.connect() as c:
        db.tg_job_create(c, "check", [(busy, "1.3.1 Вера")], by="1")
    r = assign(http, [cid, busy], "мартин").json()
    assert r["moved"] == [] and len(r["errors"]) == 2
    with db.connect() as c:
        assert db.tg_get_client(c, cid)["group_owner"] == "рилликс"
        assert db.tg_find_group(c, 3, "мартин") is None
    assert tg_store.session_file("рилликс", 2, "1.2.1 Анна").exists()
    assert assign(http, [cid], "").status_code == 400


def test_files_stay_put_when_the_base_fails(site, monkeypatch):
    http, _ = site
    cid = add("рилликс", "1.2.1 Анна")

    def boom(*a):
        raise RuntimeError("база")
    monkeypatch.setattr(db, "tg_move_client", boom)
    with pytest.raises(RuntimeError):
        assign(http, [cid], "мартин")
    assert tg_store.session_file("рилликс", 2, "1.2.1 Анна").exists()


def test_owner_with_groups_is_offered_even_without_a_folder(site):
    http, _ = site
    add("рилликс", "1.2.1 Анна")
    with db.connect() as c:
        db.set_role(c, "77", "user")
        db.set_nick(c, "77", "Мартин")
    got = {i["owner"]: i for i in http.get("/api/tg/owners").json()["items"]}
    assert got["рилликс"]["bound"] is False and got["мартин"]["bound"] is True


def test_employee_has_no_access(site):
    http, _ = site
    webapp.app.dependency_overrides[webapp.current_user] = lambda: {
        "chat_id": 2, "username": "u", "name": "U", "role": "user"}
    assert http.get("/api/tg/antik/folders").status_code == 403
    assert http.get("/api/tg/antik/profiles").status_code == 403
    assert http.post("/api/tg/antik/move", json={"ids": ["p1"], "folder": "x"}).status_code == 403
    assert assign(http, [1], "x").status_code == 403


def test_damaged_setting_is_an_empty_list(site):
    with db.connect() as c:
        db.set_setting(c, tg_folders.SETTING, "{плохо")
        assert tg_folders.shown(c) == []
        db.set_setting(c, tg_folders.SETTING, json.dumps([1]))
        assert tg_folders.shown(c) == []
        db.set_setting(c, tg_folders.SETTING, json.dumps({"add": "x", "hide": [2]}))
        assert tg_folders.shown(c, ["ТГ 1"]) == ["ТГ 1"]
