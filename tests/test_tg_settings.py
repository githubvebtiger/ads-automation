"""Настройки раздела «Телеграм», которые меняются с сайта: паузы, таймауты, сроки кода
входа и свой список устройств.

Проверяем две вещи. Первая — что негодное значение не проходит и не ломает работу:
пауза в ноль секунд или пустой список устройств опаснее любой ошибки на экране.
Вторая — что сохранённое действительно доходит до скриптов: до очереди, до запроса
кода и до входа по номеру.
"""

import json
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from service import bot
from core import db
from tg import tg_code, tg_config, tg_jobs, tg_login, tg_settings, tg_store
from panel import webapp, webauth

TOKEN = "123456:TEST_TOKEN_abcDEF"
GOOD = {"app_id": 2040, "app_hash": "0123456789abcdef", "device": "PC",
        "app_version": "5.0 x64", "sdk": "Windows 10", "lang_pack": "en",
        "system_lang_pack": "en-US", "proxy_attach": "10.0.0.1:8000:login:secret"}
ALIVE = {"status": "ok", "state": "alive", "user_id": 7, "username": "ivan",
         "first_name": "Иван", "last_name": "", "premium": False}
POOL = {"device": ["MY-PC", "MY-LAPTOP"], "app_version": ["9.9 x64"],
        "sdk": ["Windows 11 x64"], "lang_pack": ["en"], "system_lang_pack": ["en-US"]}


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(tg_store, "STORAGE", tmp_path / "storage_tg")
    monkeypatch.setattr(tg_code, "_locks", {})
    monkeypatch.setattr(tg_code, "_last_run", {})
    monkeypatch.setattr(tg_jobs, "LOCK_WAIT", 0.05)
    monkeypatch.setattr(tg_login, "_logins", {})
    for name in ("TELEGRAM_ADMINS", "TELEGRAM_ISSUERS", "TELEGRAM_USERS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(bot, "ADMINS_FILE", tmp_path / "noadm.txt")
    monkeypatch.setattr(bot, "ISSUERS_FILE", tmp_path / "noiss.txt")
    monkeypatch.setattr(bot, "USERS_FILE", tmp_path / "nousr.txt")
    monkeypatch.setattr(webapp, "_bot_token", lambda: TOKEN)
    with db.connect() as conn:
        db.set_role(conn, "999", "admin")
        db.set_role(conn, "77", "issuer")
        db.set_role(conn, "55", "user")
        gid = db.tg_add_group(conn, 2, "рилликс")
    return gid


@pytest.fixture
def site(env):
    return TestClient(webapp.app, base_url="https://testserver")


def _hdr(chat="999"):
    return {"X-Telegram-Init-Data": webauth.build_init_data(TOKEN, {"id": chat})}


def _save(**values):
    with db.connect() as conn:
        return tg_settings.save(conn, values, by="test")


def _account(gid, name):
    status, error = tg_store.save_client_files(
        "рилликс", 2, name, {"session": b"S", "json": json.dumps(GOOD).encode()})
    with db.connect() as conn:
        return db.tg_upsert_client(conn, gid, name, status, error)


def _job(kind, ids, params=None):
    with db.connect() as conn:
        rows = [(i, db.tg_get_client(conn, i)["name"]) for i in ids]
        if kind == "setup":
            rows = [(i, name, {"name": "Иван"}) for i, name in rows]
        return db.tg_job_create(conn, kind, rows, params, by="999")


def _script(answer):
    calls = []

    def fake(cmd, **kw):
        task = json.loads(kw["input"]) if kw.get("input") else None
        calls.append({"cmd": cmd, "timeout": kw.get("timeout"), "task": task})
        return subprocess.CompletedProcess(cmd, 0, json.dumps(answer), "")

    fake.calls = calls
    return fake


def _arg(cmd, key):
    return cmd[cmd.index(key) + 1]


# --- значения: чтение и проверка -----------------------------------------------------

def test_without_a_record_the_values_are_the_ones_the_programs_had(env):
    with db.connect() as conn:
        values = tg_settings.load(conn)
    assert values == tg_settings.defaults()
    assert (values["check_pause_min"], values["check_pause_max"]) == tg_jobs.KINDS["check"].pause
    assert (values["setup_pause_min"], values["setup_pause_max"]) == tg_jobs.KINDS["setup"].pause
    assert (values["renew_pause_min"], values["renew_pause_max"]) == tg_jobs.KINDS["renew"].pause
    assert values["connect_timeout"] == tg_code.CONNECT_TIMEOUT
    assert values["code_max_age"] == tg_code.MAX_CODE_AGE
    assert values["code_wait"] == tg_code.POLLING_TIMEOUT


def test_saved_values_are_read_back_and_the_rest_stay(env):
    _save(check_pause_min=3, check_pause_max=4, code_max_age=600)
    values = tg_settings.current()
    assert (values["check_pause_min"], values["check_pause_max"]) == (3.0, 4.0)
    assert values["code_max_age"] == 600.0
    assert values["renew_pause_max"] == 70.0
    _save(connect_timeout=90)                      # второе сохранение первое не стирает
    assert tg_settings.current()["check_pause_min"] == 3.0
    with db.connect() as conn:
        row = conn.execute("SELECT updated_by FROM settings WHERE key=?",
                           (tg_settings.KEY,)).fetchone()
    assert row[0] == "test"


@pytest.mark.parametrize("values, said", [
    ({"check_pause_min": 0, "check_pause_max": 5}, "от 1 до 600"),      # пауза в ноль
    ({"renew_pause_min": 5}, "от 10 до 3600"),
    ({"connect_timeout": 5}, "от 10 до 300"),
    ({"code_max_age": 100000}, "от 30 до 3600"),
    ({"check_pause_min": 50}, "«от» больше"),                           # «до» осталось 30
    ({"step_pause_min": 20, "step_pause_max": 10}, "«от» больше"),
    ({"connect_timeout": "45"}, "нужно число"),
    ({"connect_timeout": None}, "нужно число"),
    ({"connect_timeout": True}, "нужно число"),
    ({"connect_timeout": float("nan")}, "нужно число"),
    ({"connect_timeout": 10 ** 400}, "нужно число"),                    # не вмещается в float
    ({"no_such": 1}, "неизвестная настройка"),
])
def test_bad_value_is_refused_and_nothing_is_saved(env, values, said):
    with db.connect() as conn:
        with pytest.raises(tg_settings.SettingsError, match=said):
            tg_settings.save(conn, values)
    assert tg_settings.current() == tg_settings.defaults()


@pytest.mark.parametrize("stored", [
    "не JSON", "[1, 2]", '{"check_pause_min": 0}', '{"check_pause_min": "5"}',
    '{"check_pause_min": 100, "check_pause_max": 20}', '{"connect_timeout": 1e99}',
    '{"connect_timeout": 1' + "0" * 400 + "}",
])
def test_spoiled_record_falls_back_to_defaults_instead_of_stopping_the_work(env, stored):
    with db.connect() as conn:
        db.set_setting(conn, tg_settings.KEY, stored)
    assert tg_settings.current() == tg_settings.defaults()


def test_no_database_is_not_a_reason_to_work_without_pauses(monkeypatch, capsys):
    monkeypatch.setattr(tg_settings, "_last", None)
    monkeypatch.setattr(db, "connect", lambda: (_ for _ in ()).throw(OSError("диск")))
    assert tg_settings.current() == tg_settings.defaults()
    assert "настройки не прочитаны" in capsys.readouterr().err


def test_database_hiccup_keeps_the_pauses_the_person_has_set(env, monkeypatch):
    """Паузы длиннее исходных ставят ради осторожности: сбой базы не должен их укоротить."""
    _save(renew_pause_min=600, renew_pause_max=900)
    assert tg_settings.current()["renew_pause_min"] == 600.0
    monkeypatch.setattr(db, "connect", lambda: (_ for _ in ()).throw(OSError("занята")))
    assert tg_settings.current()["renew_pause_min"] == 600.0
    assert tg_jobs._pause(tg_jobs.KINDS["renew"]) >= 600.0


def test_longer_timeout_stretches_the_margins_and_a_shorter_one_does_not_shrink_them():
    assert tg_settings.stretch({"connect_timeout": 45}) == 1.0
    assert tg_settings.stretch({"connect_timeout": 90}) == 2.0
    assert tg_settings.stretch({"connect_timeout": 10}) == 1.0


# --- свой список устройств -----------------------------------------------------------

def test_own_device_list_is_saved_next_to_the_database_and_can_be_dropped(env, tmp_path):
    assert tg_settings.pool_path() is None
    builtin, custom = tg_settings.read_pool()
    assert custom is False and builtin == tg_config.load_pool()
    tg_settings.save_pool({**POOL, "device": [" MY-PC ", "MY-LAPTOP", "MY-PC", ""]})
    assert tg_settings.pool_path() == tmp_path / "tg-devices.json"
    assert tg_settings.read_pool() == (POOL, True)
    tg_settings.reset_pool()
    tg_settings.reset_pool()                       # второй раз — не ошибка
    assert tg_settings.read_pool() == (builtin, False)


@pytest.mark.parametrize("change, said", [
    ({"device": []}, "пусто: устройства"),
    ({"sdk": ["  ", ""]}, "пусто: системы"),
    ({"lang_pack": "ru"}, "пусто: языки приложения"),
    ({"device": ["x" * 65]}, "длиннее 64"),
    ({"app_version": ["7.0\tx64"]}, "непечатаемый"),
    ({"device": ["PC\u200b"]}, "непечатаемый"),                         # нулевой ширины
    ({"device": ["PC\u2028X"]}, "непечатаемый"),                        # разделитель строк
    ({"device": ["PC", {"x": 1}]}, "должна быть текстом"),
    ({"device": ["PC", 5]}, "должна быть текстом"),
    ({"device": [str(i) for i in range(1001)]}, "больше 1000"),
])
def test_bad_device_list_is_refused_and_the_current_one_stays(env, change, said):
    tg_settings.save_pool(POOL)
    with pytest.raises(tg_config.ConfigError, match=said):
        tg_settings.save_pool({**POOL, **change})
    assert tg_settings.read_pool() == (POOL, True)


def test_own_list_spoiled_by_hand_is_an_error_not_a_silent_switch_to_the_builtin(env):
    tg_settings.pool_file().write_text("{", encoding="utf-8")
    with pytest.raises(tg_config.ConfigError):
        tg_settings.read_pool()


def test_list_dropped_while_a_job_runs_means_the_builtin_one_not_a_failure(tmp_path):
    """Сайт дал скрипту путь к своему списку, а его в этот миг убрали («вернуть
    встроенный»): с этого момента действует встроенный — его скрипт и берёт."""
    assert tg_config.load_given_pool(tmp_path / "tg-devices.json") == tg_config.load_pool()
    assert tg_config.load_given_pool(None) == tg_config.load_pool()
    own = tmp_path / "own.json"
    own.write_text(json.dumps(POOL), encoding="utf-8")
    assert tg_config.load_given_pool(own) == POOL
    own.write_text("{", encoding="utf-8")
    with pytest.raises(tg_config.ConfigError):      # битый свой — не повод брать встроенный
        tg_config.load_given_pool(own)


def test_file_busy_for_a_moment_is_retried_not_reported(env, monkeypatch):
    real, fails = tg_config.write, [PermissionError("занят"), PermissionError("занят")]
    monkeypatch.setattr(tg_settings.time, "sleep", lambda s: None)

    def write(path, data):
        if fails:
            raise fails.pop()
        return real(path, data)

    monkeypatch.setattr(tg_config, "write", write)
    tg_settings.save_pool(POOL)
    assert tg_settings.read_pool() == (POOL, True) and not fails


# --- очередь задач -------------------------------------------------------------------

def test_account_busy_with_a_code_request_is_waited_for_as_long_as_the_request_may_take():
    base = tg_settings.defaults()
    assert tg_jobs._lock_wait(base) == tg_jobs.LOCK_WAIT
    longer = {**base, "connect_timeout": 300.0, "code_wait": 300.0}
    assert tg_jobs._lock_wait(longer) > 300 + 300 + 30       # дольше самого запроса кода
    assert tg_jobs._lock_wait({**base, "connect_timeout": 10.0, "code_wait": 10.0}) == tg_jobs.LOCK_WAIT


def test_pause_between_accounts_is_the_saved_one_for_each_kind(env):
    _save(check_pause_min=3, check_pause_max=3, setup_pause_min=600, setup_pause_max=600,
          renew_pause_min=111, renew_pause_max=111)
    assert tg_jobs._pause(tg_jobs.KINDS["check"]) == 3.0
    assert tg_jobs._pause(tg_jobs.KINDS["setup"]) == 600.0
    assert tg_jobs._pause(tg_jobs.KINDS["renew"]) == 111.0


def test_pause_stays_within_the_saved_bounds(env):
    _save(check_pause_min=7, check_pause_max=9)
    got = {tg_jobs._pause(tg_jobs.KINDS["check"]) for _ in range(200)}
    assert min(got) >= 7.0 and max(got) <= 9.0 and len(got) > 1


def test_check_gets_the_saved_timeout_and_a_matching_margin(env):
    _save(connect_timeout=90)
    cid = _account(env, "1.2.1 Иван")
    _job("check", [cid])
    script = _script(ALIVE)
    assert tg_jobs.Runner(run=script, pause=lambda kind: 0).run_next() is True
    call = script.calls[0]
    assert _arg(call["cmd"], "--timeout") == "90"
    assert call["timeout"] == tg_jobs.KINDS["check"].timeout * 2
    assert "--pool" not in call["cmd"]


def test_default_settings_leave_the_margins_as_they_were(env):
    cid = _account(env, "1.2.1 Иван")
    _job("check", [cid])
    script = _script(ALIVE)
    tg_jobs.Runner(run=script, pause=lambda kind: 0).run_next()
    call = script.calls[0]
    assert float(_arg(call["cmd"], "--timeout")) == tg_code.CONNECT_TIMEOUT
    assert call["timeout"] == tg_jobs.KINDS["check"].timeout


def test_setup_gets_the_saved_pause_between_steps_and_time_for_it(env):
    _save(step_pause_min=30, step_pause_max=45)
    cid = _account(env, "1.2.1 Иван")
    _job("setup", [cid], {"steps": {"privacy": True}})
    script = _script({**ALIVE, "steps": []})
    tg_jobs.Runner(run=script, pause=lambda kind: 0).run_next()
    call = script.calls[0]
    assert call["task"]["pause"] == [30.0, 45.0]
    assert call["timeout"] == tg_jobs.KINDS["setup"].timeout + 8 * 30


def test_renew_is_pointed_to_the_own_device_list_only_when_there_is_one(env):
    a, b = _account(env, "1.2.1 Иван"), _account(env, "1.2.2 Пётр")
    renewed = {**ALIVE, "renewed": True}
    _job("renew", [a])
    script = _script(renewed)
    tg_jobs.Runner(run=script, pause=lambda kind: 0).run_next()
    assert "--pool" not in script.calls[0]["cmd"]
    tg_settings.save_pool(POOL)
    _job("renew", [b])
    script = _script(renewed)
    tg_jobs.Runner(run=script, pause=lambda kind: 0).run_next()
    assert _arg(script.calls[0]["cmd"], "--pool") == str(tg_settings.pool_file())


def test_settings_changed_mid_job_apply_to_the_next_account(env):
    a, b = _account(env, "1.2.1 Иван"), _account(env, "1.2.2 Пётр")
    _job("check", [a, b])
    calls = []

    def fake(cmd, **kw):
        calls.append(_arg(cmd, "--timeout"))
        _save(connect_timeout=120)                 # поменяли, пока шёл первый аккаунт
        return subprocess.CompletedProcess(cmd, 0, json.dumps(ALIVE), "")

    runner = tg_jobs.Runner(run=fake, pause=lambda kind: 0)
    assert runner.run_next() is True
    assert [float(x) for x in calls] == [tg_code.CONNECT_TIMEOUT, 120.0]


# --- код входа -----------------------------------------------------------------------

def test_code_request_passes_the_given_limits_to_the_script(tmp_path, monkeypatch):
    script = tmp_path / "get_code.py"
    script.write_text("# заглушка", encoding="utf-8")
    monkeypatch.setattr(tg_code, "SCRIPT", script)
    monkeypatch.setattr(tg_code, "_locks", {})
    monkeypatch.setattr(tg_code, "_last_run", {})
    seen = {}

    def spy(cmd, **kw):
        seen.update(cmd=cmd, timeout=kw.get("timeout"))
        return subprocess.CompletedProcess(cmd, 0, '{"status":"ok","code":"1"}', "")

    tg_code.request_code(tmp_path / "s.session", run=spy, timeout=60, wait=200, max_age=900)
    cmd = seen["cmd"]
    assert float(_arg(cmd, "--timeout")) == 60 and float(_arg(cmd, "--polling-timeout")) == 200
    assert float(_arg(cmd, "--max-code-age")) == 900
    assert seen["timeout"] == 60 + 200 + 30         # сайт ждёт скрипт дольше, чем тот работает


def test_code_endpoint_uses_the_saved_limits(site, env, monkeypatch):
    _save(connect_timeout=60, code_wait=200, code_max_age=900)
    cid = _account(env, "1.2.1 Иван")
    seen = {}

    def fake(session, json_path=None, **kw):
        seen.update(kw)
        return "12345"

    monkeypatch.setattr(tg_code, "request_code", fake)
    r = site.post(f"/api/tg/code/{cid}", headers=_hdr("999"))
    assert r.status_code == 200, r.text
    assert seen == {"timeout": 60.0, "wait": 200.0, "max_age": 900.0}


# --- вход по номеру ------------------------------------------------------------------

def test_create_passes_the_timeout_and_the_own_device_list_to_the_script(site, env, monkeypatch):
    _save(connect_timeout=90)
    tg_settings.save_pool(POOL)
    seen = {}

    def fake(group_id, name, phone, proxy, password, by, **kw):
        seen.update(kw)
        raise tg_login.LoginError("дальше не идём")

    monkeypatch.setattr(tg_login, "start", fake)
    r = site.post("/api/tg/create", headers=_hdr("999"), json={
        "group_id": env, "name": "1.2.9 Новый", "phone": "+7 900 123-45-67",
        "proxy": "10.0.0.1:8000:login:secret"})
    assert r.status_code == 409
    assert seen == {"timeout": 90.0, "pool": tg_settings.pool_file()}


def test_login_script_is_given_more_time_when_the_timeout_is_longer(env, monkeypatch, tmp_path):
    stub = tmp_path / "stub.py"
    stub.write_text("import json, sys\n"
                    "task = json.loads(sys.stdin.buffer.readline())\n"
                    "print(json.dumps({'status': 'error', 'state': 'error', 'message': 'x',"
                    " 'seen': [task.get('timeout'), task.get('pool')]}), flush=True)\n",
                    encoding="utf-8")
    monkeypatch.setattr(tg_login, "SCRIPT", stub)
    waits = []
    real = tg_login._hear
    monkeypatch.setattr(tg_login, "_hear", lambda login, wait: (waits.append(wait), real(login, 30))[1])
    token, answer = tg_login.start(env, "1.2.9 Новый", "79001234567", "10.0.0.1:8000:l:p", "", "999",
                                   timeout=90, pool=Path("C:/data/tg-devices.json"))
    assert answer["seen"] == [90.0, str(Path("C:/data/tg-devices.json"))]
    assert waits == [tg_login.START_WAIT * 2]
    token, answer = tg_login.start(env, "1.2.9 Новый", "79001234567", "10.0.0.1:8000:l:p", "", "999")
    assert answer["seen"] == [None, None] and waits[-1] == tg_login.START_WAIT


def test_slow_start_does_not_count_as_idle_time(env, monkeypatch, tmp_path):
    """Подключение через медленный прокси могло занять дольше IDLE: простой считаем от
    «нужен код», иначе вход убрали бы, едва человек получил поле для кода."""
    stub = tmp_path / "stub.py"
    stub.write_text("import json, sys\n"
                    "sys.stdin.buffer.readline()\n"
                    "print(json.dumps({'status': 'need_code', 'via': 'x', 'attempts': 3}), flush=True)\n"
                    "sys.stdin.buffer.readline()\n", encoding="utf-8")
    monkeypatch.setattr(tg_login, "SCRIPT", stub)
    clock = [1000.0]
    monkeypatch.setattr(tg_login.time, "monotonic", lambda: clock[0])
    real = tg_login._hear

    def slow(login, wait):
        answer = real(login, 30)
        clock[0] += 500.0                           # ответ пришёл через 500 с > IDLE
        return answer

    monkeypatch.setattr(tg_login, "_hear", slow)
    token, answer = tg_login.start(env, "1.2.9 Новый", "79001234567", "10.0.0.1:8000:l:p", "",
                                   "999", timeout=90)
    assert answer["status"] == "need_code"
    try:
        tg_login.reap()
        assert token in tg_login._logins                        # только что ответил — живёт
        tg_login.reap(now=clock[0] + tg_login.IDLE * 1.5)
        assert token in tg_login._logins                        # срок простоя растянут вдвое
        tg_login.reap(now=clock[0] + tg_login.IDLE * 2.5)
        assert token not in tg_login._logins
    finally:
        for login in list(tg_login._logins.values()):
            tg_login._forget(login)


# --- запросы сайта -------------------------------------------------------------------

def test_settings_are_shown_with_defaults_limits_and_the_device_list(site, env):
    r = site.get("/api/tg/settings", headers=_hdr("77"))
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["values"] == d["defaults"] == tg_settings.defaults()
    assert d["limits"]["check_pause_min"] == [1.0, 600.0]
    assert d["devices_custom"] is False and d["devices_error"] == ""
    assert d["devices"] == tg_config.load_pool()


def test_settings_are_saved_from_the_site_by_admin_and_issuer_only(site, env):
    body = {"values": {"check_pause_min": 2, "check_pause_max": 6}}
    assert site.post("/api/tg/settings", json=body, headers=_hdr("55")).status_code == 403
    assert site.get("/api/tg/settings", headers=_hdr("55")).status_code == 403
    assert tg_settings.current() == tg_settings.defaults()
    r = site.post("/api/tg/settings", json=body, headers=_hdr("77"))
    assert r.status_code == 200, r.text
    assert r.json()["values"]["check_pause_min"] == 2.0
    assert tg_settings.current()["check_pause_max"] == 6.0


def test_bad_settings_from_the_site_come_back_as_a_readable_error(site, env):
    r = site.post("/api/tg/settings", headers=_hdr("999"),
                  json={"values": {"check_pause_min": 90, "check_pause_max": 10}})
    assert r.status_code == 400 and "«от» больше" in r.json()["detail"]
    assert r.json()["detail"][0].isupper()
    assert tg_settings.current() == tg_settings.defaults()


def test_device_list_is_saved_and_dropped_from_the_site(site, env):
    assert site.post("/api/tg/devices", json=POOL, headers=_hdr("55")).status_code == 403
    assert site.delete("/api/tg/devices", headers=_hdr("55")).status_code == 403
    r = site.post("/api/tg/devices", json=POOL, headers=_hdr("77"))
    assert r.status_code == 200, r.text
    assert r.json()["devices_custom"] is True and r.json()["devices"] == POOL
    r = site.post("/api/tg/devices", json={**POOL, "sdk": []}, headers=_hdr("999"))
    assert r.status_code == 400 and "системы" in r.json()["detail"]
    assert tg_settings.read_pool() == (POOL, True)             # прежний свой список цел
    r = site.delete("/api/tg/devices", headers=_hdr("999"))
    assert r.status_code == 200 and r.json()["devices_custom"] is False
    assert r.json()["devices"] == tg_config.load_pool()


def test_broken_builtin_list_is_not_blamed_on_the_own_one(site, env, monkeypatch, tmp_path):
    bad = tmp_path / "builtin.json"
    bad.write_text("{", encoding="utf-8")
    monkeypatch.setattr(tg_config, "POOL_PATH", bad)
    d = site.get("/api/tg/settings", headers=_hdr("999")).json()
    assert d["devices_custom"] is False and d["devices_error"]
    assert d["devices"] == {key: [] for key in tg_config.POOL_KEYS}


def test_spoiled_own_list_is_reported_and_the_builtin_one_is_shown_to_edit(site, env):
    tg_settings.pool_file().write_text("{", encoding="utf-8")
    d = site.get("/api/tg/settings", headers=_hdr("999")).json()
    assert d["devices_custom"] is True and d["devices_error"]
    assert d["devices"] == tg_config.load_pool()
