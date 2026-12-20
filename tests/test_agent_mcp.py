"""Подключение ИИ-агента по MCP (/mcp): ключи, инструменты, ограничения."""

import json

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient   # noqa: E402

import agent_mcp                             # noqa: E402
import bot                                   # noqa: E402
import db                                    # noqa: E402
import webauth                               # noqa: E402
import webapp                                # noqa: E402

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
    assert names == {"vk_profile_edit", "vk_profile_edit_status", "employees", "create_request", "waiting_requests", "problems", "account_info", "fulfill_requests",
                     "replace_credentials", "set_proxy", "set_vk_id", "retry_login"}
    # удалять и отменять агенту нечем
    assert not any(w in n for n in names for w in ("delete", "cancel", "remove"))
    assert client.get("/mcp", headers={"Authorization": f"Bearer {key}"}).status_code == 405


def test_agent_fulfills_request_and_never_sees_passwords(client):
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
    assert a["request"] == "requested" and a["requested_chat"] == "901" and a["reason"] == "ban_hook"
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
    import vk_edit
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
    import vk_edit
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
