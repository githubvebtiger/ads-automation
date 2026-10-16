"""Тесты ингеста и процессора замен — на :memory:-БД и инъекциях (без сети)."""

import sqlite3

import pytest

import db
import sync_profiles as sp


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    db.init(c)
    yield c
    c.close()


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
                             delete_by_name=lambda *a, **k: calls.append("del"))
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
        delete_by_name=lambda name, confirm=False: None,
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
        delete_by_name=lambda name, confirm=False: None,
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
        delete_by_name=lambda name, confirm=False: seq.append("del"),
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
        delete_by_name=lambda name, confirm=False: None,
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
        delete_by_name=lambda name, confirm=False: None,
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
        delete_by_name=lambda name, confirm=False: None,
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
        delete_by_name=lambda name, confirm=False: None,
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
        raise AssertionError("delete_by_name не должен вызываться, если профиля нет")
    res = sp.process_actions(
        conn, apply=True, now="T2",
        find_by_name=lambda name: [],                # профиля нет
        delete_by_name=must_not_call,
        stop_profile=lambda pid: None,
    )
    assert res[0]["result"] == "deleted"
    assert db.get_account(conn, "vk-1")["status"] == "deleted"
    assert db.get_account(conn, "vk-1")["action"] is None


def test_replace_deletes_duplicate_names_by_id(conn):
    """Два профиля с одним именем: удаляем ПО ID (не по имени), иначе застряли бы в error."""
    db.upsert_account(conn, acc("vk-1", action="replace"), now="T1")
    deleted_ids = []
    def by_name_boom(*a, **k):
        raise AssertionError("дубли имени — только delete_by_id")
    res = sp.process_actions(
        conn, apply=True, now="T2",
        find_by_name=lambda name: [{"id": "A", "status": "Available"},
                                   {"id": "B", "status": "Started"}],
        get_info=lambda pid: {},
        stop_profile=lambda pid: None,
        delete_by_name=by_name_boom,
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
        delete_by_name=lambda name, confirm=False: events.append(("del", name, confirm)),
    )
    assert events == [("stop", "PID"), ("del", "vk-1", True)]
    got = db.get_account(conn, "vk-1")
    assert got["status"] == "deleted" and got["action"] is None


def test_delete_not_started_skips_stop(conn):
    db.upsert_account(conn, acc("vk-1", action="delete"), now="T1")
    events = []
    sp.process_actions(
        conn, apply=True, now="T2",
        find_by_name=lambda name: [{"id": "PID", "status": "Available"}],
        stop_profile=lambda pid: events.append("stop"),
        delete_by_name=lambda name, confirm=False: events.append("del"),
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
        delete_by_name=lambda name, confirm=False: seq.append("del"),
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
        delete_by_name=lambda name, confirm=False: None,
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
        delete_by_name=lambda name, confirm=False: None,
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
        delete_by_name=lambda *a, **k: seq.append("del"),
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
        delete_by_name=lambda name, confirm=False: None,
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
        delete_by_name=lambda name, confirm=False: None,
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
        find_by_name=lambda name: [{"id": "OLD"}],
        get_info=lambda pid: {"cloud_group": "G"},
        delete_by_name=lambda name, confirm=False: None,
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
        delete_by_name=lambda name, confirm=False: None,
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
    assert len(looks) == 3      # поиск старого + удаление + ОДНА проверка после отказа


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
