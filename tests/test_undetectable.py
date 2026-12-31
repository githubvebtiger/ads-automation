"""Тесты обёртки Local API Undetactable — всё на моках, без реальной сети."""

import pytest

from core import undetectable as u


# --- фейковый ответ requests ---------------------------------------------------

class FakeResp:
    def __init__(self, payload=None, text="", raise_json=False):
        self._payload = payload
        self.text = text
        self._raise_json = raise_json

    def json(self):
        if self._raise_json:
            raise ValueError("not json")
        return self._payload


# --- _get / _post: разбор ответа и ошибки -------------------------------------

def test_get_success(monkeypatch):
    monkeypatch.setattr(u.requests, "request",
                        lambda method, url, json, timeout, params=None: FakeResp({"status": "success", "data": {"x": 1}}))
    assert u._get("/list")["data"] == {"x": 1}


def test_get_status_error_raises(monkeypatch):
    monkeypatch.setattr(u.requests, "request",
                        lambda method, url, json, timeout, params=None: FakeResp({"status": "error", "data": {}}))
    with pytest.raises(u.UndetectableError):
        u._get("/x")


def test_get_network_error_raises(monkeypatch):
    def boom(method, url, json, timeout, params=None):
        raise u.requests.RequestException("connection refused")
    monkeypatch.setattr(u.requests, "request", boom)
    with pytest.raises(u.UndetectableError):
        u._get("/x")


def test_get_non_json_raises(monkeypatch):
    monkeypatch.setattr(u.requests, "request",
                        lambda method, url, json, timeout, params=None: FakeResp(text="<html>", raise_json=True))
    with pytest.raises(u.UndetectableError):
        u._get("/x")


def test_post_sends_json_and_parses(monkeypatch):
    captured = {}

    def fake_request(method, url, json, timeout, params=None):
        captured["method"] = method
        captured["url"] = url
        captured["json"] = json
        return FakeResp({"status": "success", "data": {"ok": True}})

    monkeypatch.setattr(u.requests, "request", fake_request)
    assert u._post("/profile/create", {"name": "x"})["data"] == {"ok": True}
    assert captured["method"] == "POST"
    assert captured["json"] == {"name": "x"}
    assert captured["url"].endswith("/profile/create")


# --- list_profiles: разбор словаря, где ключ = ID ------------------------------

SAMPLE_LIST = {
    "status": "success",
    "data": {
        "ID1": {"name": "alpha", "status": "Available", "cloud_id": "c-1", "cloud_group": "Дарси"},
        "ID2": {"name": "beta", "status": "Started", "cloud_group": ""},
        "ID3": {"name": "alpha", "status": "Available"},  # дубль имени, без группы
    },
}


def _patch_list(monkeypatch, payload=SAMPLE_LIST):
    monkeypatch.setattr(u, "_get", lambda path: payload if path == "/list" else {"data": {}})


def test_list_profiles_injects_id_from_key(monkeypatch):
    _patch_list(monkeypatch)
    profs = u.list_profiles()
    assert {p["id"] for p in profs} == {"ID1", "ID2", "ID3"}
    assert {p["name"] for p in profs} == {"alpha", "beta"}


def test_names_from_payload_shapes():
    assert u._names_from_payload([{"name": "A"}, "B"]) == ["A", "B"]
    assert u._names_from_payload({"groups": [{"name": "A"}]}) == ["A"]
    assert sorted(u._names_from_payload({"1": {"name": "A"}, "2": "B"})) == ["A", "B"]
    assert u._names_from_payload(None) == []


def test_list_folders_includes_empty_groups(monkeypatch):
    def fake_get(path, params=None):
        if path == "/groupslist":
            return {"data": [{"name": "Пустая"}, {"name": "Фред"}]}
        if path == "/folderslist":
            return {"data": []}
        if path == "/list":
            return {"data": {"P1": {"name": "a", "cloud_group": "Фред"}}}
        return {"data": {}}
    monkeypatch.setattr(u, "_get", fake_get)
    f = u.list_folders()
    assert f.get("Пустая") == 0     # только что созданная пустая папка — показана
    assert f.get("Фред") == 1       # непустая — со счётчиком профилей


def test_list_folders_degrades_without_group_endpoint(monkeypatch):
    # /groupslist недоступен → фолбэк на папки из профилей (как раньше)
    def fake_get(path, params=None):
        if path == "/list":
            return {"data": {"P1": {"name": "a", "cloud_group": "Фред"}}}
        raise u.UndetectableError("нет эндпоинта")
    monkeypatch.setattr(u, "_get", fake_get)
    assert u.list_folders().get("Фред") == 1


def test_started_profiles(monkeypatch):
    _patch_list(monkeypatch)
    started = u.started_profiles()
    assert [p["id"] for p in started] == ["ID2"]     # только Started


def test_stop_profile_verified_success(monkeypatch):
    # после stop профиль перестаёт быть Started → True
    state = {"status": "Started"}
    monkeypatch.setattr(u, "stop_profile", lambda pid: state.update(status="Available"))
    monkeypatch.setattr(u, "get_profile", lambda pid: dict(state))
    assert u.stop_profile_verified("ID2") is True


def test_stop_profile_verified_still_running(monkeypatch):
    # stop «не сработал» — профиль остаётся Started → False (сигнал об утечке)
    monkeypatch.setattr(u, "stop_profile", lambda pid: None)
    monkeypatch.setattr(u, "get_profile", lambda pid: {"status": "Started"})
    assert u.stop_profile_verified("ID2", retries=1) is False


def test_list_profiles_wrapped_in_list(monkeypatch):
    payload = {"status": "success", "data": {"profiles": [{"id": "X", "name": "n"}]}}
    monkeypatch.setattr(u, "_get", lambda path: payload)
    assert u.list_profiles() == [{"id": "X", "name": "n"}]


# --- resolve_profile_id --------------------------------------------------------

def test_resolve_by_id_name_cloudid(monkeypatch):
    _patch_list(monkeypatch)
    assert u.resolve_profile_id("ID1") == "ID1"
    assert u.resolve_profile_id("beta") == "ID2"
    assert u.resolve_profile_id("c-1") == "ID1"


def test_resolve_miss_raises(monkeypatch):
    _patch_list(monkeypatch)
    with pytest.raises(u.UndetectableError):
        u.resolve_profile_id("does-not-exist")


def test_name_with_glued_number_or_extra_spaces_is_the_same_name():
    same = ["7.5.2 Игорь Владимирович", "7.5.2Игорь Владимирович", "7.5.2  Игорь   Владимирович ",
            "7.5.2\u00a0Игорь\u200b Владимирович", "7.5.2. Игорь Владимирович", "7.5.2.ИГОРЬ владимирович"]
    assert {u.norm_name(n) for n in same} == {"7.5.2 игорь владимирович"}
    assert u.clean_name("7.5.2Игорь  Владимирович ") == "7.5.2 Игорь Владимирович"
    assert u.clean_name("7.5.2. Игорь") == "7.5.2. Игорь"            # точку не навязываем
    for n in ("[Лисбоа] Горилла 5", "vk-79990000000", "Имя2", "7 Игорь", "7.5.12 Игорь", ""):
        assert u.clean_name(n) == n
    assert u.norm_name("7.5.1 Игорь") != u.norm_name("7.5.12 Игорь")
    assert u.base_name("7.5.2Игорь Владимирович 2") == "7.5.2 игорь владимирович"


def test_norm_and_base_name():
    assert u.norm_name("  9.2.1   Илья  ") == "9.2.1 илья"
    assert u.base_name("9.2.1 Илья Игоревич 2") == "9.2.1 илья игоревич"
    assert u.base_name("9.2.1 Илья Игоревич (3)") == "9.2.1 илья игоревич"
    assert u.base_name("9.2.1 Илья Игоревич2") == "9.2.1 илья игоревич"   # прилипшая цифра
    assert u.base_name("vk-79990000000") == "vk-79990000000"              # телефон не режем


def _patch_one(monkeypatch, name):
    monkeypatch.setattr(u, "_get", lambda path: {"data": {"PID": {"name": name}}}
                        if path == "/list" else {"data": {}})


def test_resolve_tolerates_extra_spaces(monkeypatch):
    _patch_one(monkeypatch, "9.2.1 Илья Игоревич")
    assert u.resolve_profile_id("  9.2.1   Илья  Игоревич ") == "PID"


def test_resolve_tolerates_dup_suffix_on_profile(monkeypatch):
    _patch_one(monkeypatch, "9.2.1 Илья Игоревич 2")   # у профиля хвостовой индекс
    assert u.resolve_profile_id("9.2.1 Илья Игоревич") == "PID"


def test_resolve_prefers_exact_over_base(monkeypatch):
    monkeypatch.setattr(u, "_get", lambda path: {"data": {
        "A": {"name": "9.2.1 Илья Игоревич 2"},
        "B": {"name": "9.2.1 Илья Игоревич"}}} if path == "/list" else {"data": {}})
    assert u.resolve_profile_id("9.2.1 Илья Игоревич") == "B"   # точное важнее базового


# --- get_profile / find_by_name / папки ---------------------------------------

def test_get_profile(monkeypatch):
    _patch_list(monkeypatch)
    assert u.get_profile("ID2")["name"] == "beta"
    assert u.get_profile("nope") == {}


def test_find_profiles_by_name_dups(monkeypatch):
    _patch_list(monkeypatch)
    assert len(u.find_profiles_by_name("alpha")) == 2
    assert u.find_profiles_by_name("beta")[0]["id"] == "ID2"


def test_find_profiles_like_ignores_spaces_and_case_only(monkeypatch):
    items = [{"id": "1", "name": "12.4.3  Михаил"}, {"id": "2", "name": "12.4.3 михаил "},
             {"id": "3", "name": "12.4.3 Михаил 2"}, {"id": "4", "name": "12.4.3 Михаил (1)"}]
    monkeypatch.setattr(u, "list_profiles", lambda timeout=None: items)
    assert [p["id"] for p in u.find_profiles_like("12.4.3 Михаил")] == ["1", "2"]


def test_find_profile_by_ids_and_present(monkeypatch):
    items = [{"id": "1", "cloud_id": "C1", "name": "a"}, {"id": "2", "name": "b"}]
    monkeypatch.setattr(u, "list_profiles", lambda timeout=None: items)
    assert u.find_profile_by_ids(["C1"])["id"] == "1"
    assert u.find_profile_by_ids(["2", None])["id"] == "2"
    assert u.find_profile_by_ids([None, ""]) is None          # «нет id» не совпадает с «нет cloud_id»
    assert u.profiles_present(["2", "9"]) == {"2"}


def test_list_folders(monkeypatch):
    _patch_list(monkeypatch)
    assert u.list_folders() == {"Дарси": 1, "": 2}


def test_find_profiles_by_folder(monkeypatch):
    _patch_list(monkeypatch)
    assert [p["id"] for p in u.find_profiles_by_folder("Дарси")] == ["ID1"]
    assert {p["id"] for p in u.find_profiles_by_folder("")} == {"ID2", "ID3"}


# --- start_profile: обычный + уже запущен -------------------------------------

def test_start_profile_normal(monkeypatch):
    monkeypatch.setattr(u, "_get", lambda path, params=None: {"data": {"debug_port": "6000"}})
    assert u.start_profile("ID1")["debug_port"] == "6000"


def test_start_profile_opens_start_pages(monkeypatch):
    """По умолчанию при запуске открываем vk.ru (параметр start-pages)."""
    seen = {}
    monkeypatch.setattr(u, "_get",
                        lambda path, params=None: seen.update(params or {}) or {"data": {"debug_port": "1"}})
    u.start_profile("ID1")
    assert seen.get("start-pages") == u.START_PAGES == "https://vk.ru/"
    # явный пустой список — ничего не открываем
    seen.clear()
    u.start_profile("ID1", start_pages="")
    assert seen == {}


def test_start_profile_already_started_falls_back_to_list(monkeypatch):
    def fake_get(path, params=None):
        if path.startswith("/profile/start/"):
            raise u.UndetectableError("Profile already started")
        if path == "/list":
            return {"status": "success",
                    "data": {"ID1": {"debug_port": "5000", "websocket_link": "ws://x",
                                     "name": "a", "status": "Started"}}}
        raise AssertionError(path)
    monkeypatch.setattr(u, "_get", fake_get)
    assert u.start_profile("ID1")["debug_port"] == "5000"


def test_start_profile_no_endpoint_raises(monkeypatch):
    monkeypatch.setattr(u, "_get", lambda path, params=None: {"data": {}})
    with pytest.raises(u.UndetectableError):
        u.start_profile("ID1")


# --- create / cloud ------------------------------------------------------------

def test_create_profile_returns_id(monkeypatch):
    monkeypatch.setattr(u, "_post", lambda path, body: {"data": {"profile_id": "NEW"}})
    assert u.create_profile({"name": "x"}) == "NEW"


def test_create_profile_missing_id_raises(monkeypatch):
    monkeypatch.setattr(u, "_post", lambda path, body: {"data": {}})
    with pytest.raises(u.UndetectableError):
        u.create_profile({"name": "x"})


def test_to_cloud_body_with_group(monkeypatch):
    cap = {}
    monkeypatch.setattr(u, "_post", lambda path, body: cap.update(path=path, body=body) or {"data": {}})
    u.to_cloud(["A", "B"], group="g")
    assert cap["path"] == "/profile/tocloud"
    assert cap["body"] == {"profiles": ["A", "B"], "group": "g"}


def test_to_cloud_body_without_group(monkeypatch):
    cap = {}
    monkeypatch.setattr(u, "_post", lambda path, body: cap.update(body=body) or {"data": {}})
    u.to_cloud(["A"])
    assert cap["body"] == {"profiles": ["A"]}


def test_to_local_body(monkeypatch):
    cap = {}
    monkeypatch.setattr(u, "_post", lambda path, body: cap.update(path=path, body=body) or {"data": {}})
    u.to_local(["A", "B"])
    assert cap["path"] == "/profile/tolocal"
    assert cap["body"] == {"profiles": ["A", "B"]}


# --- delete_profile_by_name: предохранители -----------------------------------

def _patch_profiles(monkeypatch, profs):
    monkeypatch.setattr(u, "list_profiles", lambda **k: profs)


def test_delete_by_name_not_found_raises(monkeypatch):
    _patch_profiles(monkeypatch, [])
    with pytest.raises(u.UndetectableError):
        u.delete_profile_by_name("z", confirm=True)


def test_delete_by_name_ambiguous_raises(monkeypatch):
    _patch_profiles(monkeypatch, [
        {"id": "A", "name": "dup", "status": "Available"},
        {"id": "B", "name": "dup", "status": "Available"},
    ])
    with pytest.raises(u.UndetectableError):
        u.delete_profile_by_name("dup", confirm=True)


def test_delete_by_name_started_refuses(monkeypatch):
    _patch_profiles(monkeypatch, [{"id": "A", "name": "run", "status": "Started"}])
    called = []
    monkeypatch.setattr(u, "delete_profile", lambda pid: called.append(pid))
    with pytest.raises(u.UndetectableError):
        u.delete_profile_by_name("run", confirm=True)
    assert called == []  # ничего не удалили


def test_delete_by_name_dry_run_does_not_delete(monkeypatch):
    _patch_profiles(monkeypatch, [{"id": "A", "name": "ok", "status": "Available"}])
    called = []
    monkeypatch.setattr(u, "delete_profile", lambda pid: called.append(pid))
    assert u.delete_profile_by_name("ok") == "A"  # confirm=False
    assert called == []


def test_delete_by_name_confirm_deletes(monkeypatch):
    _patch_profiles(monkeypatch, [{"id": "A", "name": "ok", "status": "Available"}])
    called = []
    monkeypatch.setattr(u, "delete_profile", lambda pid: called.append(pid))
    assert u.delete_profile_by_name("ok", confirm=True) == "A"
    assert called == ["A"]


def test_delete_profile_unlocks_and_retries_when_locked(monkeypatch):
    """Залоченный профиль: delete падает 'Profile is locked' → гасим браузер,
    снимаем облачный замок и повторяем удаление."""
    calls = []
    state = {"n": 0}

    def fake_get(path, params=None):
        if path.startswith("/profile/delete/"):
            state["n"] += 1
            calls.append("delete")
            if state["n"] == 1:
                raise u.UndetectableError(
                    "Undetectable вернул ошибку на /profile/delete/X: Profile is locked")
            return {"status": "success", "data": {}}
        return {"status": "success", "data": {}}

    monkeypatch.setattr(u, "_get", fake_get)
    monkeypatch.setattr(u, "stop_profile", lambda pid: calls.append("stop"))
    monkeypatch.setattr(u, "unlock_profile", lambda pid: calls.append("unlock"))
    monkeypatch.setattr(u.time, "sleep", lambda s: None)
    u.delete_profile("X")
    assert calls == ["delete", "stop", "unlock", "delete"]


def test_delete_profile_reraises_non_lock_error(monkeypatch):
    """Не-замок (напр. 'not found') не ретраим — пробрасываем как есть."""
    monkeypatch.setattr(u, "_get",
                        lambda path, params=None: (_ for _ in ()).throw(
                            u.UndetectableError("profile not found")))
    monkeypatch.setattr(u, "stop_profile", lambda pid: None)
    monkeypatch.setattr(u, "unlock_profile", lambda pid: None)
    with pytest.raises(u.UndetectableError):
        u.delete_profile("X")


# --- cdp_endpoint --------------------------------------------------------------

def test_cdp_endpoint_prefers_debug_port():
    assert u.cdp_endpoint({"debug_port": "5000"}) == "http://127.0.0.1:5000"


def test_cdp_endpoint_falls_back_to_ws():
    assert u.cdp_endpoint({"websocket_link": "ws://x/y"}) == "ws://x/y"



def test_transport_error_not_sent_only_when_connection_refused(monkeypatch):
    """«Запрос не дошёл» — только отказ соединения; обрыв после отправки — мог выполниться."""
    import requests as rq

    def boom(exc):
        def f(*a, **k):
            raise exc
        return f
    monkeypatch.setattr(u.requests, "request", boom(rq.ConnectionError("NewConnectionError: [WinError 10061] refused")))
    with pytest.raises(u.UndetectableTransportError) as e:
        u._request("POST", "/profile/create", {})
    assert e.value.not_sent is True
    monkeypatch.setattr(u.requests, "request", boom(rq.ConnectionError("('Connection aborted.', RemoteDisconnected())")))
    with pytest.raises(u.UndetectableTransportError) as e:
        u._request("POST", "/profile/create", {})
    assert e.value.not_sent is False
    monkeypatch.setattr(u.requests, "request", boom(rq.ReadTimeout("read timed out")))
    with pytest.raises(u.UndetectableTransportError) as e:
        u._request("POST", "/profile/create", {})
    assert e.value.not_sent is False


# --- штатное закрытие браузера (без «Восстановить страницы?») -------------------

class _FakeWs:
    sent: list = []

    def __init__(self, url, **kw):
        _FakeWs.url = url

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def send(self, msg):
        _FakeWs.sent.append(msg)

    def recv(self, timeout=None):
        raise ConnectionError("closed")


WS = "ws://127.0.0.1:9222/devtools/browser/abc-1"


def _closing(monkeypatch, exits=True, port=9222, link=WS, on_port=WS, stop_error=None,
             after_close=None):
    """Антик и браузер профиля на моках. after_close — что отвечает порт после
    Browser.close: refused (вышел), timeout (занят закрытием), другой адрес (порт занят
    другим профилем)."""
    import websockets.sync.client as wsc
    state = {"status": "Started", "stopped": 0, "closed": False}
    _FakeWs.sent = []

    def connect(url, **kw):
        state["closed"] = exits
        if exits:
            state["status"] = "Available"           # антик заметил выход процесса
        return _FakeWs(url, **kw)
    monkeypatch.setattr(wsc, "connect", connect)
    prof = lambda: {"id": "P", "status": state["status"], "debug_port": port,  # noqa: E731
                    "websocket_link": link}
    monkeypatch.setattr(u, "get_profile", lambda pid: prof())

    def get(url, timeout):
        if state["closed"]:
            if after_close == "timeout":
                raise u.requests.ReadTimeout("busy")
            if after_close:
                return FakeResp({"webSocketDebuggerUrl": after_close})
            raise u.requests.ConnectionError("refused")
        return FakeResp({"webSocketDebuggerUrl": on_port})
    monkeypatch.setattr(u.requests, "get", get)

    def stop(path, **kw):
        state["stopped"] += 1
        if stop_error:
            raise stop_error
        state["status"] = "Available"
        return {}
    monkeypatch.setattr(u, "_get", stop)
    monkeypatch.setattr(u.time, "sleep", lambda s: None)
    monkeypatch.setattr(u, "CLOSE_WAIT", 0.05)
    monkeypatch.setattr(u, "SETTLE_WAIT", 0.05)
    return state


def test_stop_closes_browser_like_a_person_then_lets_antik_finish(monkeypatch):
    state = _closing(monkeypatch)
    u.stop_profile("P")
    assert _FakeWs.sent == ['{"id": 1, "method": "Browser.close"}']
    assert _FakeWs.url == "ws://127.0.0.1:9222/devtools/browser/abc-1"
    assert state["stopped"] == 1                    # антик всё равно проходит свою остановку


def test_stop_falls_back_when_browser_does_not_close(monkeypatch):
    state = _closing(monkeypatch, exits=False)
    assert u.close_browser("P") is False
    u.stop_profile("P")
    assert _FakeWs.sent and state["stopped"] == 1


@pytest.mark.parametrize("kw", [{"port": None}, {"link": ""},
                                {"on_port": "ws://127.0.0.1:9222/devtools/browser/other"}])
def test_no_graceful_close_without_proof_it_is_this_profile(monkeypatch, kw):
    state = _closing(monkeypatch, **kw)
    u.stop_profile("P")
    assert _FakeWs.sent == [] and state["stopped"] == 1   # чужой браузер на порту не закрываем


def test_busy_port_is_alive_and_reused_port_means_exited(monkeypatch):
    _closing(monkeypatch, after_close="timeout")
    assert u.close_browser("P") is False            # не ответил вовремя — ещё закрывается
    _closing(monkeypatch, after_close="ws://127.0.0.1:9222/devtools/browser/someone-else")
    assert u.close_browser("P") is True             # порт уже у другого профиля — наш вышел


def test_antik_error_after_graceful_close(monkeypatch):
    _closing(monkeypatch, stop_error=u.UndetectableError("Profile is not started"))
    u.stop_profile("P")                             # браузер вышел сам — «не запущен» не ошибка
    _closing(monkeypatch, exits=False, stop_error=u.UndetectableError("Profile is not started"))
    with pytest.raises(u.UndetectableError):
        u.stop_profile("P")                         # не закрыли сами — ошибка антика как раньше
    _closing(monkeypatch, stop_error=u.UndetectableTransportError("timeout"))
    with pytest.raises(u.UndetectableTransportError):
        u.stop_profile("P")                         # нет связи с антиком — не прячем


def test_websockets_without_proxy_param(monkeypatch):
    import websockets.sync.client as wsc
    _closing(monkeypatch)
    real = wsc.connect

    def old_connect(url, **kw):
        if "proxy" in kw:
            raise TypeError("unexpected keyword argument 'proxy'")
        return real(url, **kw)
    monkeypatch.setattr(wsc, "connect", old_connect)
    assert u.close_browser("P") is True


# --- антик упал, а наше окно осталось ------------------------------------------------------

START = {"debug_port": "9222", "websocket_link": "ws://127.0.0.1:9222/devtools/browser/abc-1"}


def _antik_down(*_a, **_k):
    raise u.UndetectableTransportError("refused", not_sent=True)


@pytest.mark.parametrize("info", [_antik_down, lambda pid: {"status": "Available"}])
def test_window_lost_by_antik_is_closed_directly(monkeypatch, info):
    _closing(monkeypatch)
    monkeypatch.setattr(u, "get_profile", info)      # упал или запустился и окна не помнит
    assert u.close_browser("P") is False and _FakeWs.sent == []     # адреса не знаем
    u.remember_browser("P", START, "1.1.1 А")
    assert [b["name"] for b in u.open_browsers()] == ["1.1.1 А"]
    assert u.close_browser("P") is True and len(_FakeWs.sent) == 1
    assert u.open_browsers() == [] and not list(u._open_dir().glob("*.json"))


def test_only_our_browser_is_closed_by_the_note(monkeypatch):
    _closing(monkeypatch, on_port="ws://127.0.0.1:9222/devtools/browser/other")
    monkeypatch.setattr(u, "get_profile", _antik_down)
    u.remember_browser("P", START)
    assert u.close_browser("P") is False and _FakeWs.sent == []
    assert u.open_browsers() == []                   # порт уже у другого — наше закрылось


def test_note_without_port_or_address(monkeypatch):
    u.remember_browser("A", {"debug_port": "9222"})
    u.remember_browser("B", {})
    assert not u._open_dir().exists()
    u.remember_browser("C", {"websocket_link": START["websocket_link"]})
    assert u._remembered("C")["port"] == 9222


# --- замок облачного профиля ----------------------------------------------------

def _lock(monkeypatch, *statuses):
    """/list по очереди отдаёт статусы (последний — дальше всегда); возвращает снятия замка."""
    left, unlocked = list(statuses), []
    monkeypatch.setattr(u, "get_profile",
                        lambda pid: {"status": left.pop(0) if len(left) > 1 else left[0]})
    monkeypatch.setattr(u, "unlock_profile", unlocked.append)
    monkeypatch.setattr(u.time, "sleep", lambda s: None)
    return unlocked


def test_release_lock_lets_antik_save_the_profile_first(monkeypatch):
    """Пока профиль пишется в облако, он Locked: снимем раньше — сервер отвергнет
    сохранение («The profile status must be Locked»)."""
    unlocked = _lock(monkeypatch, "Locked", "Locked", "Available")
    assert u.release_lock("P", wait=30) is True and unlocked == []


def test_release_lock_frees_only_a_stuck_lock(monkeypatch):
    unlocked = _lock(monkeypatch, "Locked")
    assert u.release_lock("P", wait=0) is True and unlocked == ["P"]


def test_release_lock_never_touches_a_running_profile(monkeypatch):
    unlocked = _lock(monkeypatch, "Started")
    assert u.release_lock("P", wait=0) is False and unlocked == []


def test_failed_graceful_close_is_written_to_the_log(monkeypatch, caplog):
    import websockets.sync.client as wsc
    _closing(monkeypatch)
    monkeypatch.setattr(wsc, "connect", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
    with caplog.at_level("WARNING"):
        assert u.close_browser("P") is False
    assert "не закрылся штатно" in caplog.text
