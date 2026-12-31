"""Подключение ИИ-агента по MCP (/mcp): ключи, инструменты, ограничения."""

import base64
import json
import os

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient   # noqa: E402

from panel import agent_mcp                             # noqa: E402
from service import bot                                   # noqa: E402
from core import db                                    # noqa: E402
from panel import webauth                               # noqa: E402
from panel import webapp                                # noqa: E402

TOKEN = "123456:TEST_TOKEN_abcDEF"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    for env in ("TELEGRAM_ADMINS", "TELEGRAM_ISSUERS", "TELEGRAM_USERS"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setattr(bot, "ADMINS_FILE", tmp_path / "noadm.txt")
    monkeypatch.setattr(bot, "ISSUERS_FILE", tmp_path / "noiss.txt")
    monkeypatch.setattr(bot, "USERS_FILE", tmp_path / "nousr.txt")
    monkeypatch.setattr(webapp, "_bot_token", lambda: TOKEN)
    return TestClient(webapp.app, base_url="https://testserver")


def _admin():
    with db.connect() as c:
        db.set_role(c, "555", "admin")
    return {"X-Telegram-Init-Data": webauth.build_init_data(TOKEN, {"id": 555, "username": "boss"})}


def _key(client) -> str:
    r = client.post("/api/agent_keys/new", json={"label": "Grok"}, headers=_admin())
    assert r.status_code == 200
    return r.json()["key"]


def _rpc(client, key, method, params=None, mid=1, path="/mcp"):
    return client.post(path, json={"jsonrpc": "2.0", "id": mid, "method": method,
                                   "params": params or {}},
                       headers={"Authorization": f"Bearer {key}"} if key else {})


def _tool(client, key, name, args):
    r = _rpc(client, key, "tools/call", {"name": name, "arguments": args})
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    assert json.loads(res["content"][0]["text"]) == res["structuredContent"]
    return res["structuredContent"]


def test_key_is_shown_once_and_only_admin_manages_it(client):
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
    iss = {"X-Telegram-Init-Data": webauth.build_init_data(TOKEN, {"id": 777, "username": "i"})}
    assert client.post("/api/agent_keys/new", json={"label": "x"}, headers=iss).status_code == 403
    key = _key(client)
    assert key.startswith("ak_")
    items = client.get("/api/agent_keys", headers=_admin()).json()["items"]
    assert len(items) == 1 and items[0]["label"] == "Grok" and items[0]["hint"] == key[-4:]
    assert key not in json.dumps(items)                      # сам ключ больше не показываем
    with db.connect() as c:
        assert key not in json.dumps([dict(r) for r in c.execute("SELECT * FROM agent_keys")])


def test_without_valid_key_nothing_is_reachable(client):
    assert _rpc(client, "", "tools/list").status_code == 401
    assert _rpc(client, "ak_wrong", "tools/list").status_code == 401
    key = _key(client)
    assert _rpc(client, key, "tools/list").status_code == 200
    # и другими способами передать ключ
    assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                       headers={"X-API-Key": key}).status_code == 200
    # в адресе ключ не берём: адреса пишутся в логи
    assert client.post(f"/mcp/{key}", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}
                       ).status_code in (404, 405)
    # пачка сообщений — отказ: иначе лимит на вызов обходился бы
    batch = [{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in (1, 2)]
    assert client.post("/mcp", json=batch, headers={"X-API-Key": key}).status_code == 400
    kid = client.get("/api/agent_keys", headers=_admin()).json()["items"][0]["id"]
    assert client.post("/api/agent_keys/revoke", json={"id": kid}, headers=_admin()).status_code == 200
    assert _rpc(client, key, "tools/list").status_code == 401   # отозван — сразу не пускает


def test_handshake_and_tool_list(client):
    key = _key(client)
    init = _rpc(client, key, "initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                            "clientInfo": {"name": "grok", "version": "1"}}).json()
    assert init["result"]["protocolVersion"] == "2025-03-26"
    assert "tools" in init["result"]["capabilities"]
    note = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                       headers={"Authorization": f"Bearer {key}"})
    assert note.status_code == 202
    names = {t["name"] for t in _rpc(client, key, "tools/list").json()["result"]["tools"]}
    assert names == {"vk_profile_edit", "vk_profile_edit_retry", "vk_profile_edit_status", "employees", "create_request", "waiting_requests", "problems", "account_info", "account_data", "fulfill_requests",
                     "replace_credentials", "set_proxy", "set_vk_id", "take_antik_names", "retry_login", "restart_request",
                     "folders", "folder_profiles", "move_to_folder",
                     "vk_check_results", "find_accounts", "recent_events", "summary",
                     "vk_check_start", "vk_check_status", "vk_check_stop", "screenshots",
                     "cancel_my_requests"}
    # удалять агенту нечем, отменять — только свои заявки
    assert not any(w in n for n in names for w in ("delete", "remove"))
    assert [n for n in names if "cancel" in n] == ["cancel_my_requests"]
    assert client.get("/mcp", headers={"Authorization": f"Bearer {key}"}).status_code == 405


def test_agent_fulfills_request_and_account_info_has_no_passwords(client):
    with db.connect() as c:
        db.request_replacement(c, "1.1.3 Иван", requested_by="@ivan", requested_chat="900")
    key = _key(client)
    w = _tool(client, key, "waiting_requests", {})
    assert [i["name"] for i in w["items"]] == ["1.1.3 Иван"] and not w["items"][0]["has_credentials"]
    r = _tool(client, key, "fulfill_requests",
              {"items": [{"name": "1.1.3 Иван", "login": "79990001122:Секрет-1"},
                         {"name": "нет такой", "login": "79990001123", "password": "x"}]})
    assert r["done"] == ["1.1.3 Иван"] and r["no_request_or_incomplete"] == ["нет такой"]
    with db.connect() as c:
        acc = db.get_account(c, "1.1.3 Иван")
        log = db.account_log(c, "1.1.3 Иван")
    assert acc["action"] == "replace" and acc["vk_password"] == "Секрет-1"
    assert any(e["kind"] == "agent" and "Grok" in e["detail"] for e in log)   # видно, кто сделал
    info = _tool(client, key, "account_info", {"name": "1.1.3 Иван"})
    blob = json.dumps(info, ensure_ascii=False)
    assert info["has_credentials"] and "Секрет-1" not in blob and "79990001122" not in blob


def _data(client, key, *names, **kw):
    r = _tool(client, key, "account_data", {"names": list(names), **kw})
    return r, {i["name"]: i for i in r.get("items", [])}


def test_account_data_shows_everything_and_finds_mistakes(client, monkeypatch):
    good = "1.2.3.4:8000:usr:pwd"
    with db.connect() as c:
        for name, login, pwd, proxy in (("1.1.1 Иван", "+79990000001", "Пароль-1", good),
                                        ("1.1.2 Пётр", "79990000002", "p2", "5.6.7.8:8000:a:b"),
                                        ("1.1.3 Олег", "", "", ""),
                                        ("1.1.4 Лев", "+7 999 000-00-01", "p4", "мусор"),
                                        ("1.1.5 Глеб", "g@mail.ru", "p5", "9.9.9.9:1:a:b")):
            db.upsert_account(c, {"name": name, "vk_login": login, "vk_password": pwd, "proxy": proxy})
            db.set_folder(c, name, "Альва 1")
    monkeypatch.setattr(webapp.undetectable, "list_profiles", lambda timeout=None: [
        {"id": "p1", "name": "1.1.1  Иван", "folder": "Альва 1"},
        {"id": "p2", "name": "1.1.2 Пётр", "folder": "Альва 2"},
        {"id": "p5", "name": "1.1.5 Глеб", "folder": "Альва 1"}])
    infos = {"p1": {"proxy": "http://" + good}, "p2": {"proxy": "http://5.6.7.8:8000:a:OLD"}, "p5": {}}
    monkeypatch.setattr(webapp.undetectable, "get_profile_info", lambda pid, timeout=None: infos[pid])
    key = _key(client)
    r, by = _data(client, key, "1.1.1 иван", "1.1.2 Пётр", "1.1.3 Олег", "1.1.4 Лев", "1.1.5 Глеб", "нет")
    ivan = by["1.1.1 Иван"]
    assert (ivan["login"], ivan["password"], ivan["proxy"]) == ("+79990000001", "Пароль-1", good)
    assert ivan["antik"] == {"exists": True, "folder": "Альва 1", "proxy": good}
    assert ivan["problems"] == ["этот же логин записан у: 1.1.4 Лев"]
    assert by["1.1.2 Пётр"]["problems"] == ["на профиле в антике другой прокси, чем в панели",
                                            "папка в антике другая, чем в панели"]
    assert by["1.1.3 Олег"]["problems"] == ["нет логина", "нет пароля", "в панели нет прокси",
                                            "профиля нет в антике"]
    assert "прокси в панели в неверном формате" in by["1.1.4 Лев"]["problems"]
    assert by["1.1.5 Глеб"]["problems"] == ["на профиле в антике нет прокси"]
    assert r["not_in_panel"] == ["нет"] and not r["antik_not_answering"]
    # в замечаниях — слова, без самих данных
    assert not any(s in json.dumps([i["problems"] for i in r["items"]]) for s in ("pwd", "OLD", "7999"))
    with db.connect() as c:                                    # кто и когда смотрел — видно
        log = db.account_log(c, "1.1.1 Иван")
    seen = [e["detail"] for e in log if e["kind"] == "agent"]
    assert len(seen) == 1 and "посмотрел логин" in seen[0] and "Пароль-1" not in json.dumps(log)
    # остальные инструменты данных по-прежнему не отдают
    blob = json.dumps([_tool(client, key, "account_info", {"name": "1.1.1 Иван"}),
                       _tool(client, key, "find_accounts", {}), _tool(client, key, "recent_events", {})],
                      ensure_ascii=False)
    assert not any(s in blob for s in ("Пароль-1", "79990000001", "usr", "pwd"))


def test_account_data_without_mistakes_and_when_antik_is_slow_or_down(client, monkeypatch):
    proxy = "1.2.3.4:8000:usr:pwd"
    with db.connect() as c:
        for i in (1, 2):
            db.upsert_account(c, {"name": f"2.1.{i} Аня", "vk_login": f"+7999000001{i}",
                                  "vk_password": "p", "proxy": proxy})
    names = ("2.1.1 Аня", "2.1.2 Аня")
    monkeypatch.setattr(webapp.undetectable, "list_profiles", lambda timeout=None: [
        {"id": n, "name": n, "folder": "Альва 1"} for n in names])
    monkeypatch.setattr(webapp.undetectable, "get_profile_info",
                        lambda pid, timeout=None: {"proxy": "socks5://" + proxy})
    key = _key(client)
    r, by = _data(client, key, *names)
    assert r["with_problems"] == [] and all(i["ok"] for i in r["items"])
    assert by[names[0]]["same_proxy_as"] == [names[1]]          # общий прокси — не ошибка
    monkeypatch.setattr(agent_mcp, "DATA_WAIT", -1)             # время вышло
    r, by = _data(client, key, *names)
    assert r["not_compared_with_antik"] == list(names) and by[names[0]]["antik"] is None
    assert by[names[0]]["ok"] is None                           # не сверили — не «всё верно»

    def down(timeout=None):
        raise webapp.undetectable.UndetectableError("нет связи")
    monkeypatch.setattr(webapp.undetectable, "list_profiles", down)
    r, by = _data(client, key, *names)
    assert r["antik_not_answering"] and by[names[0]]["password"] == "p"
    r, _ = _data(client, key, *names, antik=False)              # не просили — антик не трогаем
    assert not r["antik_not_answering"] and r["not_compared_with_antik"] == []
    assert "не больше" in _data(client, key, *[f"n{i}" for i in range(81)])[0]["error"]


PNG = b"\x89PNG\r\n\x1a\n%s\x00\x00\x00\x00IEND\xaeB`\x82"


def _shots(client, key, **args):
    """Ответ screenshots: (текст, картинки байтами)."""
    res = _rpc(client, key, "tools/call", {"name": "screenshots", "arguments": args}).json()["result"]
    assert json.loads(res["content"][0]["text"]) == res["structuredContent"]
    assert "_images" not in res["structuredContent"]
    assert all(c["type"] == "image" and c["mimeType"] == "image/png" for c in res["content"][1:])
    return res["structuredContent"], [base64.b64decode(c["data"]) for c in res["content"][1:]]


def test_agent_sees_screenshots_of_the_account_only(client, monkeypatch, tmp_path):
    logs, edits = tmp_path / "logs", tmp_path / "logs" / "vk_edit"
    edits.mkdir(parents=True)
    monkeypatch.setattr(webapp, "LOGS_DIR", logs)
    monkeypatch.setattr(agent_mcp.vk_edit, "LOG_DIR", edits)
    with db.connect() as c:
        for n in ("1.1.3 Иван", "1.1.3 Иван Петров", "1.1.4 Олег"):
            db.upsert_account(c, {"name": n, "vk_login": "", "vk_password": ""})

    def put(folder, name, body, ts):
        (folder / name).write_bytes(PNG % body)
        os.utime(folder / name, (ts, ts))
    put(logs, "1.1.3 Иван_01_landing.png", b"in1", 1000)
    put(logs, "1.1.3 Иван_03_after_login.png", b"in3", 2000)
    put(logs, "1.1.3 Иван Петров_01_landing.png", b"alien", 9000)
    put(edits, "1_1_3_Иван_lang.png", b"lang", 3000)
    put(edits, "1_1_3_Иван_Петров_lang.png", b"alien", 9000)
    (edits / "1_1_3_Иван_lang.txt").write_text("vk/settings\ndialog Link an email", encoding="utf-8")
    (logs / "1.1.3 Иван_01_landing_dom.txt").write_text(
        "url=https://id.vk/auth?token=SECRET\nВход " + "я" * 9000, encoding="utf-8")
    (edits / "1_1_3_Иван_run.txt").write_text("log", encoding="utf-8")
    key = _key(client)

    d, img = _shots(client, key, name="1.1.3  иван")                 # без ids — самый свежий
    assert [s["id"] for s in d["shots"]] == ["vk_edit/lang", "login/03_after_login", "login/01_landing"]
    assert d["shown"] == ["vk_edit/lang"] and img == [PNG % b"lang"]
    assert "Link an email" in d["page_text"]["vk_edit/lang"]
    d, img = _shots(client, key, name="1.1.3 Иван", kind="login", last=4)
    assert d["shown"] == ["login/03_after_login", "login/01_landing"] and img == [PNG % b"in3", PNG % b"in1"]
    d, img = _shots(client, key, name="1.1.3 Иван", ids=["login/01_landing", "../../data/ads.db"])
    assert d["shown"] == ["login/01_landing"] and d["not_found"] == ["../../data/ads.db"]
    assert img == [PNG % b"in1"]
    text = d["page_text"]["login/01_landing"]                         # без токенов и не бесконечный
    assert "Вход" in text and "SECRET" not in text and len(text) == agent_mcp.SHOT_TEXT
    with db.connect() as c:        # после снимков была ещё одна правка: они к ней не относятся
        c.execute("INSERT INTO vk_edits(batch, name, params, status, result, started_at) "
                  "VALUES('b', '1.1.3 Иван', '{}', 'failed', '{}', '2026-12-26T10:00:00+00:00')")
    d, _ = _shots(client, key, name="1.1.3 Иван")
    assert d["shots"][0] == {**d["shots"][0], "id": "vk_edit/lang", "old": True} and "old" in d["note"]
    assert "old" not in d["shots"][1]                                 # у снимков входа — только время
    d, img = _shots(client, key, name="1.1.4 Олег")
    assert d["shots"] == [] and not img and "снимков нет" in d["note"]
    assert "в панели нет" in _tool(client, key, "screenshots", {"name": "нет такого"})["error"]


def test_screenshots_answer_stays_small_and_whole(client, monkeypatch, tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    monkeypatch.setattr(webapp, "LOGS_DIR", logs)
    monkeypatch.setattr(agent_mcp.vk_edit, "LOG_DIR", tmp_path / "none")
    monkeypatch.setattr(agent_mcp, "MAX_SHOTS_BYTES", 250)
    with db.connect() as c:
        db.upsert_account(c, {"name": "1.1.3 Иван", "vk_login": "", "vk_password": ""})
    for i, body in enumerate((PNG % (b"a" * 100), PNG % (b"b" * 100), b"\x89PNG half", PNG % (b"d" * 100))):
        f = logs / f"1.1.3 Иван_0{i}_x.png"
        f.write_bytes(body)
        os.utime(f, (9000 - i, 9000 - i))
    d, img = _shots(client, _key(client), name="1.1.3 Иван", last=4)
    assert d["shown"] == ["login/00_x", "login/01_x"] and sum(map(len, img)) <= 250
    assert len(img) == 2
    assert any("ещё пишется" in s for s in d["skipped"]) and any("отдельно" in s for s in d["skipped"])


def test_limits_and_only_failed_accounts_get_new_credentials(client):
    key = _key(client)
    many = [{"name": f"a{i}", "login": "7999", "password": "p"} for i in range(81)]
    assert "не больше 80" in _tool(client, key, "fulfill_requests", {"items": many})["error"]
    r = _tool(client, key, "fulfill_requests", {"items": many[:80]})      # 80 — можно
    assert "error" not in r and len(r["no_request_or_incomplete"]) == 80
    with db.connect() as c:
        db.upsert_account(c, {"name": "ok-acc", "vk_login": "+70000000001", "vk_password": "a"})
        db.upsert_account(c, {"name": "bad-acc", "vk_login": "+70000000002", "vk_password": "b"})
        db.set_status(c, "ok-acc", "logged_in")
        db.set_status(c, "bad-acc", "wrong_password")
    p = _tool(client, key, "problems", {})
    assert [i["name"] for i in p["items"]] == ["bad-acc"]
    r = _tool(client, key, "replace_credentials",
              {"items": [{"name": "ok-acc", "login": "79990000003", "password": "n"},
                         {"name": "bad-acc", "login": "79990000004", "password": "n"}]})
    assert r["done"] == ["bad-acc"] and r["refused_not_in_error_busy_or_has_request"] == ["ok-acc"]
    with db.connect() as c:
        assert db.get_account(c, "ok-acc")["vk_password"] == "a"          # рабочий не тронут


def test_tool_failure_is_an_answer_not_a_crash(client, monkeypatch):
    key = _key(client)
    monkeypatch.setitem(agent_mcp.TOOLS, "problems",
                        (lambda a, x: 1 / 0,) + agent_mcp.TOOLS["problems"][1:])
    r = _rpc(client, key, "tools/call", {"name": "problems", "arguments": {}}).json()["result"]
    assert r["isError"] and "ZeroDivisionError" in r["structuredContent"]["error"]
    assert _rpc(client, key, "nope").json()["error"]["code"] == -32601


def test_key_dies_with_admin_rights_of_its_issuer(client):
    key = _key(client)
    assert _rpc(client, key, "ping").status_code == 200
    with db.connect() as c:
        db.set_role(c, "555", "issuer")         # админа понизили
    bot._roles_cache_clear()
    assert _rpc(client, key, "ping").status_code == 401


def test_old_credentials_and_secrets_never_pass(client):
    with db.connect() as c:
        db.upsert_account(c, {"name": "1.1.4 Пётр", "vk_login": "+79990002233", "vk_password": "Old-1"})
        db.set_status(c, "1.1.4 Пётр", "logged_in")
        db.request_replacement(c, "1.1.4 Пётр", requested_by="@p", requested_chat="900")
        db.upsert_account(c, {"name": "x", "vk_login": "+70000000009", "vk_password": "q"})
        db.set_status(c, "x", "error: UndetectableError: proxy http://usr:pwd@1.2.3.4:8000 dead")
        db.log_event(c, "x", "error", "не встал прокси 1.2.3.4:8000:usr:pwd")
    key = _key(client)
    r = _tool(client, key, "fulfill_requests",
              {"items": [{"name": "1.1.4 Пётр", "login": "79990002233", "password": "Old-1"}]})
    assert r["done"] == [] and r["old_credentials_of_replaced_account"] == ["1.1.4 Пётр"]
    r = _tool(client, key, "fulfill_requests",
              {"items": [{"name": "1.1.4 Пётр", "login": "79990002233", "password": "New-2"}]})
    assert r["done"] == ["1.1.4 Пётр"]                       # тот же логин, новый пароль — можно
    blob = json.dumps(_tool(client, key, "problems", {}), ensure_ascii=False)
    assert "usr" not in blob and "pwd" not in blob and "UndetectableError" in blob


def test_retry_does_not_resume_a_deletion(client):
    with db.connect() as c:
        db.upsert_account(c, {"name": "d", "vk_login": "+70000000008", "vk_password": "q"})
        db.set_status(c, "d", "error: X")
        c.execute("UPDATE accounts SET held_action='delete' WHERE name='d'")
    key = _key(client)
    r = _tool(client, key, "retry_login", {"names": ["d"]})
    assert r["retried"] == [] and r["refused_deletion_pending_ask_human"] == ["d"]
    with db.connect() as c:
        assert not (db.get_account(c, "d")["action"] or "")
    assert _tool(client, key, "replace_credentials", {"items": [
        {"name": "d", "login": "79990000005", "password": "n"}]})["refused_not_in_error_busy_or_has_request"] == ["d"]


def test_agent_creates_request_on_default_employee_and_fulfills_it(client):
    with db.connect() as c:
        db.set_role(c, "901", "user")
        db.set_name(c, "901", "Рикардо Мартинес")
        db.set_role(c, "902", "user")
        db.set_name(c, "902", "Олег")
    key = _key(client)
    names = {i["name"] for i in _tool(client, key, "employees", {})["items"]}
    assert {"Рикардо Мартинес", "Олег"} <= names
    r = _tool(client, key, "create_request", {"accounts": [{"name": "2.1.1 Анна"}, {"name": "2.1.2 Вера"}],
                                              "reason": "бан за хук"})
    assert r["employee"] == "Рикардо Мартинес" and r["requested"] == ["2.1.1 Анна", "2.1.2 Вера"]
    with db.connect() as c:
        a = db.get_account(c, "2.1.1 Анна")
    assert a["request"] == "requested" and a["requested_chat"] == "901"
    assert a["reason"] == "other:бан за хук"                 # готовых причин нет: что написал, то и стоит
    tool = next(t for t in _rpc(client, key, "tools/list").json()["result"]["tools"] if t["name"] == "create_request")
    hint = tool["inputSchema"]["properties"]["reason"]
    assert "enum" not in hint and "хук" not in json.dumps(tool, ensure_ascii=False)
    # на другого — по имени; своя причина
    r = _tool(client, key, "create_request", {"accounts": [{"name": "2.1.3 Ия"}], "reason": "плановая",
                                              "employee": "олег"})
    assert r["employee"] == "Олег"
    with db.connect() as c:
        assert db.get_account(c, "2.1.3 Ия")["reason"] == "other:плановая"
    # неизвестный сотрудник и пустая причина — отказ без записи
    assert "не нашёл" in _tool(client, key, "create_request", {"accounts": [{"name": "2.1.4 Яна"}],
                                                              "reason": "бан", "employee": "Пётр"})["error"]
    assert "причина" in _tool(client, key, "create_request", {"accounts": [{"name": "2.1.4 Яна"}],
                                                             "reason": ""})["error"]
    with db.connect() as c:
        assert not db.get_account(c, "2.1.4 Яна")
    # созданную заявку агент тут же выдаёт
    f = _tool(client, key, "fulfill_requests", {"items": [{"name": "2.1.1 Анна", "login": "79991112233",
                                                          "password": "p1"}]})
    assert f["done"] == ["2.1.1 Анна"]


def test_existing_request_is_not_claimed_and_failed_with_request_goes_to_fulfill(client):
    with db.connect() as c:
        db.set_role(c, "901", "user")
        db.set_name(c, "901", "Рикардо")
        db.request_replacement(c, "3.1.1 Ли", requested_by="@r", requested_chat="901")
        db.set_status(c, "3.1.1 Ли", "wrong_password")
        db.request_replacement(c, "3.1.1 Ли", requested_by="@r", requested_chat="901")
    key = _key(client)
    r = _tool(client, key, "create_request", {"accounts": [{"name": "3.1.1 Ли"}], "reason": "бан"})
    assert r["requested"] == [] and r["already_open_or_in_work"] == ["3.1.1 Ли"]
    with db.connect() as c:
        assert not any(e["kind"] == "agent" for e in db.account_log(c, "3.1.1 Ли"))
    r = _tool(client, key, "replace_credentials",
              {"items": [{"name": "3.1.1 Ли", "login": "79990000077", "password": "z"}]})
    assert r["refused_not_in_error_busy_or_has_request"] == ["3.1.1 Ли"]


def test_agent_edits_vk_profile_with_auto_fields(client, monkeypatch, tmp_path):
    from vk import vk_edit
    from test_vk_edit import CITIES, JPG, _photos
    monkeypatch.setattr(vk_edit.runner, "wake", lambda: None)
    root = _photos(tmp_path)
    with db.connect() as c:
        db.set_setting(c, vk_edit.PHOTOS_SETTING, str(root))
        db.set_setting(c, vk_edit.CITY_SETTING, CITIES)
        for n, st in (("1.1.2 Илья Васильев", "logged_in"), ("1.1.5 Нет Входа", "wrong_password")):
            db.upsert_account(c, {"name": n, "vk_login": "l" + n[-3:], "vk_password": "p"})
            db.set_vk_id(c, n, "123456789")
            db.set_folder(c, n, "[Нокс] Альва 1")
            db.set_status(c, n, st)
    key = _key(client)
    r = _tool(client, key, "vk_profile_edit", {"items": [
        {"name": "1.1.2 Илья Васильев", "fio": "auto", "sex": "auto", "bday": "auto", "city": "auto",
         "photo": "auto", "private": True},
        {"name": "1.1.5 Нет Входа", "city": "Москва"}]})
    assert r["queued"] == ["1.1.2 Илья Васильев"] and "не вошёл" in r["refused"]["1.1.5 Нет Входа"]
    w = r["what"]["1.1.2 Илья Васильев"]
    assert w["fio"] == "Илья Васильев" and w["sex"] == "м" and w["bday"].endswith(".1993")
    assert w["city"] == "Ростов-на-Дону" and w["photo"] == "Нокс (Альва) — 1. Илья.jpg" and w["private"]
    with db.connect() as c:
        row = db.vk_edit_latest(c)["1.1.2 Илья Васильев"]
    p = row["params"]
    assert p["first"] == "Илья" and p["sex"] == "m" and p["bday_keep_year"] and p["private"]
    assert (vk_edit.files_root() / row["batch"] / p["photo"]).read_bytes() == JPG
    # повторно — уже в очереди; итог читается
    r = _tool(client, key, "vk_profile_edit", {"items": [{"name": "1.1.2 Илья Васильев", "city": "Москва"}]})
    assert "уже в очереди" in r["error"]
    s = _tool(client, key, "vk_profile_edit_status", {"names": ["1.1.2 Илья Васильев", "x"]})["items"]
    assert s["1.1.2 Илья Васильев"]["status"] == "queued" and s["x"]["status"] == "правки не было"
    # своё фото агент не подсунет: только из папки
    r = _tool(client, key, "vk_profile_edit", {"items": [{"name": "1.1.5 Нет Входа", "photo": "C:/x.jpg"}]})
    assert r["queued"] == 0


def test_vk_edit_rules_for_agent(client, monkeypatch):
    from vk import vk_edit
    monkeypatch.setattr(vk_edit.runner, "wake", lambda: None)
    with db.connect() as c:
        for n in ("3.1.1 Ли", "3.1.2 Анна Белова", "3.1.3 Вера Ким"):
            db.upsert_account(c, {"name": n, "vk_login": "l" + n[-3:], "vk_password": "p"})
            db.set_vk_id(c, n, "123456789")
            db.set_status(c, n, "logged_in")
        db.set_setting(c, vk_edit.PHOTOS_SETTING, "C:\\Секрет\\Фото")
    key = _key(client)
    r = _tool(client, key, "vk_profile_edit", {"items": [
        {"name": "3.1.1 Ли", "fio": "auto", "city": "Москва"},          # имя не разобрать — город всё равно
        {"name": "3.1.2 Анна Белова", "sex": "auto", "bday": "auto"},   # только пол и дата — не открываем
        {"name": "3.1.3 Вера Ким", "city": "Сочи"}, {"name": "3.1.3 Вера Ким", "city": "Омск"},
        {"name": "3.1.3 Вера Ким", "photo": "auto"}]})
    assert sorted(r["queued"]) == ["3.1.1 Ли", "3.1.3 Вера Ким"]
    assert r["what"]["3.1.3 Вера Ким"]["city"] == "Сочи" and "имя" in r["notes"]["3.1.1 Ли"][0]
    assert r["refused"]["3.1.2 Анна Белова"] == "нечего менять"
    assert any("повтор" in k for k in r["refused"])
    r = _tool(client, key, "vk_profile_edit", {"items": [{"name": "3.1.2 Анна Белова", "photo": "auto",
                                                         "city": "Тула"}]})
    blob = json.dumps(r, ensure_ascii=False)
    assert "фото не подобрано" in blob and "Секрет" not in blob      # путь на сервере не уходит


def test_agent_reasons_hide_url_tokens_and_paths():
    t = agent_mcp._why("см. https://oauth.vk.com/blank.html#access_token=abc123 и C:\\Program Files\\x\\y.png")
    assert "abc123" not in t and "Program" not in t and "https://oauth.vk.com/blank.html" in t


def _acc(c, name, folder, status, chat=""):
    db.upsert_account(c, {"name": name, "vk_login": "l" + name, "vk_password": "p"})
    db.set_status(c, name, status)
    c.execute("UPDATE accounts SET folder=?, requested_chat=? WHERE name=?", (folder, chat, name))


def test_agent_overview_find_events_summary(client):
    with db.connect() as c:
        db.set_role(c, "901", "user")
        db.set_name(c, "901", "Рикардо")
        _acc(c, "1.1.1 Ия", "[Нокс] Альва 1", "logged_in", "901")
        _acc(c, "1.1.2 Яна", "[Нокс] Альва 1", "wrong_password", "901")
        _acc(c, "1.10.1 Ира", "[Нокс] Альва 10", "wrong_password")
        db.log_event(c, "1.1.1 Ия", "tg_code", "код запросил 555")
    key = _key(client)
    r = _tool(client, key, "find_accounts", {"folder": "альва 1"})
    assert {i["name"] for i in r["items"]} == {"1.1.1 Ия", "1.1.2 Яна"}       # не «Альва 10»
    assert "vk_password" not in json.dumps(r) and "l1.1.1" not in json.dumps(r, ensure_ascii=False)
    r = _tool(client, key, "find_accounts", {"state": "problem", "employee": "Рикардо"})
    assert [i["name"] for i in r["items"]] == ["1.1.2 Яна"]
    assert _tool(client, key, "find_accounts", {"not_updated_hours": 5})["count"] == 0
    assert _tool(client, key, "find_accounts", {"updated_within_hours": 1})["count"] == 3
    e = _tool(client, key, "recent_events", {"hours": 1})
    assert e["summary"]["logged_in"] == 1 and sum(e["summary"]["new_errors"].values()) == 2
    assert not any(x["kind"].startswith("tg_") for x in e["events"])
    assert {x["name"] for x in _tool(client, key, "recent_events", {"folder": "Альва 10"})["events"]} \
        == {"1.10.1 Ира"}
    s = {g["name"]: g for g in _tool(client, key, "summary", {})["groups"]}
    assert s["[Нокс] Альва 1"]["ok"] == 1 and s["[Нокс] Альва 1"]["problem"] == 1
    s = {g["name"]: g for g in _tool(client, key, "summary", {"by": "employee"})["groups"]}
    assert s["Рикардо"]["total"] == 2


def test_agent_reads_vk_check_results(client, monkeypatch, tmp_path):
    from datetime import datetime, timedelta
    csv_path = tmp_path / "vk_check.csv"
    monkeypatch.setattr(agent_mcp, "CHECK_CSV", csv_path)
    key = _key(client)
    assert "не запускали" in _tool(client, key, "vk_check_results", {})["error"]
    now, old = datetime.now(), datetime.now() - timedelta(days=10)
    rows = [(old, "[Нокс] Альва 1", "1.1.1 Ия", "в бане", "", "p1"),
            (now - timedelta(hours=2), "[Нокс] Альва 1", "1.1.2 Яна", "ошибка", "UndetectableError", "p2"),
            (now, "[Нокс] Альва 1", "1.1.2 Яна", "в бане", "", "p2"),
            (now, "[Нокс] Альва 2", "1.2.1 Ира", "ошибка", "антик: cannot read C:\\Users\\x\\y", "p3")]
    lines = ["проверен;папка;аккаунт;итог;подробности;id профиля"] + \
        [";".join([r[0].isoformat(timespec="seconds"), *r[1:]]) for r in rows]
    csv_path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
    with db.connect() as c:
        _acc(c, "1.1.2 Яна", "[Нокс] Альва 1", "logged_in")
    r = _tool(client, key, "vk_check_results", {})
    assert r["counts_all_folders"] == {"в бане": 1, "ошибка": 1}           # старое и прежнее — не в счёт
    yana = next(i for i in r["items"] if i["name"] == "1.1.2 Яна")
    assert yana["result"] == "в бане" and yana["in_panel"] and not yana["open_request"]
    assert "Users" not in json.dumps(r, ensure_ascii=False)
    assert [i["name"] for i in _tool(client, key, "vk_check_results",
                                     {"result": "в бане", "folder": "Альва 1"})["items"]] == ["1.1.2 Яна"]


def test_agent_cancels_only_its_own_open_requests(client):
    with db.connect() as c:
        db.set_role(c, "901", "user")
        db.set_name(c, "901", "Рикардо")
    key = _key(client)
    _tool(client, key, "create_request", {"accounts": [{"name": "3.1.1 Ия"}, {"name": "3.1.2 Яна"}],
                                          "reason": "бан"})
    client.post("/api/request", json={"names": "3.1.3 Ира", "target": "901", "reason": "ban_hook"},
                headers=_admin())
    with db.connect() as c:
        assert db.get_account(c, "3.1.3 Ира")["request"] == "requested"
        c.execute("UPDATE accounts SET action='replace' WHERE name='3.1.2 Яна'")
    r = _tool(client, key, "cancel_my_requests", {"names": ["3.1.1 Ия", "3.1.2 Яна", "3.1.3 Ира", "нет"]})
    assert r["cancelled"] == ["3.1.1 Ия"]
    assert "работа" in r["refused"]["3.1.2 Яна"] and "не ты" in r["refused"]["3.1.3 Ира"]
    assert "нет" in r["refused"]["нет"]
    with db.connect() as c:
        assert db.get_account(c, "3.1.1 Ия")["status"] == "cancelled"
        assert db.get_account(c, "3.1.3 Ира")["request"] == "requested"
    # заявку, оформленную агентом, переоформил человек — уже не его
    _tool(client, key, "create_request", {"accounts": [{"name": "3.1.4 Ада"}], "reason": "бан"})
    with db.connect() as c:
        db.cancel_request(c, "3.1.4 Ада")
    client.post("/api/request", json={"names": "3.1.4 Ада", "target": "901", "reason": "ban_hook"},
                headers=_admin())
    assert "не ты" in _tool(client, key, "cancel_my_requests", {"names": ["3.1.4 Ада"]})["refused"]["3.1.4 Ада"]


def _repl(c, name):
    return [(r["ticket"], r["result"], bool(r["finished_at"])) for r in db.replacements_for(c, name)]


def test_agent_returns_the_request_its_new_one_displaced(client):
    with db.connect() as c:
        for chat, who in (("901", "Рикардо"), ("902", "Олег")):
            db.set_role(c, chat, "user")
            db.set_name(c, chat, who)
        for i, n in enumerate(("5.1.1 Ия", "5.1.2 Яна", "5.1.3 Ира", "5.1.4 Ада")):
            db.request_replacement(c, n, "Олег", "902", reason="other:старая", ticket="OLD", pos=i)
            db.set_proxy(c, n, "1.1.1.1:80:u:p")
            db.fulfill_request(c, n, f"7999000100{i}", "Pw-1")
            c.execute("UPDATE accounts SET action=NULL WHERE name=?", (n,))
            db.set_status(c, n, "captcha")
    key = _key(client)
    names = ["5.1.1 Ия", "5.1.2 Яна", "5.1.3 Ира"]
    made = _tool(client, key, "create_request", {"accounts": [{"name": n} for n in names], "reason": "бан"})
    assert made["replaced_unfinished_request"] == names
    client.post("/api/request", json={"names": "5.1.4 Ада", "target": "901", "reason": "ban_hook"},
                headers=_admin())
    _tool(client, key, "cancel_my_requests", {"names": ["5.1.2 Яна"]})      # сначала снял свою сам
    with db.connect() as c:
        db.save_draft(c, "5.1.3 Ира", "79990009999", "New-9")               # новые данные уже вписаны
    r = _tool(client, key, "restart_request", {"names": [*names, "5.1.4 Ада", "нет"]})
    assert r["restarted"] == ["5.1.1 Ия", "5.1.2 Яна"] and r["my_new_request_removed"] == ["5.1.1 Ия"]
    assert "fulfill_requests" in r["refused"]["5.1.3 Ира"] and "не ты" in r["refused"]["5.1.4 Ада"]
    assert "нет" in r["refused"]["нет"] and set(r["stopped_before_because"]) == {"5.1.1 Ия", "5.1.2 Яна"}
    assert "Pw-1" not in json.dumps(r) and "7999000" not in json.dumps(r)
    with db.connect() as c:
        for i, n in enumerate(names[:2]):
            a = db.get_account(c, n)
            assert (a["action"], a["request"], a["status"]) == ("replace", None, "fulfilled")
            assert (a["vk_login"], a["vk_password"]) == (f"7999000100{i}", "Pw-1")
            assert (a["requested_chat"], a["reason"]) == ("902", "other:старая")
            rows = _repl(c, n)
            assert rows[0][1] == "cancelled" and rows[1] == ("OLD", None, False)   # активна одна
            assert db.latest_requests(c)[n]["ticket"] == "OLD"
        states = {m["ticket"]: {x["name"]: bot._ticket_state(x) for x in m["rows"]}
                  for m in db.ticket_msgs_open(c)}
        assert states["OLD"]["5.1.1 Ия"] == "work" and states["OLD"]["5.1.3 Ира"] == "moved"
        db.set_status(c, "5.1.1 Ия", "logged_in")
        assert _repl(c, "5.1.1 Ия")[1] == ("OLD", "logged_in", True)
    again = _tool(client, key, "restart_request", {"names": names[:2]})["refused"]
    assert set(again) == {"5.1.1 Ия", "5.1.2 Яна"}                         # повтор ничего не портит


def test_agent_restarts_stopped_and_reopens_cancelled_request(client):
    with db.connect() as c:
        db.set_role(c, "902", "user")
        db.set_name(c, "902", "Олег")
        for n in ("6.1.1 Ия", "6.1.2 Яна"):
            db.request_replacement(c, n, "Олег", "902", reason="other:старая", ticket="T6")
        db.fulfill_request(c, "6.1.1 Ия", "79990002001", "Pw-1")
        c.execute("UPDATE accounts SET action=NULL, held_action='replace' WHERE name='6.1.1 Ия'")
        db.set_status(c, "6.1.1 Ия", "paused")
        db.cancel_request(c, "6.1.2 Яна")
        db.upsert_account(c, {"name": "6.1.3 Ира", "vk_login": "79990002003", "vk_password": "q"})
        db.set_status(c, "6.1.3 Ира", "error: X")
        c.execute("UPDATE accounts SET held_action='delete' WHERE name='6.1.3 Ира'")
    key = _key(client)
    r = _tool(client, key, "restart_request", {"names": ["6.1.1 Ия", "6.1.2 Яна", "6.1.3 Ира"]})
    assert r["restarted"] == ["6.1.1 Ия"] and r["reopened_waiting_for_credentials"] == ["6.1.2 Яна"]
    assert "удаление" in r["refused"]["6.1.3 Ира"] and r["my_new_request_removed"] == []
    with db.connect() as c:
        assert db.get_account(c, "6.1.1 Ия")["action"] == "replace"
        a = db.get_account(c, "6.1.2 Яна")
        assert (a["request"], a["status"], a["requested_chat"]) == ("requested", "requested", "902")
        assert _repl(c, "6.1.2 Яна") == [("T6", None, False)]              # та же заявка, не вторая
    # открыл агент — он же может и снова отменить
    assert _tool(client, key, "cancel_my_requests", {"names": ["6.1.2 Яна"]})["cancelled"] == ["6.1.2 Яна"]


def test_restart_refuses_when_the_old_login_went_to_another_account(client):
    with db.connect() as c:
        db.set_role(c, "901", "user")
        db.set_name(c, "901", "Рикардо")
        db.request_replacement(c, "7.1.1 Ия", "Рикардо", "901", ticket="T7")
        db.fulfill_request(c, "7.1.1 Ия", "79990003001", "Pw-1")
        c.execute("UPDATE accounts SET action=NULL WHERE name='7.1.1 Ия'")
        db.set_status(c, "7.1.1 Ия", "captcha")
    key = _key(client)
    _tool(client, key, "create_request", {"accounts": [{"name": "7.1.1 Ия"}], "reason": "бан"})
    with db.connect() as c:
        db.set_proxy(c, "7.1.1 Ия", "1.1.1.1:80:u:p")
        db.upsert_account(c, {"name": "7.1.2 Яна", "vk_login": "79990003001", "vk_password": "Pw-1"})
        db.set_status(c, "7.1.2 Яна", "logged_in")
    r = _tool(client, key, "restart_request", {"names": ["7.1.1 Ия"]})
    assert "другому" in r["refused"]["7.1.1 Ия"] and r["restarted"] == []
    with db.connect() as c:                                                 # новая заявка цела
        assert db.get_account(c, "7.1.1 Ия")["request"] == "requested"
        assert [x[1] for x in _repl(c, "7.1.1 Ия")] == [None, "superseded"]


def test_agent_review_fixes_for_overview(client, monkeypatch, tmp_path):
    from datetime import datetime, timedelta
    with db.connect() as c:
        db.set_role(c, "901", "user")
        db.set_name(c, "901", "Рикардо")
        _acc(c, "2.1.1 Ия", "F", "logged_in")
        _acc(c, "12.1.1 Яна", "F", "logged_in")
        _acc(c, "2.1.2 Ира", "F", "error: UndetectableError: x")
        db.set_status(c, "2.1.2 Ира", "wrong_password")
        db.set_status(c, "2.1.2 Ира", "error: UndetectableError: y")
    key = _key(client)
    assert {i["name"] for i in _tool(client, key, "find_accounts", {"name": "2.1."})["items"]} == \
        {"2.1.1 Ия", "2.1.2 Ира"}
    errs = _tool(client, key, "recent_events", {})["summary"]["new_errors"]
    assert any("UndetectableError" in k and v == 1 for k, v in errs.items())   # аккаунт, а не события
    # ключ с той же подписью не отменит чужую заявку агента
    other = _key(client)
    _tool(client, key, "create_request", {"accounts": [{"name": "4.1.1 Ада"}], "reason": "бан"})
    assert "не ты" in _tool(client, other, "cancel_my_requests", {"names": ["4.1.1 Ада"]})["refused"]["4.1.1 Ада"]
    assert _tool(client, key, "cancel_my_requests", {"names": ["4.1.1 Ада"]})["cancelled"] == ["4.1.1 Ада"]
    s = {g["name"]: g for g in _tool(client, key, "summary", {})["groups"]}
    assert s["(без папки)"]["cancelled"] == 1                         # отменённый не пропал
    assert _tool(client, key, "find_accounts", {"state": "cancelled"})["count"] == 1
    # бан старого профиля не висит рядом со свежим итогом; заявка после проверки — помечена
    csv_path = tmp_path / "vk_check.csv"
    monkeypatch.setattr(agent_mcp, "CHECK_CSV", csv_path)
    t0 = datetime.now() - timedelta(hours=3)
    rows = [(t0, "F", "2.1.1 Ия", "в бане", "", "old"), (t0 + timedelta(hours=1), "F", "2.1.1 Ия", "активен", "", "new"),
            (t0, "F", "4.1.1 Ада", "в бане", "", "p9")]
    csv_path.write_text("\n".join(["проверен;папка;аккаунт;итог;подробности;id профиля"] +
                                  [";".join([r[0].isoformat(timespec="seconds"), *r[1:]]) for r in rows]) + "\n",
                        encoding="utf-8-sig")
    r = {i["name"]: i for i in _tool(client, key, "vk_check_results", {})["items"]}
    assert r["2.1.1 Ия"]["result"] == "активен" and not r["2.1.1 Ия"]["request_after_check"]
    assert r["4.1.1 Ада"]["request_after_check"]


def test_namesakes_in_a_batch_share_one_photo(client, monkeypatch, tmp_path):
    """Тёзки в пачке (одно имя, разные отчества) получают одно фото — так и задумано."""
    from vk import vk_edit
    from test_vk_edit import _photos
    monkeypatch.setattr(vk_edit.runner, "wake", lambda: None)
    root = _photos(tmp_path)
    names = ("1.1.1 Илья Михайлович", "1.1.2 Илья Васильевич", "1.1.3 Илья Петрович")
    with db.connect() as c:
        db.set_setting(c, vk_edit.PHOTOS_SETTING, str(root))
        for n in names:
            db.upsert_account(c, {"name": n, "vk_login": "l" + n[:5], "vk_password": "p"})
            db.set_vk_id(c, n, "123456789")
            db.set_folder(c, n, "[Нокс] Альва 1")
            db.set_status(c, n, "logged_in")
    key = _key(client)
    r = _tool(client, key, "vk_profile_edit", {"items": [{"name": n, "photo": "auto"} for n in names]})
    assert sorted(r["queued"]) == sorted(names) and not r["notes"]
    assert {w["photo"] for w in r["what"].values()} == {"Нокс (Альва) — 1. Илья.jpg"}
    assert sorted(r["same_photo"]["Нокс (Альва) — 1. Илья.jpg"]) == sorted(names)


def test_agent_repeats_a_vk_edit_that_did_not_finish(client, monkeypatch, tmp_path):
    from vk import vk_edit
    from test_vk_edit import JPG, _photos
    monkeypatch.setattr(vk_edit.runner, "wake", lambda: None)
    root = _photos(tmp_path)
    ilya, names = "1.1.2 Илья Васильев", ["5.1.%d Ия Ким" % i for i in range(1, 8)]
    part, whole, broke, busy, out, never, moved = names
    with db.connect() as c:
        db.set_setting(c, vk_edit.PHOTOS_SETTING, str(root))
        for n in (ilya, *names):
            db.upsert_account(c, {"name": n, "vk_login": "l" + n[:5], "vk_password": "p"})
            db.set_vk_id(c, n, "123456789")
            db.set_folder(c, n, "[Нокс] Альва 1")
            db.set_status(c, n, "logged_in")
    key = _key(client)
    fields = {"fio": "Ия Ким", "sex": "ж", "bday": "05.06.1993", "city": "Омск"}

    def finish(n, status, result):
        with db.connect() as c:
            e = db.vk_edit_latest(c)[n]
            db.vk_edit_finish(c, e["id"], status, result, now="2026-12-30T10:00:00+00:00")
        return e
    _tool(client, key, "vk_profile_edit", {"items": [
        {"name": ilya, "fio": "auto", "bday": "auto", "photo": "auto"},
        *({"name": n, **fields} for n in names if n != never)]})
    # фото и дата не вышли: их и повторяем, имя (на проверке) и закрытие — нет
    old = finish(ilya, "partial", {"stage": "steps", "done": ["private"], "pending": ["name"],
                                   "failed": {"bday": "x", "photo": "y"}, "message": "VK не дал сохранить"})
    finish(part, "partial", {"stage": "steps", "done": ["name", "sex", "bday", "private"], "pending": [],
                             "failed": {"city": "z"}, "message": "город: z"})
    finish(whole, "ok", {"stage": "steps", "done": ["name", "sex", "bday", "city", "private"]})
    finish(broke, "failed", {"stage": "steps", "message": "оборвалась"})
    finish(out, "skipped", {"stage": "preflight", "done": [], "message": "разлогинен"})
    finish(moved, "ok", {"stage": "steps", "done": ["name", "sex", "bday", "city", "private"]})
    with db.connect() as c:
        db.set_status(c, out, "wrong_password")
        c.execute("INSERT INTO replacements(name, requested_at, finished_at, result) VALUES(?,?,?,?)",
                  (moved, "2026-12-30T11:00:00+00:00", "2026-12-30T12:00:00+00:00", "logged_in"))
    r = _tool(client, key, "vk_profile_edit_retry", {"names": [ilya, *names, "нет такого"]})
    assert sorted(r["queued"]) == sorted([ilya, part, broke, moved])
    assert r["what"][part] == {"city": "Омск"}
    assert sorted(r["what"][ilya]) == ["bday", "photo"]
    assert r["what"][broke]["fio"] == "Ия Ким" and r["what"][broke]["private"]
    assert r["what"][moved]["city"] == "Омск" and r["what"][moved]["fio"] == "Ия Ким"   # страница другая
    assert sorted(r["already_done_not_repeated"][ilya]) == ["name", "private"]
    assert r["failed_before_because"][part] == "город: z"
    assert "сделана" in r["refused"][whole] and "уже в очереди" in r["refused"][busy]
    assert "не вошёл" in r["refused"][out] and "прошлой правки нет" in r["refused"][never]
    assert r["refused"]["нет такого"] == "нет в панели"
    with db.connect() as c:
        row = db.vk_edit_latest(c)[ilya]
        assert any("повторил" in (e.get("detail") or "") for e in db.account_log(c, ilya))
    p = row["params"]
    assert row["batch"] != old["batch"] and vk_edit.steps_of(p) == ["bday", "photo"]
    assert p["bday"] == old["params"]["bday"] and p["bday_keep_year"]      # та же дата, не новая
    assert (vk_edit.files_root() / row["batch"] / p["photo"]).read_bytes() == JPG
    # уже сделанное — только по просьбе
    r = _tool(client, key, "vk_profile_edit_retry", {"names": [whole], "all_fields": True})
    assert r["queued"] == [whole] and len(r["what"][whole]) == 5


def test_repeated_vk_edit_never_doubles_or_swaps_the_photo(client, monkeypatch, tmp_path):
    from vk import vk_edit
    from test_vk_edit import _photos
    monkeypatch.setattr(vk_edit.runner, "wake", lambda: None)
    root = _photos(tmp_path)
    cut, swapped, both = "1.1.2 Илья Васильев", "1.1.3 Илья Котов", "1.1.4 Илья Жуков"
    with db.connect() as c:
        db.set_setting(c, vk_edit.PHOTOS_SETTING, str(root))
        for n in (cut, swapped, both):
            db.upsert_account(c, {"name": n, "vk_login": "l" + n[:5], "vk_password": "p"})
            db.set_vk_id(c, n, "123456789")
            db.set_folder(c, n, "[Нокс] Альва 1")
            db.set_status(c, n, "logged_in")
        base = {"photo": "001.jpg", "photo_label": "Нокс (Альва) — 1. Илья.jpg"}
        for n, params, res in (
                (cut, {**base, "city": "Омск"}, {"stage": "steps", "message": "не ответил вовремя"}),
                (swapped, {**base, "photo_label": "своё.jpg"}, {"stage": "preflight", "message": "занят"}),
                (both, {**base, "photo_label": "своё.jpg", "city": "Омск"},
                 {"stage": "preflight", "message": "занят"})):
            db.vk_edit_finish(c, db.vk_edit_add(c, "b", [(n, params)])[0], "failed", res)
    r = _tool(client, _key(client), "vk_profile_edit_retry", {"names": [cut, swapped, both]})
    assert r["what"] == {cut: {"city": "Омск"}, both: {"city": "Омск"}}
    assert "могло уже встать" in r["notes"][cut][0] and "прежнего фото" in r["notes"][both][0]
    assert "прежнего фото" in r["refused"][swapped]


def test_agent_replaces_its_own_queued_vk_edit(client, monkeypatch):
    from vk import vk_edit
    monkeypatch.setattr(vk_edit.runner, "wake", lambda: None)
    names = ("5.1.1 Ия Ким", "5.1.2 Яна Ли", "5.1.3 Ада Хо")
    with db.connect() as c:
        for n in names:
            db.upsert_account(c, {"name": n, "vk_login": "l" + n[:5], "vk_password": "p"})
            db.set_vk_id(c, n, "123456789")
            db.set_status(c, n, "logged_in")
    key = _key(client)
    assert len(_tool(client, key, "vk_profile_edit",
                     {"items": [{"name": n, "city": "Москва"} for n in names[:2]]})["queued"]) == 2
    with db.connect() as c:                     # третью правку ставил человек
        db.vk_edit_add(c, "manual", [(names[2], {"city": "Омск"})], by="555")
    st = _tool(client, key, "vk_profile_edit_status", {"names": list(names)})
    assert st["queue_length"] == 3 and st["items"][names[1]]["ahead_in_queue"] == 1
    # без флага — «уже в очереди»
    r = _tool(client, key, "vk_profile_edit", {"items": [{"name": names[0], "city": "Сочи"}]})
    assert "уже в очереди" in r["error"]
    with db.connect() as c:
        db.vk_edit_start(c, db.vk_edit_next(c)["id"])      # первая уже идёт
    r = _tool(client, key, "vk_profile_edit", {"replace_queued": True, "items": [
        {"name": n, "city": "Сочи"} for n in names]})
    assert r["queued"] == [names[1]] and r["replaced_old_queued"] == [names[1]]
    assert "идёт" in r["notes"][names[0]][0] and "не ты" in r["notes"][names[2]][0]
    with db.connect() as c:
        latest = db.vk_edit_latest(c)
        assert latest[names[1]]["params"]["city"] == "Сочи" and latest[names[1]]["status"] == "queued"
        assert latest[names[2]]["params"]["city"] == "Омск"          # чужую не тронули
        assert c.execute("SELECT COUNT(*) FROM vk_edits WHERE name=? AND status='cancelled'",
                         (names[1],)).fetchone()[0] == 1


def test_replace_keeps_old_edit_when_new_one_cannot_be_queued(client, monkeypatch):
    from vk import vk_edit
    monkeypatch.setattr(vk_edit.runner, "wake", lambda: None)
    names = ("6.1.1 Ия Ким", "6.1.2 Яна Ли", "6.1.3 Ада Хо")
    with db.connect() as c:
        for n in names:
            db.upsert_account(c, {"name": n, "vk_login": "l" + n[:5], "vk_password": "p"})
            db.set_vk_id(c, n, "123456789")
            db.set_status(c, n, "logged_in")
    key = _key(client)
    _tool(client, key, "vk_profile_edit", {"items": [{"name": n, "city": "Москва"} for n in names]})
    with db.connect() as c:
        db.set_status(c, names[0], "captcha")                        # первый выпал из входа
        db.vk_edit_add(c, "manual", [(names[2], {"city": "Омск"})], by="555")   # у третьего ещё и чужая
    r = _tool(client, key, "vk_profile_edit", {"replace_queued": True, "items": [
        {"name": n, "city": "Сочи"} for n in names]})
    assert r["queued"] == [names[1]] and r["replaced_old_queued"] == [names[1]]
    with db.connect() as c:
        q = {(row["name"], json.loads(row["params"])["city"], row["created_by"]) for row in
             c.execute("SELECT name, params, created_by FROM vk_edits WHERE status='queued'")}
    agent = next(by for n, _, by in q if n == names[1])
    assert (names[0], "Москва", agent) in q                          # не встала новая — осталась старая
    assert (names[2], "Москва", agent) in q and (names[2], "Омск", "555") in q
    assert (names[1], "Сочи", agent) in q


def test_agent_edit_closes_profile_by_default(client, monkeypatch):
    from vk import vk_edit
    monkeypatch.setattr(vk_edit.runner, "wake", lambda: None)
    names = ("7.1.1 Ия Ким", "7.1.2 Яна Ли", "7.1.3 Ада Хо")
    with db.connect() as c:
        for n in names:
            db.upsert_account(c, {"name": n, "vk_login": "l" + n[:5], "vk_password": "p"})
            db.set_vk_id(c, n, "123456789")
            db.set_status(c, n, "logged_in")
    key = _key(client)
    _tool(client, key, "vk_profile_edit", {"items": [
        {"name": names[0], "city": "Москва"},
        {"name": names[1], "city": "Москва", "private": False},
        {"name": names[2], "private": True}]})
    with db.connect() as c:
        got = {r["name"]: json.loads(r["params"]) for r in c.execute("SELECT name, params FROM vk_edits")}
    assert got[names[0]].get("private") is True
    assert not got[names[1]].get("private")
    assert got[names[2]] == {"private": True} or (got[names[2]].get("private") and "city" not in got[names[2]])


def test_set_proxy_answers_with_warnings_while_antik_is_slow(client, monkeypatch):
    import threading
    with db.connect() as c:
        for n in ("1.2.3 A", "4.5.6 B"):
            db.upsert_account(c, {"name": n})
        db.set_proxy(c, "4.5.6 B", "9.9.9.9:80:u:p")
    key, go, args = _key(client), threading.Event(), {"items": [
        {"name": "1.2.3 A", "proxy": "9.9.9.9:80:u:p"}, {"name": "нет", "proxy": "1.1.1.1:80:u:p"}]}

    def slow(pairs, ptype):
        go.wait(10)
        return [n for n, _ in pairs], False
    monkeypatch.setattr(webapp, "_apply_profile_proxies", slow)
    monkeypatch.setattr(agent_mcp, "PROXY_WAIT", 0.05)
    r = _tool(client, key, "set_proxy", args)
    assert r["done"] == ["1.2.3 A"] == r["still_applying_to_profiles"]
    assert r["not_in_panel"] == ["нет"] 
    same = r["same_proxy_as_others"]
    assert [(s["name"], s["proxy"]) for s in same] == [("1.2.3 A", "9.9.9.9:80")]
    assert same[0]["also_on"][0]["name"] == "4.5.6 B" and same[0]["also_on"][0]["same_login_password"]
    assert "u:p" not in json.dumps(r)                        # логин и пароль прокси не отдаём
    assert r["saved_but_not_applied_to_profile"] == []
    go.set()
    for t in threading.enumerate():
        if t.name == "agent-proxy":
            t.join(10)
    log = _tool(client, key, "account_info", {"name": "1.2.3 A"})["log"]
    assert any("не встал" in x for x in log)                  # опоздавшая неудача видна агенту
    # антик ответил вовремя — итог сразу в ответе
    monkeypatch.setattr(agent_mcp, "PROXY_WAIT", 10)
    r = _tool(client, key, "set_proxy", args)
    assert r["saved_but_not_applied_to_profile"] == ["1.2.3 A"]
    assert r["still_applying_to_profiles"] == []


def _antik(monkeypatch, profiles, refuse=()):
    """Антик с папками: tocloud и update {group} переносят, refuse — отклоняет."""
    from core import undetectable
    moves = []

    def put(pid, group):
        if pid in refuse:
            raise undetectable.UndetectableError("cloud limit reached")
        moves.append((pid, group))
        next(p for p in profiles if p["id"] == pid)["cloud_group"] = group
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [dict(p) for p in profiles])
    monkeypatch.setattr(undetectable, "list_group_names", lambda: ["[Рилликс] 2", "[Рилликс] 3"])
    monkeypatch.setattr(undetectable, "to_cloud", lambda ids, group=None: put(ids[0], group))
    monkeypatch.setattr(undetectable, "update_profile", lambda pid, cfg: put(pid, cfg["group"]))
    return moves


def test_agent_moves_local_profiles_to_their_folder(client, monkeypatch):
    with db.connect() as c:
        for n, f in (("1 A", "[Рилликс] 2"), ("2 B", "[Рилликс] 2"), ("3 C", "[Рилликс] два"),
                     ("4 D", "[Рилликс] 2"), ("5 E", "[Рилликс] 2"), ("6 F", "[Рилликс] 2"),
                     ("7 G", "[Рилликс] 2")):
            db.upsert_account(c, {"name": n})
            db.set_folder(c, n, f, guess=n == "6 F")
        c.execute("UPDATE accounts SET action='replace' WHERE name='5 E'")
    moves = _antik(monkeypatch, [
        {"id": "P1", "name": "1 A"}, {"id": "P2", "name": "2 B"}, {"id": "P3", "name": "3 C"},
        {"id": "P4", "name": "4 D", "cloud_id": "C4", "cloud_group": "[Фред] 1"},
        {"id": "P5", "name": "5 E"}, {"id": "P6", "name": "6 F"}], refuse=("P2",))
    key = _key(client)
    args = {"names": ["1 A", "2 B", "3 C", "4 D", "5 E", "6 F", "7 G", "нет"]}
    r = _tool(client, key, "move_to_folder", args)
    assert r["moved"] == ["1 A"] and moves == [("P1", "[Рилликс] 2")]
    assert "cloud limit reached" in r["failed"]["2 B"]                # слова антика
    assert r["saved_for_future_profile"] == ["7 G"]                   # профиля ещё нет
    assert "нет" in r["refused"]["3 C"] and "[Рилликс] 2" in r["refused"]["3 C"]     # похожая папка
    assert "[Фред] 1" in r["refused"]["4 D"]                          # из чужой папки — не молча
    assert set(r["refused"]) == {"3 C", "4 D", "5 E", "6 F", "нет"}
    log = " ".join(_tool(client, key, "account_info", {"name": "2 B"})["log"])
    assert "cloud limit reached" in log
    # повтор безопасен; из названной папки — переносим
    r = _tool(client, key, "move_to_folder", {"names": ["1 A", "4 D"], "from_folder": "[Фред] 1"})
    assert r["already_there"] == ["1 A"] and r["moved"] == ["4 D"]
    assert _tool(client, key, "folders", {"query": "рилликс"})["items"] == [
        {"name": "[Рилликс] 2", "profiles": 2}, {"name": "[Рилликс] 3", "profiles": 0}]


def test_agent_move_never_unlocks_and_does_not_hang(client, monkeypatch):
    import threading
    from core import undetectable
    with db.connect() as c:
        db.upsert_account(c, {"name": "1 A"})
        db.set_folder(c, "1 A", "[Рилликс] 2")
    moves = _antik(monkeypatch, [{"id": "P1", "name": "1 A", "status": "Locked"}])
    monkeypatch.setattr(undetectable, "unlock_profile", lambda pid: pytest.fail("замок снимает человек"))
    key, args = _key(client), {"names": ["1 A"]}
    assert "залочен" in _tool(client, key, "move_to_folder", args)["failed"]["1 A"] and moves == []
    go, listed = threading.Event(), undetectable.list_profiles
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: go.wait(10) and listed())
    monkeypatch.setattr(agent_mcp, "MOVE_WAIT", 0.05)
    assert _tool(client, key, "move_to_folder", args)["still_moving"] == ["1 A"]
    assert "ещё идёт" in _tool(client, key, "move_to_folder", args)["error"]
    go.set()
    for t in threading.enumerate():
        if t.name == "agent-move":
            t.join(10)
    assert not agent_mcp._moving.locked()


def test_agent_sees_folder_contents_and_where_the_missing_went(client, monkeypatch, tmp_path):
    g = "[Гоблин] Демвос "
    slots = [f"{a}.{b}.{c}" for a in (1, 2) for b in (1, 2) for c in (1, 2, 3)]
    profiles = [{"id": f"S{f}-{s}", "name": f"{s} Сосед{f}", "cloud_group": g + str(f)}
                for f in (1, 3, 4) for s in slots]
    lost = {"1.1.2", "2.2.3", "2.1.1", "1.2.1"}       # дырка, последний, удалённый, без следов
    profiles += [{"id": f"D-{s}", "name": f"{s}  Имя", "cloud_group": g + "2"}
                 for s in slots if s not in lost]
    profiles += [{"id": "L1", "name": "1.1.2 Анна"},                               # остался без папки
                 {"id": "L2", "name": "2.2.3 Пётр", "cloud_group": "[Фред] 1"}]    # уехал
    moves = _antik(monkeypatch, profiles)
    csv_file = tmp_path / "vk_check.csv"
    csv_file.write_text("проверен;папка;аккаунт;итог;подробности;id профиля\n"
                        f"2026-12-01T10:00:00;{g}2;2.2.3 Пётр;активен;;L2\n"
                        f"2026-12-01T10:00:00;{g}2;1.1.1 Старое;активен;;X\n", encoding="utf-8-sig")
    monkeypatch.setattr(agent_mcp, "CHECK_CSV", csv_file)
    with db.connect() as c:
        for n in ("1.1.2 Анна", "2.1.1 Олег", "2.1.2 Имя"):
            db.upsert_account(c, {"name": n, "vk_login": "+79990001122", "vk_password": "sEcret1"})
            db.set_folder(c, n, g + "2")
        db.log_event(c, "2.1.1 Олег", "note", "профиль создан, но не в папке")
    key = _key(client)
    r = _tool(client, key, "folder_profiles", {"folder": "демвос 2"})
    assert r["folder"] == g + "2" and r["count"] == 8 == len(r["names"])
    assert r["names"][0] == "1.1.1  Имя" and moves == []
    miss = {m["slot"]: m for m in r["missing_slots"]}
    assert set(miss) == lost
    assert miss["1.1.2"]["without_folder"] == ["1.1.2 Анна"]
    assert miss["2.2.3"]["was"] == ["2.2.3 Пётр"] and "соседних" in miss["2.2.3"]["why"]
    assert miss["1.2.1"]["was"] == []
    gone = {x["name"]: x for x in r["were_here_now_gone"]}
    assert set(gone) == {"1.1.2 Анна", "2.2.3 Пётр", "2.1.1 Олег"}
    assert gone["1.1.2 Анна"]["now"] == "без папки"
    assert gone["2.2.3 Пётр"]["now"] == "в папке «[Фред] 1»"
    assert gone["2.2.3 Пётр"]["panel_status"] == "нет в панели"
    assert gone["2.1.1 Олег"]["now"] == "профиля в антике нет" and gone["2.1.1 Олег"]["has_credentials"]
    assert "не в папке" in " ".join(gone["2.1.1 Олег"]["log"])
    assert r["slot_kept_under_other_name"] == 1              # 1.1.1: сменили имя, не пропал
    assert "sEcret1" not in json.dumps(r) and "79990001122" not in json.dumps(r)
    assert "несколько" in _tool(client, key, "folder_profiles", {"folder": "демвос"})["error"]
    assert "нет" in _tool(client, key, "folder_profiles", {"folder": "нету"})["error"]


@pytest.mark.parametrize("name, want", [
    ("7.5.2Игорь Владимирович", "7.5.2"), ("7.5.2  Игорь", "7.5.2"), ("7.5.2. Игорь", "7.5.2"),
    ("7.5.12Игорь", "7.5.12"), ("7.5.2", "7.5.2"), ("7.5.2.Игорь", "7.5.2"),
    ("Игорь 7.5.2", ""), ("7 Игорь", ""), ("", "")])
def test_slot_is_read_even_when_glued_to_the_name(name, want):
    from profiles import folder_check
    assert folder_check.slot(name) == want


def test_folder_check_remembers_accounts_the_sync_moved_out(client, monkeypatch):
    """Сверка уже переписала папку в панели — след остаётся в журнале."""
    from service import worker
    profiles = [{"id": "P1", "name": "1.1.1 А", "cloud_group": "[Г] 1"},
                {"id": "P2", "name": "1.1.2 Б", "cloud_group": "[Х] 9"}]
    _antik(monkeypatch, profiles)
    with db.connect() as c:
        db.upsert_account(c, {"name": "1.1.2 Б"})
        db.set_folder(c, "1.1.2 Б", "[Г] 1")
        assert worker.sync_folders(c, db.list_accounts(c), profiles)
    r = _tool(client, _key(client), "folder_profiles", {"folder": "[Г] 1"})
    assert [(g["name"], g["now"], g["known_from"]) for g in r["were_here_now_gone"]] == [
        ("1.1.2 Б", "в папке «[Х] 9»", "журнал панели")]


# --- проверка аккаунтов, запущенная агентом ------------------------------------------

def _p(pid, name, group):
    return {"id": pid, "name": name, "cloud_group": group}


@pytest.fixture
def checker(client, monkeypatch, tmp_path):
    """Антик со списком профилей; запуск скрипта перехвачен. → (ключ, что запускали)."""
    from core import undetectable
    from vk import vk_check
    monkeypatch.setattr(agent_mcp, "CHECK_CSV", tmp_path / "vk_check.csv")
    monkeypatch.setattr(vk_check, "_proc", None)
    monkeypatch.setattr(undetectable, "list_profiles", lambda: [
        _p("d1", "1.1.1 Дима", "[Гоблин] Демвос 1"), _p("d2", "1.1.2 Дима", "[Гоблин] Демвос 1"),
        _p("d3", "1.1.1 Дима", "[Гоблин] Демвос 10"), _p("a1", "1.1.1 Дима", "[Нокс] Альва 1")])
    runs = []
    monkeypatch.setattr(vk_check, "start", lambda *a: runs.append(a) or {})
    return _key(client), runs


def test_agent_starts_check_by_folder(client, checker, tmp_path):
    from datetime import datetime
    key, runs = checker
    show = _tool(client, key, "vk_check_start", {"folder": "демвос", "only_show": True})
    assert show["started"] is False and show["to_check"] == 3 and not runs
    assert show["folders"] == {"[Гоблин] Демвос 1": 2, "[Гоблин] Демвос 10": 1}
    r = _tool(client, key, "vk_check_start", {"folder": "Демвос 1"})     # «10» — другая папка
    assert r["started"] and runs[-1][0] == ["d1", "d2"] and runs[-1][3:] == (2, 24)
    # проверенный за сутки не идёт; назвали поимённо — проверяем заново
    (tmp_path / "vk_check.csv").write_text(
        "проверен;папка;аккаунт;итог;подробности;id профиля\n"
        f"{datetime.now().isoformat(timespec='seconds')};F;1.1.1 Дима;активен;;d1\n", encoding="utf-8-sig")
    r = _tool(client, key, "vk_check_start", {"folder": "Демвос 1"})
    assert r["already_checked"] == 1 and runs[-1][0] == ["d2"]
    r = _tool(client, key, "vk_check_start", {"names": ["1.1.1  дима", "нет такого"], "folder": "Демвос 1"})
    assert runs[-1][0] == ["d1"] and r["not_found"] == ["нет такого"]


def test_agent_check_is_refused_when_it_should_be(client, checker, monkeypatch):
    from vk import vk_check
    key, runs = checker
    assert "назови" in _tool(client, key, "vk_check_start", {})["error"]      # весь антик — нельзя
    assert "нет" in _tool(client, key, "vk_check_start", {"folder": "Мисти"})["error"]
    monkeypatch.setattr(agent_mcp, "CHECK_MAX", 2)
    assert "не больше 2" in _tool(client, key, "vk_check_start", {"folder": "Демвос"})["error"]
    with db.connect() as c:
        db.vk_edit_add(c, "b", [("X", {"city": "Y"})])
    assert "правки VK" in _tool(client, key, "vk_check_start", {"folder": "Демвос 1"})["error"]
    lock = vk_check.run_lock()
    assert lock.acquire()
    try:
        assert "уже идёт" in _tool(client, key, "vk_check_start", {"folder": "Демвос 1"})["error"]
    finally:
        lock.release()
    assert not runs


def test_agent_sees_progress_and_stops_only_its_own(client, checker):
    from datetime import datetime, timedelta
    from vk import vk_check
    key, _ = checker
    assert "ещё не" in _tool(client, key, "vk_check_status", {})["note"]
    with db.connect() as c:
        me = f"agent:{c.execute('SELECT id FROM agent_keys').fetchone()[0]}"
    st = {"run": "r", "begun": True, "by": me, "what": "Демвос", "total": 40, "done": 10,
          "counts": {"активен": 10},
          "started_at": (datetime.now() - timedelta(minutes=10)).isoformat(timespec="seconds")}
    vk_check.write_state(st)
    assert "оборвалась" in _tool(client, key, "vk_check_status", {})["stopped_early"]
    lock = vk_check.run_lock()
    assert lock.acquire()                                  # скрипт «идёт»
    try:
        r = _tool(client, key, "vk_check_status", {})
        assert r["running"] and r["left"] == 30 and r["started_by"] == "ты"
        assert 29 <= r["minutes_left_about"] <= 31
        assert _tool(client, key, "vk_check_stop", {})["stopping"] and vk_check.stop_asked()
        assert _tool(client, key, "vk_check_status", {})["stopping"]
        vk_check.clear_stop()
        vk_check.write_state({**st, "by": "console"})
        assert "не ты" in _tool(client, key, "vk_check_stop", {})["error"] and not vk_check.stop_asked()
    finally:
        lock.release()
    assert "не идёт" in _tool(client, key, "vk_check_stop", {})["error"]


def test_take_antik_names(client, monkeypatch):
    from core import undetectable
    key, old, new = _key(client), "5.1.1 Валерий Антонович", "5.1.1 Роман Антонович"
    with db.connect() as c:
        for i, (n, f) in enumerate([(old, "[Гоблин] Демвос 1"), ("6.1.1  Олег", "[Нокс] Альва 1")]):
            db.upsert_account(c, {"name": n, "vk_login": f"+{i}", "vk_password": "p", "proxy": "",
                                  "action": "", "sheet": "s"})
            c.execute("UPDATE accounts SET profile_id=?, folder=?, status='logged_in' WHERE name=?",
                      (f"P{i}", f, n))
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [
        _p("P0", new, "[Гоблин] Демвос 1"), _p("P1", "6.1.1 Олег", "[Нокс] Альва 1")])
    r = _tool(client, key, "take_antik_names", {})
    assert r["will_rename_total"] == 2
    r = _tool(client, key, "take_antik_names", {"folder": "Демвос 1"})
    assert [x["new"] for x in r["will_rename"]] == [new]
    assert "error" in _tool(client, key, "take_antik_names", {"take": True})      # всё разом — нельзя
    with db.connect() as c:
        assert db.get_account(c, old)
    r = _tool(client, key, "take_antik_names", {"names": [old, "6.1.1 Олег", "нет"], "take": True})
    assert {x["new"] for x in r["renamed"]} == {new, "6.1.1 Олег"} and len(r["cannot"]) == 1
    with db.connect() as c:
        assert db.get_account(c, new) and any(e["kind"] == "agent" for e in db.account_log(c, new))


def test_agent_names_with_other_spaces_mean_the_same_account(client):
    """В панели «2.2.1  Иван», агент пишет с одним пробелом: заявка и выдача — той же записи."""
    two, one = "2.2.1  Иван Ильич", "2.2.1 Иван Ильич"
    with db.connect() as c:
        db.set_role(c, "901", "user")
        db.set_name(c, "901", "Рикардо Мартинес")
        db.upsert_account(c, {"name": two, "vk_login": "+1", "vk_password": "p", "proxy": "1.1.1.1:1"})
    key = _key(client)
    r = _tool(client, key, "create_request", {"accounts": [{"name": one}], "reason": "бан за хук"})
    assert r["requested"] == [two] and r["already_open_or_in_work"] == []
    r = _tool(client, key, "create_request", {"accounts": [{"name": one}], "reason": "бан за хук"})
    assert r["already_open_or_in_work"] == [two]
    r = _tool(client, key, "fulfill_requests", {"items": [{"name": one, "login": "79990001122", "password": "x"}]})
    assert r["done"] == [two]
    assert _tool(client, key, "account_info", {"name": one})["name"] == two
    with db.connect() as c:
        assert [a["name"] for a in db.list_accounts(c)] == [two]
