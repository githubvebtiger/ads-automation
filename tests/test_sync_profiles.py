"""Тесты ингеста и процессора замен — на :memory:-БД и инъекциях (без сети)."""

import sqlite3

import pytest

from core import db
from profiles import sync_profiles as sp
from core import undetectable


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    db.init(c)
    yield c
    c.close()


@pytest.fixture(autouse=True)
def _antik_list(monkeypatch):
    """После удаления список антика перечитывается — по умолчанию профиля там уже нет."""
    monkeypatch.setattr(undetectable, "list_profiles", lambda timeout=None: [{"id": "ZZ", "name": "чужой"}])


def acc(name, action="", proxy="1.2.3.4:11223:u:pw", sheet="emp1", login="+1"):
    return {"name": name, "vk_login": login, "vk_password": "p",
            "proxy": proxy, "action": action, "sheet": sheet, "_row": 2}


# --- ingest -------------------------------------------------------------------

def test_ingest_upserts(conn):
    n = sp.ingest(conn, [acc("vk-1"), acc("vk-2", action="create", login="+2")], now="T1")
    assert n == 2
    assert {a["name"] for a in db.list_accounts(conn)} == {"vk-1", "vk-2"}
    assert {a["name"] for a in db.pending_actions(conn)} == {"vk-2"}


def test_ingest_skips_login_already_used_by_another_account(conn):
    """Строка таблицы с логином, который уже стоит у другого аккаунта, не пишется —
    иначе один VK-аккаунт окажется в двух строках (два профиля в одном аккаунте)."""
    sp.ingest(conn, [acc("1.1.1 A", login="+5519")], now="T1")
    skipped = []
    n = sp.ingest(conn, [acc("1.7.1 B", login="5519"), acc("1.1.1 A", login="+5519")],
                  now="T2", skipped=skipped)
    assert n == 1                                             # сам 1.1.1 A обновился (свой логин)
    assert skipped == [("1.7.1 B", ["1.1.1 A"])]              # дубль отсеян, «+» не мешает
    assert db.get_account(conn, "1.7.1 B") is None


def test_ingest_skips_nameless(conn):
    n = sp.ingest(conn, [{"vk_login": "+1"}], now="T1")
    assert n == 0
    assert db.list_accounts(conn) == []


# --- dry-run ------------------------------------------------------------------

def test_dry_run_does_not_execute_or_clear(conn):
    db.upsert_account(conn, acc("vk-1", action="delete"), now="T1")
    calls = []
    res = sp.process_actions(conn, apply=False,
                             delete_by_id=lambda *a, **k: calls.append("del"))
    assert res == [{"name": "vk-1", "action": "delete", "result": "dry_run"}]
    assert calls == []                                   # ничего не выполнено
    assert db.pending_actions(conn)                      # action не очищен


# --- create -------------------------------------------------------------------

def test_create_sets_cloud_id_and_clears_action(conn):
    db.upsert_account(conn, acc("vk-1", action="create"), now="T1")
    created = {}
    cloud_calls = []
    res = sp.process_actions(
        conn, apply=True, now="T2", cloud_group="GroupX",
        find_by_name=lambda name: [],                        # профиля ещё нет
        create_profile=lambda cfg: created.update(cfg) or "PID",
        to_cloud=lambda ids, group=None: cloud_calls.append((ids, group)),
        get_profile=lambda pid: {"cloud_id": "CID-1"},
    )
    assert res[0]["result"] == "created"
    got = db.get_account(conn, "vk-1")
    assert got["cloud_id"] == "CID-1"
    assert got["status"] == "created"
    assert got["action"] is None
    assert created["proxy"] == "http://1.2.3.4:11223:u:pw"   # прокси с типом
    # логин/пароль сохранены в сам профиль (accounts) — человек увидит их при открытии
    assert created["accounts"] == [{"website": sp.SAVED_SITE, "username": "+1", "password": "p"}]
    # создан СРАЗУ облачным в заданной группе — без отдельного «в облако»
    assert created["type"] == "cloud" and created["group"] == "GroupX"
    assert cloud_calls == []


def test_create_sets_screen_from_whitelist(conn):
    """Разрешение задаём сами — иначе Undetectable иногда выдаёт мелкое (1280x720)."""
    db.upsert_account(conn, acc("vk-1", action="create"), now="T1")
    created = {}
    sp.process_actions(
        conn, apply=True, now="T2",
        find_by_name=lambda name: [],
        create_profile=lambda cfg: created.update(cfg) or "PID",
        get_profile=lambda pid: {},
    )
    assert created["screen"] in sp.PROFILE_SCREENS
    # Undetectable после обновления читает «resolution», старые версии — «screen»;
    # шлём оба и с одинаковым значением
    assert created["resolution"] == created["screen"]
    w, h = (int(x) for x in created["screen"].split("x"))
    assert w >= 1600 and h >= 900


def test_pick_screen_without_list_lets_undetectable_decide():
    assert sp.pick_screen([]) is None


def test_pick_screen_uses_given_list():
    assert sp.pick_screen(["1920x1080"]) == "1920x1080"


def test_create_persists_profile_id(conn):
    db.upsert_account(conn, acc("vk-1", action="create"), now="T1")
    sp.process_actions(
        conn, apply=True, now="T2",
        find_by_name=lambda name: [],
        create_profile=lambda cfg: "PID-123",
        to_cloud=lambda ids, group=None: None,
        get_profile=lambda pid: {"cloud_id": "CID"},
    )
    assert db.get_account(conn, "vk-1")["profile_id"] == "PID-123"   # id сохранён (crash-safe)


def test_create_with_existing_persists_new_profile_id(conn):
    """create с существующим профилем пересоздаёт: записываем id НОВОГО профиля."""
    db.upsert_account(conn, acc("vk-1", action="create"), now="T1")
    sp.process_actions(
        conn, apply=True, now="T2",
        find_by_name=lambda name: [{"id": "OLD", "cloud_id": "CID-OLD", "status": "Available"}],
        get_info=lambda pid: {},
        delete_by_id=lambda pid: None,
        stop_profile=lambda pid: None,
        create_profile=lambda cfg: "NEW",
        to_cloud=lambda ids, group=None: None,
        get_profile=lambda pid: {"cloud_id": "CID-NEW"},
    )
    assert db.get_account(conn, "vk-1")["profile_id"] == "NEW"       # записан id нового профиля


def test_replace_persists_new_profile_id(conn):
    db.upsert_account(conn, acc("vk-1", action="replace"), now="T1")
    sp.process_actions(
        conn, apply=True, now="T2",
        find_by_name=lambda name: [{"id": "OLD", "status": "Available"}],
        get_info=lambda pid: {"proxy": "http://9.9.9.9:1:u:p", "cloud_group": "G"},
        delete_by_id=lambda pid: None,
        create_profile=lambda cfg: "PID-NEW",
        to_cloud=lambda ids, group=None: None,
        get_profile=lambda pid: {"cloud_id": "CID"},
    )
    assert db.get_account(conn, "vk-1")["profile_id"] == "PID-NEW"


def test_create_recreates_when_profile_exists(conn):
    """create с уже существующим профилем: старый УДАЛЯЕМ и создаём ЧИСТЫЙ под новые
    креды (не переиспользуем — иначе осталась бы старая сессия/куки/прокси)."""
    db.upsert_account(conn, acc("vk-1", action="create"), now="T1")
    seq = []
    created = []

    def mk(cfg):
        seq.append("create"); created.append(cfg); return "NEW"

    res = sp.process_actions(
        conn, apply=True, now="T2",
        find_by_name=lambda name: [{"id": "OLD", "cloud_id": "CID-OLD", "status": "Available"}],
        get_info=lambda pid: {},
        delete_by_id=lambda pid: seq.append("del"),
        create_profile=mk,
        to_cloud=lambda ids, group=None: None,
        get_profile=lambda pid: {"cloud_id": "CID-NEW"},
        stop_profile=lambda pid: None,
    )
    assert res[0]["result"] == "created"
    assert seq == ["del", "create"]                          # сначала удалили, потом создали
    assert len(created) == 1                                  # создан новый, чистый профиль
    assert db.get_account(conn, "vk-1")["cloud_id"] == "CID-NEW"


def test_create_recreate_sends_new_profile_to_cloud_group(conn):
    db.upsert_account(conn, acc("vk-1", action="create"), now="T1")
    cloud_calls = []
    res = sp.process_actions(
        conn, apply=True, now="T2", cloud_group="Default Group",
        find_by_name=lambda name: [{"id": "OLD", "status": "Available"}],
        get_info=lambda pid: {},
        delete_by_id=lambda pid: None,
        create_profile=lambda cfg: cloud_calls.append((cfg.get("type"), cfg.get("group"))) or "NEW",
        to_cloud=lambda ids, group=None: cloud_calls.append((ids, group)),
        get_profile=lambda pid: {"cloud_id": "CID-NEW"},
        stop_profile=lambda pid: None,
    )
    assert res[0]["result"] == "created"
    assert cloud_calls == [("cloud", "Default Group")]       # НОВЫЙ профиль сразу в облаке
    assert db.get_account(conn, "vk-1")["cloud_id"] == "CID-NEW"


def test_create_recreate_keeps_old_proxy_when_db_empty(conn):
    """Прокси в БД пуст → при пересоздании берём прокси СТАРОГО профиля, иначе новый
    профиль уехал бы вообще без прокси (на реальном IP сервера)."""
    db.upsert_account(conn, acc("vk-1", action="create", proxy=""), now="T1")
    created = {}
    sp.process_actions(
        conn, apply=True, now="T2",
        find_by_name=lambda name: [{"id": "OLD", "status": "Available"}],
        get_info=lambda pid: {"proxy": "http://5.5.5.5:1:u:p"},
        delete_by_id=lambda pid: None,
        create_profile=lambda cfg: created.update(cfg) or "NEW",
        to_cloud=lambda ids, group=None: None,
        get_profile=lambda pid: {"cloud_id": "CID"},
        stop_profile=lambda pid: None,
    )
    assert created.get("proxy") == "http://5.5.5.5:1:u:p"    # прокси старого профиля сохранён


def test_create_uses_chosen_folder_over_default(conn):
    """Оператор выбрал папку у аккаунта (db.set_folder) — новый профиль уходит именно
    в неё, а не в дефолтную cloud_group."""
    db.upsert_account(conn, acc("vk-1", action="create"), now="T1")
    db.set_folder(conn, "vk-1", "Папка Оператора", now="T1")
    cloud_calls = []
    sp.process_actions(
        conn, apply=True, now="T2", cloud_group="Default Group",
        find_by_name=lambda name: [],                        # профиля нет — создаём
        create_profile=lambda cfg: cloud_calls.append(cfg.get("group")) or "PID",
        to_cloud=lambda ids, group=None: cloud_calls.append(group),
        get_profile=lambda pid: {"cloud_id": "CID"},
    )
    assert cloud_calls == ["Папка Оператора"]                # выбранная папка важнее дефолта


def test_replace_keeps_old_profile_folder_over_stale_panel_folder(conn):
    """Новый профиль ложится туда, где лежал старый: профили перекладывают и папки
    переименовывают прямо в антике, а в панели остаётся старое название (с прода:
    «Гоблин 1 пачка» → «Гоблин-Эльвенто 1 пачка»). Назначение из панели переносит
    живой профиль сразу, так что его папка — и выбор оператора."""
    db.upsert_account(conn, acc("vk-1", action="replace"), now="T1")
    db.set_folder(conn, "vk-1", "Новая Папка", now="T1")
    cloud_calls = []
    sp.process_actions(
        conn, apply=True, now="T2", cloud_group="Default Group",
        find_by_name=lambda name: [{"id": "OLD"}],
        get_info=lambda pid: {"proxy": "http://1.2.3.4:8080", "cloud_group": "Старая Папка"},
        delete_by_id=lambda pid: None,
        stop_profile=lambda pid: None,
        create_profile=lambda cfg: cloud_calls.append(cfg.get("group")) or "NEW",
        to_cloud=lambda ids, group=None: cloud_calls.append(group),
        get_profile=lambda pid: {"cloud_id": "CID"},
    )
    assert cloud_calls == ["Старая Папка"]                   # где профиль реально лежал


def test_replace_uses_panel_folder_when_old_profile_is_local(conn):
    db.upsert_account(conn, acc("vk-1", action="replace"), now="T1")
    db.set_folder(conn, "vk-1", "Новая Папка", now="T1")
    cloud_calls = []
    sp.process_actions(
        conn, apply=True, now="T2", cloud_group="Default Group",
        find_by_name=lambda name: [{"id": "OLD"}],
        get_info=lambda pid: {"proxy": "http://1.2.3.4:8080", "cloud_group": ""},
        delete_by_id=lambda pid: None,
        stop_profile=lambda pid: None,
        create_profile=lambda cfg: cloud_calls.append(cfg.get("group")) or "NEW",
        to_cloud=lambda ids, group=None: cloud_calls.append(group),
        get_profile=lambda pid: {"cloud_id": "CID"},
    )
    assert cloud_calls == ["Новая Папка"]


def test_create_without_group_stays_local(conn):
    db.upsert_account(conn, acc("vk-1", action="create"), now="T1")
    cloud_calls = []
    sp.process_actions(
        conn, apply=True, now="T2",                          # cloud_group по умолчанию None
        find_by_name=lambda name: [],
        create_profile=lambda cfg: "PID",
        to_cloud=lambda ids, group=None: cloud_calls.append(group),
        get_profile=lambda pid: {"cloud_id": "CID"},
    )
    assert cloud_calls == []                                  # без группы в облако не шлём


def test_delete_absent_profile_is_idempotent(conn):
    """Профиля уже нет → delete завершается 'deleted', а не 'error' (и не зависает)."""
    db.upsert_account(conn, acc("vk-1", action="delete"), now="T1")
    def must_not_call(*a, **k):
        raise AssertionError("удаление не должно вызываться, если профиля нет")
    res = sp.process_actions(
        conn, apply=True, now="T2",
        find_by_name=lambda name: [],                # профиля нет
        delete_by_id=must_not_call,
        stop_profile=lambda pid: None,
    )
    assert res[0]["result"] == "deleted"
    assert db.get_account(conn, "vk-1")["status"] == "deleted"
    assert db.get_account(conn, "vk-1")["action"] is None


def test_replace_deletes_duplicate_names_by_id(conn):
    """Два профиля с одним именем: удаляем ПО ID (не по имени), иначе застряли бы в error."""
    db.upsert_account(conn, acc("vk-1", action="replace"), now="T1")
    deleted_ids = []
    res = sp.process_actions(
        conn, apply=True, now="T2",
        find_by_name=lambda name: [{"id": "A", "status": "Available"},
                                   {"id": "B", "status": "Started"}],
        get_info=lambda pid: {},
        stop_profile=lambda pid: None,
        delete_by_id=lambda pid: deleted_ids.append(pid),
        create_profile=lambda cfg: "NEW",
        to_cloud=lambda ids, group=None: None,
        get_profile=lambda pid: {"cloud_id": "CID"},
    )
    assert sorted(deleted_ids) == ["A", "B"]         # оба удалены по ID
    assert res[0]["result"] == "replaced"


# --- delete (со стопом запущенного) -------------------------------------------

def test_delete_stops_started_then_deletes(conn):
    db.upsert_account(conn, acc("vk-1", action="delete"), now="T1")
    events = []
    sp.process_actions(
        conn, apply=True, now="T2",
        find_by_name=lambda name: [{"id": "PID", "status": "Started"}],
        stop_profile=lambda pid: events.append(("stop", pid)),
        delete_by_id=lambda pid: events.append(("del", pid)),
    )
    assert events == [("stop", "PID"), ("del", "PID")]
    got = db.get_account(conn, "vk-1")
    assert got["status"] == "deleted" and got["action"] is None


def test_delete_not_started_skips_stop(conn):
    db.upsert_account(conn, acc("vk-1", action="delete"), now="T1")
    events = []
    sp.process_actions(
        conn, apply=True, now="T2",
        find_by_name=lambda name: [{"id": "PID", "status": "Available"}],
        stop_profile=lambda pid: events.append("stop"),
        delete_by_id=lambda pid: events.append("del"),
    )
    assert events == ["del"]                              # стоп не вызывался


# --- replace ------------------------------------------------------------------

def test_replace_reuses_old_profile_proxy_when_db_empty(conn):
    """В БД прокси нет → сохраняем прокси старого профиля (не теряем рабочий)."""
    db.upsert_account(conn, acc("vk-1", action="replace", proxy=""), now="T1")
    seq = []
    created = {}
    res = sp.process_actions(
        conn, apply=True, now="T2",
        find_by_name=lambda name: [{"id": "OLD", "status": "Available"}],
        # getinfo старого профиля: и прокси, и его облачная группа
        get_info=lambda pid: {"proxy": "http://9.9.9.9:11223:pu:pp", "cloud_group": "GroupA"},
        stop_profile=lambda pid: None,
        delete_by_id=lambda pid: seq.append("del"),
        create_profile=lambda cfg: (seq.append("create"), created.update(cfg), "PID")[2],
        to_cloud=lambda ids, group=None: seq.append(("cloud", group)),
        get_profile=lambda pid: {"cloud_id": "CID-2"},
    )
    assert seq == ["del", "create"]                           # сразу в облаке, без tocloud
    assert created["group"] == "GroupA"                       # та же группа, что у старого
    assert res[0]["result"] == "replaced"
    assert created["proxy"] == "http://9.9.9.9:11223:pu:pp"   # прокси сохранён со старого
    assert db.get_account(conn, "vk-1")["cloud_id"] == "CID-2"


def test_replace_prefers_db_proxy_over_old_profile(conn):
    """Оператор задал прокси в панели (в БД) → он важнее прокси старого профиля."""
    db.upsert_account(conn, acc("vk-1", action="replace", proxy="5.5.5.5:11223:nu:np"), now="T1")
    created = {}
    sp.process_actions(
        conn, apply=True, now="T2",
        find_by_name=lambda name: [{"id": "OLD", "status": "Available"}],
        get_info=lambda pid: {"proxy": "http://9.9.9.9:11223:pu:pp", "cloud_group": "G"},
        stop_profile=lambda pid: None,
        delete_by_id=lambda pid: None,
        create_profile=lambda cfg: created.update(cfg) or "PID",
        to_cloud=lambda ids, group=None: None,
        get_profile=lambda pid: {"cloud_id": "CID"},
    )
    assert created["proxy"] == "http://5.5.5.5:11223:nu:np"   # из БД, а не 9.9.9.9 со старого


def test_replace_survives_tocloud_failure(conn):
    # сбой to_cloud ПОСЛЕ создания профиля не должен ронять действие в error
    # и зацикливать удаление+пересоздание — профиль уже создан.
    db.upsert_account(conn, acc("vk-1", action="replace"), now="T1")

    def boom_cloud(ids, group=None):
        raise RuntimeError("Unknown group")

    res = sp.process_actions(
        conn, apply=True, now="T2",
        find_by_name=lambda name: [{"id": "OLD", "status": "Available"}],
        get_info=lambda pid: {"proxy": "http://9.9.9.9:1:u:p", "cloud_group": "G"},
        delete_by_id=lambda pid: None,
        create_profile=lambda cfg: "PID",
        to_cloud=boom_cloud,
        get_profile=lambda pid: {"cloud_id": "CID"},
    )
    assert res[0]["result"] == "replaced"                 # не error, не цикл
    assert db.get_account(conn, "vk-1")["action"] is None  # снято с очереди


def test_replace_missing_old_profile_falls_back_to_db_proxy(conn):
    db.upsert_account(conn, acc("vk-1", action="replace"), now="T1")
    seq = []
    created = {}
    sp.process_actions(
        conn, apply=True, now="T2",
        find_by_name=lambda name: [],                    # старого профиля нет
        get_info=lambda pid: {},
        delete_by_id=lambda *a, **k: seq.append("del"),
        create_profile=lambda cfg: (seq.append("create"), created.update(cfg), "PID")[2],
        to_cloud=lambda ids, group=None: seq.append("cloud"),
        get_profile=lambda pid: {"cloud_id": "CID"},
    )
    assert seq == ["create"]                              # delete пропущен; в облако не шлём (нет группы)
    assert created["proxy"] == "http://1.2.3.4:11223:u:pw"  # фолбэк на прокси из БД


# --- устойчивость и неизвестные действия --------------------------------------

def test_error_isolated_per_account(conn):
    db.upsert_account(conn, acc("vk-1", action="create"), now="T1")
    db.upsert_account(conn, acc("vk-2", action="create"), now="T1")

    def create(cfg):
        if cfg["name"] == "vk-1":
            raise RuntimeError("boom")
        return "PID"

    res = sp.process_actions(conn, apply=True, now="T2",
                             find_by_name=lambda name: [],
                             create_profile=create,
                             to_cloud=lambda ids, group=None: None,
                             get_profile=lambda pid: {"cloud_id": "CID"})
    by = {r["name"]: r["result"] for r in res}
    assert by["vk-1"].startswith("error: RuntimeError")
    assert by["vk-2"] == "created"
    assert db.get_account(conn, "vk-1")["status"].startswith("error")


def test_unknown_action_clears_to_avoid_loop(conn):
    db.upsert_account(conn, acc("vk-1", action="frobnicate"), now="T1")
    res = sp.process_actions(conn, apply=True, now="T2")
    assert res[0]["result"] == "unknown_action"
    got = db.get_account(conn, "vk-1")
    assert got["status"] == "unknown_action:frobnicate"
    assert got["action"] is None                 # снято с очереди


def test_create_without_cloud_id_flags_status(conn):
    db.upsert_account(conn, acc("vk-1", action="create"), now="T1")
    res = sp.process_actions(
        conn, apply=True, now="T2",
        find_by_name=lambda name: [],
        create_profile=lambda cfg: "PID",
        to_cloud=lambda ids, group=None: None,
        get_profile=lambda pid: {},              # cloud_id не пришёл
    )
    assert res[0]["result"] == "created_no_cloud_id"
    got = db.get_account(conn, "vk-1")
    assert got["status"] == "created_no_cloud_id"
    assert got["cloud_id"] is None
    assert got["action"] is None


def test_create_injects_cookies_when_present(conn):
    """Загруженные куки кладутся в профиль при создании — он откроется залогиненным."""
    import json
    a = acc("vk-ck", action="create")
    db.upsert_account(conn, a, now="T1")
    db.set_cookies(conn, "vk-ck", json.dumps([{"name": "remixsid", "value": "x"}]))
    created = {}
    sp.process_actions(
        conn, apply=True, now="T2",
        find_by_name=lambda name: [],
        create_profile=lambda cfg: created.update(cfg) or "PID",
        get_profile=lambda pid: {},
    )
    assert created["cookies"] == [{"name": "remixsid", "value": "x"}]


def test_create_skips_cookies_of_previous_login(conn):
    """Строке выдали новые креды, а куки остались от прежнего логина — в новый профиль
    их не кладём: он открылся бы в старом аккаунте."""
    import json
    db.upsert_account(conn, acc("vk-ck", action="create"), now="T1")
    db.set_cookies(conn, "vk-ck", json.dumps([{"name": "remixsid", "value": "x"}]),
                   login="+79990000000")
    created = {}
    sp.process_actions(
        conn, apply=True, now="T2",
        find_by_name=lambda name: [],
        create_profile=lambda cfg: created.update(cfg) or "PID",
        get_profile=lambda pid: {},
    )
    assert "cookies" not in created


def test_create_without_cookies_omits_field(conn):
    db.upsert_account(conn, acc("vk-noc", action="create"), now="T1")
    created = {}
    sp.process_actions(
        conn, apply=True, now="T2",
        find_by_name=lambda name: [],
        create_profile=lambda cfg: created.update(cfg) or "PID",
        get_profile=lambda pid: {},
    )
    assert "cookies" not in created


def test_create_survives_broken_cookies_json(conn):
    """Битый JSON в поле cookies не должен срывать создание профиля."""
    db.upsert_account(conn, acc("vk-bad", action="create"), now="T1")
    conn.execute("UPDATE accounts SET cookies=? WHERE name=?", ("{not json", "vk-bad"))
    created = {}
    sp.process_actions(
        conn, apply=True, now="T2",
        find_by_name=lambda name: [],
        create_profile=lambda cfg: created.update(cfg) or "PID",
        get_profile=lambda pid: {},
    )
    assert "cookies" not in created and created.get("name") == "vk-bad"


def test_ingest_still_updates_rows_of_existing_duplicate(conn):
    """Если дубль уже есть в базе, строки всё равно обновляются из таблицы — иначе
    лишнюю копию нельзя было бы даже снять через action=delete."""
    db.upsert_account(conn, acc("1.1.1 A", login="+5519"), now="T1")
    db.upsert_account(conn, acc("1.7.1 B", login="+5519"), now="T1")
    skipped = []
    n = sp.ingest(conn, [acc("1.7.1 B", action="delete", login="+5519")], now="T2", skipped=skipped)
    assert n == 1 and skipped == []
    assert db.get_account(conn, "1.7.1 B")["action"] == "delete"



def test_replace_uses_panel_folder_when_its_move_failed(conn):
    """Выбор из панели, чей перенос в антике не прошёл, главнее папки старого профиля."""
    db.upsert_account(conn, acc("vk-1", action="replace"), now="T1")
    db.set_folder(conn, "vk-1", "Новая Папка", now="T1")
    db.log_event(conn, "vk-1", "folder", db.FOLDER_UNMOVED + ": Новая Папка", "T1")
    cloud_calls = []
    sp.process_actions(
        conn, apply=True, now="T2", cloud_group="Default Group",
        find_by_name=lambda name: [{"id": "OLD"}],
        get_info=lambda pid: {"proxy": "http://1.2.3.4:8080", "cloud_group": "Старая Папка"},
        delete_by_id=lambda pid: None,
        stop_profile=lambda pid: None,
        create_profile=lambda cfg: cloud_calls.append(cfg.get("group")) or "NEW",
        to_cloud=lambda ids, group=None: cloud_calls.append(group),
        get_profile=lambda pid: {"cloud_id": "CID"},
    )
    assert cloud_calls == ["Новая Папка"]



# --- создание сразу облачным: откат и защита от дубля ------------------------------

def _run_create(conn, create_profile, find_by_name=lambda name: [], get_profile=None,
                update_profile=None):
    db.upsert_account(conn, acc("vk-1", action="create"), now="T1")
    cloud_calls = []
    sp.process_actions(
        conn, apply=True, now="T2", cloud_group="GroupX",
        find_by_name=find_by_name,
        create_profile=create_profile,
        to_cloud=lambda ids, group=None: cloud_calls.append((ids, group)),
        get_profile=get_profile or (lambda pid: {"cloud_id": "CID"}),
        update_profile=update_profile or (lambda pid, cfg: None),
        delete_by_id=lambda pid: None,
        stop_profile=lambda pid: None,
        get_info=lambda pid: {},
    )
    return cloud_calls


def test_cloud_create_refused_falls_back_to_local_then_tocloud(conn):
    """Антик отказал облачному созданию (нет такой папки и т.п.) — профиль всё равно
    создаётся: локальный, затем «в облако», как раньше."""
    calls = []

    def create(cfg):
        calls.append(cfg.get("type"))
        if cfg.get("type") == "cloud":
            raise sp.undetectable.UndetectableError("Unknown group")
        return "LOCAL"
    cloud_calls = _run_create(conn, create, get_profile=lambda pid: {"id": pid, "name": "vk-1"})
    assert calls == ["cloud", None]
    assert cloud_calls == [(["LOCAL"], "GroupX")]
    assert db.get_account(conn, "vk-1")["profile_id"] == "LOCAL"


def test_cloud_create_error_after_creating_reuses_profile_not_duplicate(conn):
    """Облачное создание вернуло ошибку, но профиль уже появился — берём его, а не
    создаём второй с тем же именем."""
    calls = []
    found = []

    def create(cfg):
        calls.append(cfg.get("type"))
        found.append({"id": "HALF", "name": "vk-1"})
        raise sp.undetectable.UndetectableError("cloud timeout")
    _run_create(conn, create, find_by_name=lambda name: list(found))
    assert calls == ["cloud"]                                # второго create не было
    assert db.get_account(conn, "vk-1")["profile_id"] == "HALF"


def test_cloud_created_in_wrong_group_is_moved_by_update(conn):
    """Создан облачным, но антик положил не в ту папку — переносим update {group}
    (tocloud облачный профиль в другую группу не переносит)."""
    moves = []
    cloud_calls = _run_create(
        conn, lambda cfg: "PID",
        get_profile=lambda pid: {"cloud_id": "CID", "cloud_group": "Default"},
        update_profile=lambda pid, cfg: moves.append((pid, cfg)))
    assert moves == [("PID", {"group": "GroupX"})] and cloud_calls == []



def test_cloud_create_fallback_never_reuses_old_profile(conn):
    """Удаление старого профиля не прошло, облачное создание упало — старый профиль
    (с сессией прежнего аккаунта) НЕ подхватываем, создаём новый."""
    calls = []

    def create(cfg):
        calls.append(cfg.get("type"))
        if cfg.get("type") == "cloud":
            raise sp.undetectable.UndetectableError("cloud timeout")
        return "FRESH"
    _run_create(conn, create, find_by_name=lambda name: [{"id": "OLD", "status": "Available"}],
                get_profile=lambda pid: {})
    assert calls == ["cloud", None]
    assert db.get_account(conn, "vk-1")["profile_id"] == "FRESH"



def test_cloud_create_ignored_by_old_antik_still_sent_to_cloud(conn):
    """Старый антик не понял type/group и создал ЛОКАЛЬНЫЙ профиль — всё равно
    отправляем его в облако в нужную папку."""
    cloud_calls = _run_create(conn, lambda cfg: "PID", get_profile=lambda pid: {"id": pid, "name": "vk-1"})
    assert cloud_calls == [(["PID"], "GroupX")]


def test_reused_half_created_profile_gets_config_again(conn):
    """Подхватили профиль после сбоя облачного создания — прокси, логин и куки задаём
    заново: могли не примениться."""
    found, fixes = [], []

    def create(cfg):
        found.append({"id": "HALF", "name": "vk-1"})
        raise sp.undetectable.UndetectableError("cloud timeout")
    _run_create(conn, create, find_by_name=lambda name: list(found),
                update_profile=lambda pid, cfg: fixes.append((pid, sorted(cfg))))
    assert ("HALF", ["accounts", "proxy"]) in fixes


def test_replace_without_cloud_id_clears_old_one(conn):
    """Новый профиль ещё без cloud_id — старый (от удалённого профиля) в базе не держим."""
    db.upsert_account(conn, acc("vk-1", action="replace"), now="T1")
    db.set_cloud_id(conn, "vk-1", "CID-OLD", now="T1")
    sp.process_actions(
        conn, apply=True, now="T2", cloud_group="G",
        find_by_name=lambda name: [{"id": "OLD", "cloud_id": "CID-OLD"}],
        get_info=lambda pid: {"cloud_group": "G"},
        delete_by_id=lambda pid: None,
        stop_profile=lambda pid: None,
        create_profile=lambda cfg: "NEW",
        to_cloud=lambda ids, group=None: None,
        get_profile=lambda pid: {},
        update_profile=lambda pid, cfg: None,
    )
    assert db.get_account(conn, "vk-1")["cloud_id"] is None
    assert db.get_account(conn, "vk-1")["profile_id"] == "NEW"


def test_failed_recreate_leaves_no_ids_of_deleted_profile(conn):
    """Старый профиль удалён, новый создать не вышло — в строке нет id удалённого."""
    db.upsert_account(conn, acc("vk-1", action="replace"), now="T1")
    db.set_cloud_id(conn, "vk-1", "CID-OLD", now="T1")
    db.set_profile_id(conn, "vk-1", "OLD", now="T1")

    def down(cfg):
        raise sp.undetectable.UndetectableTransportError("refused", not_sent=True)
    sp.process_actions(
        conn, apply=True, now="T2", cloud_group="G",
        find_by_name=lambda name: [{"id": "OLD"}],
        get_info=lambda pid: {"cloud_group": "G"},
        delete_by_id=lambda pid: None,
        stop_profile=lambda pid: None,
        create_profile=down,
        to_cloud=lambda ids, group=None: None,
        get_profile=lambda pid: {},
        update_profile=lambda pid, cfg: None,
    )
    a = db.get_account(conn, "vk-1")
    assert a["cloud_id"] is None and a["profile_id"] is None and a["action"] == "replace"



def test_cloud_profile_in_right_folder_is_not_moved_again(conn):
    moves, cloud_calls = [], None
    cloud_calls = _run_create(conn, lambda cfg: "PID",
                              get_profile=lambda pid: {"cloud_id": "CID", "cloud_group": "GroupX"},
                              update_profile=lambda pid, cfg: moves.append(cfg))
    assert moves == [] and cloud_calls == []


def test_local_profile_with_empty_cloud_group_is_sent_to_cloud(conn):
    """Пустое поле папки не делает профиль облачным."""
    cloud_calls = _run_create(conn, lambda cfg: "PID",
                              get_profile=lambda pid: {"cloud_group": ""})
    assert cloud_calls == [(["PID"], "GroupX")]


def test_reused_profile_whose_config_fails_is_not_marked_done(conn):
    """Полусозданному профилю не удалось заново задать прокси — действие не выполнено,
    следующий проход пересоздаст профиль (а не пустит вход без прокси)."""
    found = []

    def create(cfg):
        found.append({"id": "HALF", "name": "vk-1"})
        raise sp.undetectable.UndetectableTransportError("read timed out")

    def bad_update(pid, cfg):
        raise sp.undetectable.UndetectableError("boom")
    _run_create(conn, create, find_by_name=lambda name: list(found), update_profile=bad_update)
    assert db.get_account(conn, "vk-1")["action"] == "create"



def test_cloud_create_not_sent_does_not_wait(conn, monkeypatch):
    """Антик не запущен (запрос не дошёл) — профиля точно нет: одна проверка, без пауз."""
    looks = []

    def create(cfg):
        if cfg.get("type") == "cloud":
            raise sp.undetectable.UndetectableTransportError("refused", not_sent=True)
        return "LOCAL"
    _run_create(conn, create, find_by_name=lambda name: looks.append(1) or [],
                get_profile=lambda pid: {"id": pid, "name": "vk-1"})
    assert len(looks) == 2      # поиск старого + ОДНА проверка после отказа


def test_cloud_created_profile_waits_for_cloud_fields_before_tocloud(conn):
    """Создан облачным, но в первом /list облачные поля ещё пустые — не шлём «в облако»
    сразу, ждём; появились — ничего лишнего не делаем."""
    reads = iter([{"id": "PID", "cloud_id": "", "cloud_group": ""},
                  {"id": "PID", "cloud_id": "CID", "cloud_group": "GroupX"}])
    cloud_calls = _run_create(conn, lambda cfg: "PID",
                              get_profile=lambda pid: next(reads, {"id": "PID", "cloud_id": "CID",
                                                                    "cloud_group": "GroupX"}))
    assert cloud_calls == []
    assert db.get_account(conn, "vk-1")["cloud_id"] == "CID"


# --- какой профиль можно удалить перед пересозданием ---------------------------

class Antik:
    """Подставной антик: живой список профилей; запоминает удаления и создания."""

    def __init__(self, monkeypatch, *profiles, sticky=False):
        self.items = [{"status": "Available", **p} for p in profiles]
        self.items.append({"id": "ZZ", "name": "чужой"})       # пустой /list — это сбой антика
        self.sticky, self.deleted, self.created = sticky, [], []
        monkeypatch.setattr(undetectable, "list_profiles", lambda timeout=None: list(self.items))

    def delete(self, pid):
        self.deleted.append(pid)
        if not self.sticky:
            self.items = [p for p in self.items if p["id"] != pid]

    def create(self, cfg):
        self.created.append(cfg)
        self.items.append({"id": "NEW", "name": cfg["name"], "cloud_id": "CNEW"})
        return "NEW"

    def run(self, conn, **kw):
        kw = {"create_profile": self.create, "get_info": lambda pid: {}, **kw}
        return sp.process_actions(
            conn, apply=True, delete_by_id=self.delete,
            stop_profile=lambda pid: None, to_cloud=lambda ids, group=None: None, **kw)


def _row(conn, name, action="replace", pid=None, cid=None, login="+1", **kw):
    db.upsert_account(conn, acc(name, action=action, login=login, **kw), now="T1")
    if pid:
        db.set_profile_id(conn, name, pid)
    if cid:
        db.set_cloud_id(conn, name, cid)


@pytest.mark.parametrize("action", ["replace", "create"])
def test_old_profile_found_despite_spaces_and_case(conn, monkeypatch, action):
    """Из-за второго пробела в имени старый профиль не находился, и рядом появлялся дубль."""
    _row(conn, "12.4.3 Михаил", action)
    a = Antik(monkeypatch, {"id": "OLD", "name": "12.4.3  михаил "})
    a.run(conn)
    assert a.deleted == ["OLD"]
    assert [p["id"] for p in a.items] == ["ZZ", "NEW"]


def test_numbered_name_is_not_the_same_account(conn, monkeypatch):
    _row(conn, "1.1 Иван")
    a = Antik(monkeypatch, {"id": "X", "name": "1.1 Иван 2"}, {"id": "Y", "name": "1.1 Иван (1)"})
    a.run(conn)
    assert a.deleted == [] and len(a.created) == 1


@pytest.mark.parametrize("action", ["replace", "create", "delete"])
@pytest.mark.parametrize("link", [{"pid": "P"}, {"cid": "C"}])
def test_renamed_profile_stops_everything(conn, monkeypatch, action, link):
    """Профиль аккаунта в антике назван иначе: его могли отдать другому — не удаляем и
    не создаём; действие остаётся в очереди, во вход аккаунт не идёт."""
    _row(conn, "1.5.3 Геннадьевич", action, **link)
    a = Antik(monkeypatch, {"id": "P", "cloud_id": "C", "name": "1.5.3 Матвеевич"})
    res = a.run(conn, notify=[7, 5])
    got = db.get_account(conn, "1.5.3 Геннадьевич")
    assert res[0]["result"] == got["status"] == "profile_conflict"
    assert got["action"] == action and not a.deleted and not a.created
    assert db.accounts_needing_login(conn) == []
    sent = db.take_unsent(conn)
    assert sorted(m["chat_id"] for m in sent) == ["5", "7"]
    assert "1.5.3 Матвеевич" in sent[0]["text"]

    a.run(conn, notify=[7])                                   # та же причина — не повторяем
    assert len(conn.execute("SELECT 1 FROM notifications").fetchall()) == 2

    a.items[0]["name"] = "1.5.3 Геннадьевич"                  # поправили — продолжилось само
    a.run(conn, notify=[7])
    assert a.deleted == ["P"]
    assert not db.get_account(conn, "1.5.3 Геннадьевич")["action"]


def test_same_names_in_different_folders_stop(conn, monkeypatch):
    _row(conn, "4.6.3 Никита", pid="A")
    a = Antik(monkeypatch, {"id": "A", "name": "4.6.3 Никита", "cloud_group": "Фред 6"},
              {"id": "B", "name": "4.6.3 Никита", "cloud_group": "Дарси 6"})
    assert a.run(conn)[0]["result"] == "profile_conflict"
    assert not a.deleted and not a.created
    note = db.account_log(conn, "4.6.3 Никита", 5)[0]["detail"]
    assert "выберите в заявке папку" in note


@pytest.mark.parametrize("action", ["replace", "delete"])
def test_folder_chosen_in_the_request_decides_which_twin_goes(conn, monkeypatch, action):
    """Папка выбрана в заявке явно — удаляем одноимённый профиль только из неё, профиль
    из чужой папки не трогаем и за «наш новый» его не принимаем."""
    _row(conn, "4.6.3 Никита", action, pid="A")
    db.set_folder(conn, "4.6.3 Никита", "Дарси 6")
    a = Antik(monkeypatch, {"id": "A", "name": "4.6.3 Никита", "cloud_group": "Фред 6"},
              {"id": "B", "name": "4.6.3 Никита", "cloud_group": "Дарси 6"})
    res = a.run(conn, get_info=lambda pid: {"cloud_group": "Дарси 6"})
    assert a.deleted == ["B"] and res[0]["result"] != "profile_conflict"
    if action == "replace":
        assert a.created[0]["group"] == "Дарси 6"
    log = " ".join(e["detail"] or "" for e in db.account_log(conn, "4.6.3 Никита", 20))
    assert "«Фред 6»" in log and "не трогаем" in log


def test_cloud_create_failure_never_adopts_the_twin_from_another_folder(conn, monkeypatch):
    _row(conn, "4.6.3 Никита", pid="B")
    db.set_folder(conn, "4.6.3 Никита", "Дарси 6")
    a = Antik(monkeypatch, {"id": "A", "name": "4.6.3 Никита", "cloud_group": "Фред 6"},
              {"id": "B", "name": "4.6.3 Никита", "cloud_group": "Дарси 6"})
    made = []

    def create(cfg):
        if cfg.get("type") == "cloud":
            raise undetectable.UndetectableTransportError("timeout")
        made.append(cfg)
        return "LOCAL"
    monkeypatch.setattr(undetectable, "MOVE_VERIFY_PAUSE", 0)
    a.run(conn, create_profile=create, get_info=lambda pid: {"cloud_group": "Дарси 6"})
    assert db.get_account(conn, "4.6.3 Никита")["profile_id"] != "A"
    assert a.deleted == ["B"]


@pytest.mark.parametrize("action", ["replace", "delete"])
def test_twin_from_another_folder_survives_a_failed_pass(conn, monkeypatch, action):
    """Свой профиль удалили, а дальше сорвалось: следующий проход видит только чужой —
    и раньше удалил бы его как единственный."""
    _row(conn, "4.6.3 Никита", action, pid="B")
    db.set_folder(conn, "4.6.3 Никита", "Дарси 6")
    a = Antik(monkeypatch, {"id": "A", "name": "4.6.3 Никита", "cloud_group": "Фред 6"},
              {"id": "B", "name": "4.6.3 Никита", "cloud_group": "Дарси 6"})

    def down(cfg):
        raise RuntimeError("антик упал")
    if action == "replace":
        a.run(conn, create_profile=down, get_info=lambda pid: {"cloud_group": "Дарси 6"})
    else:
        a.sticky = True                          # удаление не подтвердилось
        a.run(conn)
        a.items = [p for p in a.items if p["id"] != "B"]
        a.sticky = False
    assert a.deleted == ["B"]
    a.run(conn)                                  # второй проход: в антике остался только A
    assert a.deleted == ["B"] and "A" in [p["id"] for p in a.items]
    if action == "replace":
        assert a.created[-1]["group"] == "Дарси 6"
    notes = [e for e in db.account_log(conn, "4.6.3 Никита", 50)
             if "не трогаем" in (e["detail"] or "")]
    assert len(notes) == 1                       # не повторяем каждый проход


@pytest.mark.parametrize("folder,guess,hint", [("Дарси 6", True, "выберите в заявке папку"),
                                                ("Рилликс 2", False, "такого профиля нет")])
def test_guessed_or_wrong_folder_still_stops(conn, monkeypatch, folder, guess, hint):
    _row(conn, "4.6.3 Никита")
    db.set_folder(conn, "4.6.3 Никита", folder, guess=guess)
    a = Antik(monkeypatch, {"id": "A", "name": "4.6.3 Никита", "cloud_group": "Фред 6"},
              {"id": "B", "name": "4.6.3 Никита", "cloud_group": "Дарси 6"})
    assert a.run(conn)[0]["result"] == "profile_conflict" and not a.deleted
    assert hint in db.account_log(conn, "4.6.3 Никита", 5)[0]["detail"]


def test_same_names_in_one_folder_are_all_deleted(conn, monkeypatch):
    """Настоящий дубль. Прокси берём со СВОЕГО профиля, а не с первого попавшегося."""
    _row(conn, "1 A", pid="B", proxy="")
    a = Antik(monkeypatch, {"id": "A", "name": "1 A", "cloud_group": "F"},
              {"id": "B", "name": "1  A", "cloud_group": "F"})
    a.run(conn, get_info=lambda pid: {"proxy": f"http://{pid}:1:u:p", "cloud_group": "F"})
    assert sorted(a.deleted) == ["A", "B"]
    assert a.created[0]["proxy"] == "http://B:1:u:p"


@pytest.mark.parametrize("status,stops", [("logged_in", True), ("deleted", False)])
def test_profile_linked_to_another_account_stops(conn, monkeypatch, status, stops):
    """Аккаунт записан в панели дважды («Имя  Х» и «Имя Х»): профиль второй строки не трогаем."""
    _row(conn, "12.4.1  В", pid="GONE")
    _row(conn, "12.4.1 В", action="", pid="P", login="+2")
    db.set_status(conn, "12.4.1 В", status)
    a = Antik(monkeypatch, {"id": "P", "name": "12.4.1 В"})
    a.run(conn)
    assert (a.deleted == []) is stops


def test_profile_still_listed_after_delete_is_not_duplicated(conn, monkeypatch):
    _row(conn, "1 A", proxy="")
    a = Antik(monkeypatch, {"id": "OLD", "name": "1 A"}, sticky=True)
    res = a.run(conn, get_info=lambda pid: {"proxy": "http://h:1:u:p"})
    assert res[0]["result"].startswith("error:") and a.created == []
    assert db.get_account(conn, "1 A")["action"] == "replace"          # повторим


def test_old_proxy_survives_failure_between_delete_and_create(conn, monkeypatch):
    """Старый профиль удалён, новый не создался: прокси был только в нём — без него
    следующий проход выпустил бы профиль на реальный IP сервера."""
    _row(conn, "1 A", proxy="")
    a = Antik(monkeypatch, {"id": "OLD", "name": "1 A"})

    def boom(cfg):
        raise RuntimeError("антик упал")
    a.run(conn, create_profile=boom, get_info=lambda pid: {"proxy": "http://h:1:u:p"})
    assert a.deleted == ["OLD"]
    a.run(conn)
    assert a.created[0]["proxy"] == "http://h:1:u:p"


def test_old_proxy_is_not_left_in_panel_after_success(conn, monkeypatch):
    _row(conn, "1 A", proxy="")
    a = Antik(monkeypatch, {"id": "OLD", "name": "1 A"})
    a.run(conn, get_info=lambda pid: {"proxy": "http://h:1:u:p"})
    got = db.get_account(conn, "1 A")
    assert a.created[0]["proxy"] == "http://h:1:u:p"
    assert not got["proxy"] and not got["old_profile"]


def test_retry_keeps_socks_proxy_and_folder_of_deleted_profile(conn, monkeypatch):
    """Удаление подтвердилось с опозданием: следующий проход старого профиля уже не
    видит, но прокси (любого типа) и папка должны остаться его."""
    _row(conn, "1 A", proxy="")
    a = Antik(monkeypatch, {"id": "OLD", "name": "1 A"}, sticky=True)
    a.run(conn, get_info=lambda pid: {"proxy": "socks5://h:1:u:p", "cloud_group": "Дарси 6"})
    del a.items[0]
    a.run(conn)
    assert a.created[0]["proxy"] == "socks5://h:1:u:p" and a.created[0]["group"] == "Дарси 6"


def test_no_proxy_anywhere_creates_nothing(conn, monkeypatch):
    """Профиля нет и прокси взять неоткуда — новый вышел бы на реальный IP сервера."""
    _row(conn, "1 A", proxy="")
    a = Antik(monkeypatch)
    assert a.run(conn)[0]["result"] == "no_profile"
    assert a.created == [] and db.accounts_needing_login(conn) == []
    db.set_proxy(conn, "1 A", "h:1:u:p")
    assert db.resume_action(conn, "1 A")
    a.run(conn)
    assert len(a.created) == 1


def test_account_written_twice_without_ids_stops(conn, monkeypatch):
    """Вторая строка того же имени без id: её профиль нельзя принять за свой."""
    _row(conn, "12.4.1  В")
    _row(conn, "12.4.1 В", action="", login="+2")
    a = Antik(monkeypatch, {"id": "P", "name": "12.4.1 В"})
    assert a.run(conn)[0]["result"] == "profile_conflict" and not a.deleted


def test_own_profile_of_account_written_twice_is_replaced(conn, monkeypatch):
    _row(conn, "12.4.1  В", pid="P")
    _row(conn, "12.4.1 В", action="", login="+2")
    a = Antik(monkeypatch, {"id": "P", "name": "12.4.1 В"})
    a.run(conn)
    assert a.deleted == ["P"]


def test_conflict_is_resolved_by_profile_with_panel_name(conn, monkeypatch):
    """Прежний профиль отдали другому: он остаётся цел, а замена идёт по новому профилю
    с именем из панели."""
    _row(conn, "1 A", pid="P")
    a = Antik(monkeypatch, {"id": "P", "name": "1 Б"})
    assert a.run(conn)[0]["result"] == "profile_conflict"
    a.items.append({"id": "Q", "name": "1 A"})
    a.run(conn)
    assert a.deleted == ["Q"] and "P" in [p["id"] for p in a.items]


def test_empty_antik_list_is_not_a_missing_profile(conn, monkeypatch):
    """Антик ещё грузится и отдал пустой список: профиль есть, второй не создаём."""
    for i, n in enumerate(("1 A", "2 B")):                    # с id в базе и без него
        _row(conn, n, pid="P" if i else None, login=f"+{i}")
    a = Antik(monkeypatch)
    a.items.clear()
    assert [r["result"][:6] for r in a.run(conn)] == ["error:"] * 2 and a.created == []


def test_antik_outage_does_not_lift_the_stop(conn, monkeypatch):
    """Остановленная замена переживает недоступность антика: попытки не кончаются,
    во вход аккаунт не уходит."""
    _row(conn, "1 A", pid="P")
    a = Antik(monkeypatch, {"id": "P", "name": "1 Б"})
    a.run(conn)
    a.items.clear()
    for _ in range(sp.RECREATE_MAX_ATTEMPTS + 2):
        a.run(conn)
    got = db.get_account(conn, "1 A")
    assert (got["status"], got["action"]) == ("profile_conflict", "replace")


def test_exhausted_replacement_never_goes_to_login(conn, monkeypatch):
    """Попытки пересоздания кончились: в антике старый профиль, входить в него нельзя."""
    from service import worker
    _row(conn, "1 A")
    a = Antik(monkeypatch, {"id": "P", "name": "1 A"}, sticky=True)
    for _ in range(sp.RECREATE_MAX_ATTEMPTS):
        res = a.run(conn)
    assert res[0]["result"].startswith("error_final")
    db.reset_attempts(conn, "1 A")
    conn.execute("UPDATE accounts SET updated_at='2020-01-01T00:00:00+00:00'")
    assert worker.requeue_due(conn) == []
    db.set_status(conn, "1 A", "created")                     # даже если статус сбили
    assert db.accounts_needing_login(conn) == []
    assert db.resume_action(conn, "1 A")
    assert db.get_account(conn, "1 A")["action"] == "replace"


def test_proxy_and_stop_given_while_queue_runs_are_respected(conn, monkeypatch):
    """Очередь идёт минуты: прокси, вписанный второму аккаунту, и «Стоп» третьего
    должны сработать, хотя очередь прочитана раньше."""
    for i, n in enumerate(("1 A", "2 B", "3 C")):
        _row(conn, n, proxy="" if n == "2 B" else "1.1.1.1:1:u:p", login=f"+{i}")
    a = Antik(monkeypatch, {"id": "OLD2", "name": "2 B"}, {"id": "OLD3", "name": "3 C"})

    def create(cfg):
        if cfg["name"] == "1 A":
            db.set_proxy(conn, "2 B", "new:1:u:p")
            db.pause_account(conn, "3 C")
        return a.create(cfg)
    a.run(conn, create_profile=create, get_info=lambda pid: {"proxy": "http://old:1:u:p"})
    assert [c["name"] for c in a.created] == ["1 A", "2 B"]
    assert a.created[1]["proxy"].endswith("new:1:u:p")
    assert db.get_account(conn, "2 B")["proxy"] == "new:1:u:p"


@pytest.mark.parametrize("action", ["replace", "delete"])
def test_stop_and_continue_return_to_same_command(conn, monkeypatch, action):
    """«Стоп» и «Продолжить», хоть дважды подряд, возвращают в ту же команду: не во
    вход и не превращая удаление в замену."""
    _row(conn, "1 A", action, pid="P")
    Antik(monkeypatch, {"id": "P", "name": "1 Б"}).run(conn)
    for _ in range(2):
        assert db.pause_account(conn, "1 A")
        assert not db.get_account(conn, "1 A")["action"]
        assert db.resume_action(conn, "1 A")
        assert db.get_account(conn, "1 A")["action"] == action


def test_pause_during_login_still_resumes_login(conn):
    _row(conn, "1 A", action="")
    db.set_status(conn, "1 A", "failed")
    db.pause_account(conn, "1 A")
    assert not db.resume_action(conn, "1 A")


def test_old_profile_without_proxy_is_not_replaced(conn, monkeypatch):
    """Прокси нет ни в панели, ни в старом профиле: останавливаемся ДО удаления."""
    _row(conn, "1 A", proxy="")
    a = Antik(monkeypatch, {"id": "OLD", "name": "1 A"})
    assert a.run(conn)[0]["result"] == "no_profile"
    assert a.deleted == [] and a.created == []


def test_remembered_proxy_is_not_replaced_by_leftover_duplicate(conn, monkeypatch):
    """Свой профиль удалён, а его дубль — нет: прокси остаётся своим."""
    _row(conn, "1 A", pid="B", proxy="")
    a = Antik(monkeypatch, {"id": "A", "name": "1 A"}, {"id": "B", "name": "1 A"})
    proxy = lambda pid: {"proxy": f"http://{pid}:1:u:p"}                      # noqa: E731
    ok = a.delete

    def locked(pid):
        if pid == "A":
            raise undetectable.UndetectableError("Profile is locked")
        ok(pid)
    a.delete = locked
    a.run(conn, get_info=proxy)
    assert a.deleted == ["B"] and a.created == []
    a.delete = ok
    a.run(conn, get_info=proxy)
    assert a.created[0]["proxy"] == "http://B:1:u:p"


def test_folder_chosen_after_failed_create_wins(conn, monkeypatch):
    _row(conn, "1 A")
    a = Antik(monkeypatch, {"id": "OLD", "name": "1 A"})

    def boom(cfg):
        raise RuntimeError("упал")
    a.run(conn, create_profile=boom, get_info=lambda pid: {"cloud_group": "Дарси 6"})
    db.set_folder(conn, "1 A", "Фред 6")
    a.run(conn)
    assert a.created[0]["group"] == "Фред 6"


def test_failures_after_conflict_is_fixed_are_counted(conn, monkeypatch):
    """Имя поправили, но создание падает по связи: это уже обычная ошибка с пределом
    попыток, а не бесконечная «остановка»."""
    _row(conn, "1 A", pid="P")
    a = Antik(monkeypatch, {"id": "P", "name": "1 Б"})
    a.run(conn)
    a.items[0]["name"] = "1 A"

    def timeout(cfg):
        raise undetectable.UndetectableTransportError("timeout")
    for _ in range(sp.RECREATE_MAX_ATTEMPTS):
        res = a.run(conn, create_profile=timeout)
    assert res[0]["result"].startswith("error_final")


def test_new_credentials_reset_spent_attempts(conn):
    _row(conn, "1 A", action="")
    for _ in range(4):
        db.increment_attempts(conn, "1 A")
    db.queue_replacement(conn, "1 A", "+7", "new")
    assert db.get_account(conn, "1 A")["attempts"] == 0


def test_profile_made_by_admin_gives_its_own_proxy(conn, monkeypatch):
    """Прошлый проход запомнил прокси P, но P отдали другому, а под имя аккаунта админ
    создал профиль со своим прокси: берём его прокси, иначе два аккаунта на одном."""
    _row(conn, "1 A", pid="P", proxy="")
    a = Antik(monkeypatch, {"id": "P", "name": "1 A"}, sticky=True)
    proxy = lambda pid: {"proxy": f"http://{pid}:1:u:p"}                      # noqa: E731
    a.run(conn, get_info=proxy)                               # удаление не подтвердилось
    a.items[0]["name"] = "1 Б"
    a.items.append({"id": "Q", "name": "1 A"})
    a.sticky = False
    a.run(conn, get_info=proxy)
    assert a.created[0]["proxy"] == "http://Q:1:u:p" and a.deleted[-1] == "Q"


def test_swapped_names_do_not_block_replacement(conn, monkeypatch):
    """Имена двух профилей в антике поменяли местами, id в базе остались прежними."""
    _row(conn, "1 A", pid="P")
    _row(conn, "1 Б", action="", pid="Q", login="+2")
    a = Antik(monkeypatch, {"id": "P", "name": "1 Б"}, {"id": "Q", "name": "1 A"})
    a.run(conn)
    assert a.deleted == ["Q"]


def test_live_profile_renamed_by_mistake_is_not_deleted(conn, monkeypatch):
    """Профиль «1 Б» назвали «1 A», другого профиля у «1 Б» нет — это может быть ошибка."""
    _row(conn, "1 A")
    _row(conn, "1 Б", action="", pid="Q", login="+2")
    a = Antik(monkeypatch, {"id": "Q", "name": "1 A"})
    assert a.run(conn)[0]["result"] == "profile_conflict" and a.deleted == []


def test_remembered_folder_survives_empty_getinfo(conn, monkeypatch):
    _row(conn, "1 A")
    a = Antik(monkeypatch, {"id": "OLD", "name": "1 A"}, sticky=True)
    a.run(conn, get_info=lambda pid: {"cloud_group": "Дарси 6"})
    a.run(conn, get_info=lambda pid: {})
    a.sticky = False
    a.run(conn, get_info=lambda pid: {})
    assert a.created[0]["group"] == "Дарси 6"


def test_unfinished_replacement_keeps_its_login(conn):
    """Замена на паузе, профиля в антике нет: логин не освобождаем, иначе после
    «Продолжить» один VK-аккаунт оказался бы в двух профилях."""
    from service import worker
    _row(conn, "1 A", pid="GONE", login="+5")
    db.pause_account(conn, "1 A")
    antik = worker.AntikSnapshot([{"id": "ZZ", "name": "чужой"}], confirmed=["1 A"])
    assert db.LoginIndex(conn, antik).owners("+5") == ["1 A"]


def _renamed(conn, monkeypatch, old="4.4.3 Валерий Геннадьевич", antik="4.4.3 Валерий Романович"):
    """Профиль переименовали в антике, в панели осталась прежняя запись с его id."""
    _row(conn, "4.4.3 Валерий Романович")
    _row(conn, old, action="", cid="C1", login="+2")
    db.set_status(conn, old, "logged_in")
    return old, Antik(monkeypatch, {"id": "P", "cloud_id": "C1", "name": antik})


def test_old_record_of_renamed_account_does_not_stop_replacement(conn, monkeypatch):
    old, a = _renamed(conn, monkeypatch)
    db.set_status(conn, "4.4.3 Валерий Романович", "profile_conflict")        # уже стоит остановленным
    a.run(conn)
    assert a.deleted == ["P"] and [c["name"] for c in a.created] == ["4.4.3 Валерий Романович"]
    assert db.get_account(conn, "4.4.3 Валерий Романович")["status"] == "replaced"
    assert db.get_account(conn, old)["status"] == "deleted"            # профиля у неё больше нет
    assert any("переименован" in e["detail"] for e in db.account_log(conn, old))
    assert any(old in e["detail"] for e in db.account_log(conn, "4.4.3 Валерий Романович"))


def test_old_record_is_closed_even_if_deletion_takes_two_passes(conn, monkeypatch):
    old, a = _renamed(conn, monkeypatch)
    a.sticky = True                                                    # удаление не подтвердилось
    a.run(conn)
    assert db.get_account(conn, "4.4.3 Валерий Романович")["action"] == "replace" and not a.created
    a.items = [p for p in a.items if p["id"] != "P"]                   # пропал позже сам
    a.run(conn)
    assert db.get_account(conn, old)["status"] == "deleted" and len(a.created) == 1


def test_account_with_live_profile_under_its_name_is_not_retired(conn, monkeypatch):
    """У «Геннадьевич» устарел только id: его собственный профиль в антике на месте."""
    old, a = _renamed(conn, monkeypatch)
    a.items.append({"id": "G", "name": old})
    a.run(conn)
    assert a.deleted == ["P"] and db.get_account(conn, old)["status"] == "logged_in"


def test_deleting_the_new_record_keeps_profile_of_the_old_one(conn, monkeypatch):
    """Лишнюю запись убирают, а не меняют: рабочий профиль прежней не трогаем."""
    _old, a = _renamed(conn, monkeypatch)
    conn.execute("UPDATE accounts SET action='delete' WHERE name='4.4.3 Валерий Романович'")
    assert a.run(conn)[0]["result"] == "profile_conflict" and a.deleted == []


def test_account_with_its_own_profile_is_not_a_renamed_one(conn, monkeypatch):
    _old, a = _renamed(conn, monkeypatch)
    db.set_profile_id(conn, "4.4.3 Валерий Романович", "Q")
    assert a.run(conn)[0]["result"] == "profile_conflict" and a.deleted == []


@pytest.mark.parametrize("change", [
    {"request": "requested"}, {"action": "replace"}, {"held_action": "replace"},
    {"status": "created"}, {"status": "requested"}, {"status": "fulfilled"}, {"status": "failed"},
    {"status": "flood_control"}, {"status": "captcha"}, {"status": "needs_2fa"},
    {"status": "vk_blocked"}, {"status": "retry_exhausted"}, {"status": "password_locked"}, {"status": "paused"},
    {"status": "error: x"}, {"status": "profile_conflict"}, {"status": "что-то новое"}])
def test_old_record_in_work_still_stops_replacement(conn, monkeypatch, change):
    old, a = _renamed(conn, monkeypatch)
    (field, value), = change.items()
    conn.execute(f"UPDATE accounts SET {field}=? WHERE name=?", (value, old))
    res = {r["name"]: r["result"] for r in a.run(conn)}
    assert res["4.4.3 Валерий Романович"] == "profile_conflict" and a.deleted == []


@pytest.mark.parametrize("old", [
    "4.4.2 Валерий Геннадьевич", "4.4.3 Виктор Геннадьевич", "4.4.3 Валерий",
    "4.4.3 Валерий Романович 2", "14.4.3 Валерий Геннадьевич", "Валерий Геннадьевич"])
def test_other_account_still_stops_replacement(conn, monkeypatch, old):
    _old, a = _renamed(conn, monkeypatch, old)
    assert a.run(conn)[0]["result"] == "profile_conflict" and a.deleted == []


def test_profile_with_old_name_in_antik_is_not_taken(conn, monkeypatch):
    """Имя в антике прежнее: это ещё не переименование, чей профиль — не знаем."""
    _old, a = _renamed(conn, monkeypatch, antik="4.4.3 Валерий Геннадьевич")
    a.run(conn)
    assert a.deleted == []


def test_old_record_is_not_closed_without_a_proxy(conn, monkeypatch):
    """Прокси нет нигде — замены не будет, и прежнюю запись не трогаем."""
    old, a = _renamed(conn, monkeypatch)
    conn.execute("UPDATE accounts SET proxy=''")
    assert a.run(conn)[0]["result"] == "no_profile" and a.deleted == []
    assert db.get_account(conn, old)["status"] == "logged_in"


def test_profile_left_without_folder_is_reported_with_antik_words(conn, caplog):
    """Антик не дал ни создать в папке, ни перенести — профиль остаётся локальным, но
    причина видна: в журнале аккаунта, в bot.log и у админов, одним сообщением."""
    for n in ("vk-1", "vk-2"):
        db.upsert_account(conn, acc(n, action="create"), now="T1")

    def create(cfg):
        if cfg.get("type") == "cloud":
            raise sp.undetectable.UndetectableError("cloud limit http://u:secret@1.2.3.4:80")
        return "L-" + cfg["name"]

    def refuse(ids, group=None):
        raise sp.undetectable.UndetectableError("Unknown group")
    with caplog.at_level("WARNING", logger="vkbot"):
        sp.process_actions(
            conn, apply=True, now="T2", cloud_group="GroupX", find_by_name=lambda n: [],
            create_profile=create, to_cloud=refuse, get_profile=lambda pid: {"id": pid},
            update_profile=lambda pid, cfg: None, delete_by_id=lambda pid: None,
            stop_profile=lambda pid: None, get_info=lambda pid: {}, notify=["1"])
    log = " ".join(str(e.get("detail")) for e in db.account_log(conn, "vk-1", 20))
    assert "не в папке «GroupX»" in log and "cloud limit" in log and "Unknown group" in log
    assert "secret" not in log and "secret" not in caplog.text and "[folder] vk-2" in caplog.text
    texts = [r[0] for r in conn.execute("SELECT text FROM notifications")]
    assert len(texts) == 1 and "vk-1" in texts[0] and "vk-2" in texts[0]
    assert texts[0].count("Unknown group") == 1
    assert db.get_account(conn, "vk-1")["profile_id"] == "L-vk-1"      # профиль не теряем


def test_profile_in_its_folder_is_not_reported(conn):
    _run_create(conn, lambda cfg: "PID",
                get_profile=lambda pid: {"cloud_id": "CID", "cloud_group": "GroupX"})
    assert not any("не в папке" in str(e.get("detail")) for e in db.account_log(conn, "vk-1", 20))


def test_name_from_antik_resumes_stopped_replacement(conn, monkeypatch):
    """Валерия переименовали в Романа: замена стоит, после «имя из антика» идёт сама."""
    from profiles import antik_names
    old, new = "5.1.1 Валерий Антонович", "5.1.1 Роман Антонович"
    _row(conn, old, cid="C1")
    a = Antik(monkeypatch, {"id": "P", "cloud_id": "C1", "name": new})
    a.run(conn)
    assert db.get_account(conn, old)["status"] == "profile_conflict" and not a.deleted
    profiles = [{"id": "P", "cloud_id": "C1", "name": new}]
    plan = antik_names.plan(conn, profiles)["rename"]
    assert plan == [{"name": old, "new": new, "resumes": True}]
    antik_names.take(conn, profiles, [(old, new)])
    a.run(conn)
    assert a.deleted == ["P"] and [c["name"] for c in a.created] == [new]
    assert db.get_account(conn, new)["status"] == "replaced" and not db.get_account(conn, old)
