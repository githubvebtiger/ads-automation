"""Фоновые задачи над Telegram-аккаунтами: очередь, исполнитель, проверка сессий.

Telegram и настоящие скрипты здесь не участвуют: вместо subprocess.run стоит
функция, отвечающая как скрипт. Проверяем обвязку — что итог каждого аккаунта
записан, занятый аккаунт никто не трогает дважды, отмена и перезапуск сайта не
оставляют задачу в подвешенном состоянии.
"""

import asyncio
import importlib.util
import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from service import bot
from core import db
from tg import tg_code, tg_jobs, tg_store
from panel import webapp, webauth

TOKEN = "123456:TEST_TOKEN_abcDEF"
GOOD = {"app_id": 2040, "app_hash": "0123456789abcdef", "device": "PC",
        "app_version": "5.0 x64", "sdk": "Windows 10", "lang_pack": "en",
        "system_lang_pack": "en-US", "proxy_attach": "10.0.0.1:8000:login:secret"}
GOOD_JSON = json.dumps(GOOD).encode()
ALIVE = {"status": "ok", "state": "alive", "user_id": 7, "username": "ivan",
         "first_name": "Иван", "last_name": "", "premium": False}


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(tg_store, "STORAGE", tmp_path / "storage_tg")
    monkeypatch.setattr(tg_code, "_locks", {})
    monkeypatch.setattr(tg_code, "_last_run", {})
    monkeypatch.setattr(tg_jobs, "LOCK_WAIT", 0.05)
    for name in ("TELEGRAM_ADMINS", "TELEGRAM_ISSUERS", "TELEGRAM_USERS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(bot, "ADMINS_FILE", tmp_path / "noadm.txt")
    monkeypatch.setattr(bot, "ISSUERS_FILE", tmp_path / "noiss.txt")
    monkeypatch.setattr(bot, "USERS_FILE", tmp_path / "nousr.txt")
    monkeypatch.setattr(webapp, "_bot_token", lambda: TOKEN)
    with db.connect() as conn:
        db.set_role(conn, "999", "admin")
        db.set_role(conn, "55", "user")
        gid = db.tg_add_group(conn, 2, "рилликс")
    return gid


def _account(gid, name, json_body=GOOD_JSON, session=b"S"):
    """Аккаунт с файлами на диске и записью в базе. Вернёт id."""
    files = {"session": session}
    if json_body is not None:
        files["json"] = json_body
    status, error = tg_store.save_client_files("рилликс", 2, name, files)
    with db.connect() as conn:
        return db.tg_upsert_client(conn, gid, name, status, error)


def _job(ids):
    with db.connect() as conn:
        rows = [(i, db.tg_get_client(conn, i)["name"]) for i in ids]
        return db.tg_job_create(conn, "check", rows, by="999")


def _script(answers):
    """Заглушка скрипта: один ответ на всех или свой по имени аккаунта. Помнит вызовы."""
    calls = []

    def fake(cmd, **kw):
        session = Path(cmd[cmd.index("--session") + 1])
        calls.append({"cmd": cmd, "name": session.stem, "timeout": kw.get("timeout")})
        answer = answers
        if isinstance(answers, dict) and session.stem in answers:
            answer = answers[session.stem]          # свой ответ для этого аккаунта
        if isinstance(answer, Exception):
            raise answer
        out = answer if isinstance(answer, str) else json.dumps(answer)
        return subprocess.CompletedProcess(cmd, 0, out, "")

    fake.calls = calls
    return fake


def _runner(answers, pauses=None):
    def pause(kind):
        if pauses is not None:
            pauses.append(kind.title)
        return 0
    script = _script(answers)
    return tg_jobs.Runner(run=script, pause=pause), script


def _items(job_id):
    with db.connect() as conn:
        return {i["name"]: i for i in db.tg_job_items(conn, job_id)}


def _client(cid):
    with db.connect() as conn:
        return db.tg_get_client(conn, cid)


# --- проверка сессий ---------------------------------------------------------------

def test_alive_session_is_remembered_with_its_owner(env):
    cid = _account(env, "1.2.1 Иван")
    job = _job([cid])
    runner, script = _runner(ALIVE)
    assert runner.run_next() is True
    c = _client(cid)
    assert c["check_state"] == "alive" and c["checked_at"]
    assert json.loads(c["tg_info"])["username"] == "ivan"
    item = _items(job)["1.2.1 Иван"]
    assert item["status"] == "ok" and item["result"]["state"] == "alive"
    with db.connect() as conn:
        assert db.tg_job_get(conn, job)["status"] == "done"
    assert runner.run_next() is False                      # очередь пуста


def test_script_gets_the_paths_built_from_the_database(env):
    cid = _account(env, "1.2.1 Иван")
    _job([cid])
    runner, script = _runner(ALIVE)
    runner.run_next()
    cmd = script.calls[0]["cmd"]
    session = cmd[cmd.index("--session") + 1]
    assert session.endswith("1.2.1 Иван.session") and "Сотрудник рилликс" in session
    assert cmd[cmd.index("--json") + 1].endswith("1.2.1 Иван.json")
    assert cmd[1].endswith("tg_check.py")
    assert "secret" not in " ".join(cmd)                   # прокси в командную строку не попадает


@pytest.mark.parametrize("state, text", [
    ("dead", "сессия отозвана"), ("banned", "аккаунт заблокирован"),
    ("network", "прокси не ответил вовремя"), ("flood", "Telegram просит подождать 300 с"),
])
def test_failed_check_keeps_the_reason(env, state, text):
    cid = _account(env, "1.2.1 Иван")
    job = _job([cid])
    runner, _ = _runner({"status": "error", "state": state, "message": text})
    runner.run_next()
    c = _client(cid)
    assert (c["check_state"], c["check_text"]) == (state, text)
    item = _items(job)["1.2.1 Иван"]
    assert item["status"] == "failed" and item["result"] == {"state": state, "message": text}


def test_failed_check_does_not_erase_what_we_knew_about_the_owner(env):
    """Сессия умерла — но чей это был аккаунт, помнить по-прежнему полезно."""
    cid = _account(env, "1.2.1 Иван")
    _job([cid])
    _runner(ALIVE)[0].run_next()
    _job([cid])
    _runner({"status": "error", "state": "dead", "message": "сессия отозвана"})[0].run_next()
    c = _client(cid)
    assert c["check_state"] == "dead" and json.loads(c["tg_info"])["username"] == "ivan"


def test_bad_json_is_skipped_not_reported_as_a_dead_session(env):
    """Скрипт сам сказал «JSON не годится» (файл испортили после загрузки)."""
    cid = _account(env, "1.2.1 Иван")
    job = _job([cid])
    runner, _ = _runner({"status": "error", "state": "config", "message": "в JSON нет: sdk"})
    runner.run_next()
    assert _items(job)["1.2.1 Иван"]["status"] == "skipped"
    assert _client(cid)["check_state"] == "config"


def test_account_without_files_is_skipped_without_touching_telegram(env):
    ready = _account(env, "1.2.1 Готов")
    broken = _account(env, "1.2.2 Без конфига", json_body=None)
    job = _job([broken, ready])
    pauses = []
    runner, script = _runner(ALIVE, pauses)
    runner.run_next()
    assert [c["name"] for c in script.calls] == ["1.2.1 Готов"]
    item = _items(job)["1.2.2 Без конфига"]
    assert item["status"] == "skipped" and "не хватает файлов" in item["result"]["message"]
    assert pauses == []                 # пропуск паузы не стоит, а после последнего её нет


def test_account_deleted_after_queuing_is_skipped(env):
    cid = _account(env, "1.2.1 Иван")
    job = _job([cid])
    with db.connect() as conn:
        db.tg_delete_client(conn, cid)
    runner, script = _runner(ALIVE)
    runner.run_next()
    assert script.calls == []
    assert _items(job)["1.2.1 Иван"]["result"]["message"] == "аккаунт удалён"


def test_pause_only_between_accounts_that_reached_telegram(env):
    ids = [_account(env, f"1.2.{n} Акк") for n in (1, 2, 3)]
    _job(ids)
    pauses = []
    runner, script = _runner(ALIVE, pauses)
    runner.run_next()
    assert len(script.calls) == 3 and len(pauses) == 2


@pytest.mark.parametrize("answer, state", [
    (subprocess.TimeoutExpired("x", 1), "network"),
    (OSError("нет питона"), "error"),
    ("Traceback (most recent call last):\nboom", "error"),
    ("", "error"),
])
def test_any_script_failure_becomes_a_recorded_result(env, answer, state):
    cid = _account(env, "1.2.1 Иван")
    job = _job([cid])
    runner, _ = _runner(answer)
    runner.run_next()
    item = _items(job)["1.2.1 Иван"]
    assert item["status"] == "failed" and item["result"]["state"] == state
    with db.connect() as conn:
        assert db.tg_job_get(conn, job)["status"] == "done"


def test_crash_inside_one_account_does_not_stop_the_job(env, monkeypatch):
    a, b = _account(env, "1.2.1 Первый"), _account(env, "1.2.2 Второй")
    job = _job([a, b])
    real = tg_jobs.FINISH["check"]

    def flaky(conn, client, data):
        if client["name"] == "1.2.1 Первый":
            raise RuntimeError("диск отвалился")
        return real(conn, client, data)

    monkeypatch.setitem(tg_jobs.FINISH, "check", flaky)
    _runner(ALIVE)[0].run_next()
    items = _items(job)
    assert items["1.2.1 Первый"]["status"] == "failed"
    assert "диск отвалился" in items["1.2.1 Первый"]["result"]["message"]
    assert items["1.2.2 Второй"]["status"] == "ok"


# --- замок на аккаунт: общий с выдачей кода --------------------------------------

def test_code_cannot_be_requested_while_the_job_holds_the_account(env):
    cid = _account(env, "1.2.1 Иван")
    _job([cid])
    c = _client(cid)
    session = tg_store.session_file(c["group_owner"], c["group_number"], c["name"])
    seen = {}

    def script(cmd, **kw):
        try:                            # в этот момент исполнитель держит замок
            tg_code.request_code(session, run=lambda *a, **k: pytest.fail("скрипт кода не зовём"))
        except tg_code.CodeError as exc:
            seen["refused"] = str(exc)
        return subprocess.CompletedProcess(cmd, 0, json.dumps(ALIVE), "")

    tg_jobs.Runner(run=script, pause=lambda k: 0).run_next()
    assert "уже идёт запрос" in seen["refused"]


def test_job_waits_for_a_running_code_request_then_reports_busy(env):
    cid = _account(env, "1.2.1 Иван")
    job = _job([cid])
    c = _client(cid)
    lock = tg_code.lock_for(tg_store.session_file(c["group_owner"], c["group_number"], c["name"]))
    lock.acquire()                      # по аккаунту «берут код» дольше, чем мы готовы ждать
    try:
        runner, script = _runner(ALIVE)
        runner.run_next()
    finally:
        lock.release()
    assert script.calls == []
    item = _items(job)["1.2.1 Иван"]
    assert item["status"] == "failed" and item["result"]["state"] == "busy"
    assert _client(cid)["check_state"] is None      # проверки не было — итог не выдумываем


# --- отмена и перезапуск ---------------------------------------------------------

def test_queued_job_is_cancelled_at_once(env):
    cid = _account(env, "1.2.1 Иван")
    job = _job([cid])
    with db.connect() as conn:
        assert db.tg_job_cancel(conn, job) == "cancelled"
        assert db.tg_job_cancel(conn, job) == ""            # повторно отменять нечего
        assert db.tg_busy_clients(conn) == set()
    runner, script = _runner(ALIVE)
    assert runner.run_next() is False and script.calls == []
    assert _items(job)["1.2.1 Иван"]["result"]["message"] == "задача отменена"


def test_running_job_stops_after_the_current_account(env):
    ids = [_account(env, f"1.2.{n} Акк") for n in (1, 2, 3)]
    job = _job(ids)

    def script(cmd, **kw):
        with db.connect() as conn:      # отмену нажали, пока шёл первый аккаунт
            assert db.tg_job_cancel(conn, job) == "cancelling"
        return subprocess.CompletedProcess(cmd, 0, json.dumps(ALIVE), "")

    tg_jobs.Runner(run=script, pause=lambda k: 0).run_next()
    items = _items(job)
    assert items["1.2.1 Акк"]["status"] == "ok"             # начатое доведено до конца
    assert [items[n]["status"] for n in ("1.2.2 Акк", "1.2.3 Акк")] == ["skipped", "skipped"]
    with db.connect() as conn:
        assert db.tg_job_get(conn, job)["status"] == "cancelled"
        assert db.tg_busy_clients(conn) == set()


def test_restart_marks_the_unfinished_job_instead_of_repeating_it(env):
    ids = [_account(env, f"1.2.{n} Акк") for n in (1, 2, 3)]
    job = _job(ids)
    with db.connect() as conn:          # сайт упал посреди второго аккаунта
        db.tg_job_start(conn, job)
        rows = db.tg_job_items(conn, job)
        db.tg_job_item_finish(conn, rows[0]["id"], "ok", {"state": "alive"})
        db.tg_job_item_start(conn, rows[1]["id"])
        assert db.tg_jobs_recover(conn) == 1
        assert db.tg_job_get(conn, job)["status"] == "interrupted"
        assert db.tg_busy_clients(conn) == set()
    items = _items(job)
    assert items["1.2.1 Акк"]["status"] == "ok"
    assert items["1.2.2 Акк"]["status"] == "failed"
    assert "исход неизвестен" in items["1.2.2 Акк"]["result"]["message"]
    assert items["1.2.3 Акк"]["status"] == "skipped"
    runner, script = _runner(ALIVE)
    assert runner.run_next() is False and script.calls == []   # сама не продолжается


def test_stopping_the_site_closes_the_job_as_interrupted(env):
    ids = [_account(env, f"1.2.{n} Акк") for n in (1, 2)]
    job = _job(ids)
    runner = tg_jobs.Runner(pause=lambda k: 0)

    def script(cmd, **kw):
        runner._stop.set()              # сайт останавливают во время первого аккаунта
        return subprocess.CompletedProcess(cmd, 0, json.dumps(ALIVE), "")

    runner._run = script
    runner.run_next()
    with db.connect() as conn:
        assert db.tg_job_get(conn, job)["status"] == "interrupted"
    assert _items(job)["1.2.2 Акк"]["status"] == "skipped"


def test_jobs_run_one_after_another_in_order(env):
    a, b = _account(env, "1.2.1 Первый"), _account(env, "1.2.2 Второй")
    first, second = _job([a]), _job([b])
    runner, script = _runner(ALIVE)
    assert runner.run_next() and runner.run_next() and not runner.run_next()
    assert [c["name"] for c in script.calls] == ["1.2.1 Первый", "1.2.2 Второй"]


def test_background_thread_picks_up_a_job_and_stops_cleanly(env):
    cid = _account(env, "1.2.1 Иван")
    done = threading.Event()

    def script(cmd, **kw):
        done.set()
        return subprocess.CompletedProcess(cmd, 0, json.dumps(ALIVE), "")

    runner = tg_jobs.Runner(run=script, pause=lambda k: 0)
    runner.start()
    try:
        job = _job([cid])
        runner.wake()
        assert done.wait(5)
    finally:
        runner.stop()
    assert not runner._thread.is_alive()
    with db.connect() as conn:
        assert db.tg_job_get(conn, job)["status"] == "done"


# --- сайт -------------------------------------------------------------------------

def _hdr(chat):
    return {"X-Telegram-Init-Data": webauth.build_init_data(TOKEN, {"id": chat})}


@pytest.fixture
def site(env, monkeypatch):
    monkeypatch.setattr(tg_jobs, "runner", tg_jobs.Runner(run=_script(ALIVE), pause=lambda k: 0))
    return TestClient(webapp.app, base_url="https://testserver")


def test_employee_cannot_start_or_see_jobs(site, env):
    cid = _account(env, "1.2.1 Иван")
    assert site.post("/api/tg/jobs", json={"kind": "check", "client_ids": [cid]},
                     headers=_hdr(55)).status_code == 403
    assert site.get("/api/tg/jobs", headers=_hdr(55)).status_code == 403
    assert site.post("/api/tg/jobs/1/cancel", headers=_hdr(55)).status_code == 403


def test_group_check_takes_ready_accounts_and_says_what_was_left_out(site, env):
    _account(env, "1.2.1 Готов")
    _account(env, "1.2.2 Без конфига", json_body=None)
    r = site.post("/api/tg/jobs", json={"kind": "check", "group_id": env}, headers=_hdr(999))
    assert r.json() == {"ok": True, "id": 1, "total": 1,
                        "skipped_not_ready": 1, "skipped_busy": 0, "skipped_unfit": 0}
    listing = site.get("/api/tg/jobs", headers=_hdr(999)).json()
    assert listing["active"] is True
    assert listing["items"][0]["title"] == "Проверка сессий"
    assert listing["items"][0]["counts"] == {"queued": 1}

    tg_jobs.runner.run_next()
    detail = site.get("/api/tg/jobs/1", headers=_hdr(999)).json()
    assert detail["job"]["status"] == "done"
    assert detail["items"][0]["result"]["username"] == "ivan"
    clients = site.get(f"/api/tg/clients?group_id={env}", headers=_hdr(999)).json()["items"]
    ready = next(c for c in clients if c["name"] == "1.2.1 Готов")
    assert ready["check_state"] == "alive" and ready["tg_info"]["username"] == "ivan"
    assert ready["busy"] is False


def test_same_account_is_not_queued_twice(site, env):
    cid = _account(env, "1.2.1 Иван")
    body = {"kind": "check", "client_ids": [cid, cid]}
    assert site.post("/api/tg/jobs", json=body, headers=_hdr(999)).json()["total"] == 1
    again = site.post("/api/tg/jobs", json=body, headers=_hdr(999))
    assert again.status_code == 400 and "уже в очереди" in again.json()["detail"]


@pytest.mark.parametrize("body, code", [
    ({"kind": "взорвать", "client_ids": [1]}, 400),
    ({"kind": "check"}, 400),
    ({"kind": "check", "group_id": 9999}, 404),
    ({"kind": "check", "client_ids": [9999]}, 400),
])
def test_bad_job_requests_are_refused(site, env, body, code):
    assert site.post("/api/tg/jobs", json=body, headers=_hdr(999)).status_code == code


def test_files_of_a_busy_account_cannot_be_moved_replaced_or_deleted(site, env):
    cid = _account(env, "1.2.1 Иван")
    site.post("/api/tg/jobs", json={"kind": "check", "client_ids": [cid]}, headers=_hdr(999))
    h = _hdr(999)
    item = site.get(f"/api/tg/clients?group_id={env}", headers=h).json()["items"][0]
    assert item["busy"] is True
    assert site.post(f"/api/tg/groups/{env}/title", json={"title": "Новое"}, headers=h).status_code == 409
    assert site.post(f"/api/tg/groups/{env}/assign", json={"owner": "другой"}, headers=h).status_code == 409
    assert site.delete(f"/api/tg/groups/{env}", headers=h).status_code == 409
    assert site.delete(f"/api/tg/clients/{cid}", headers=h).status_code == 409
    up = site.post("/api/tg/upload", data={"group_id": env}, headers=h, files=[
        ("files", ("1.2.1 Иван.session", b"NEW", "application/octet-stream")),
        ("files", ("1.2.2 Новый.session", b"S", "application/octet-stream")),
        ("files", ("1.2.2 Новый.json", GOOD_JSON, "application/octet-stream"))]).json()
    assert up["saved"] == 1 and any("фоновая задача" in e for e in up["errors"])
    assert tg_store.session_file("рилликс", 2, "1.2.1 Иван").read_bytes() == b"S"

    tg_jobs.runner.run_next()           # задача закончилась — всё снова можно
    assert site.post(f"/api/tg/groups/{env}/title", json={"title": "Новое"}, headers=h).status_code == 200


def test_cancel_endpoint(site, env):
    cid = _account(env, "1.2.1 Иван")
    job = site.post("/api/tg/jobs", json={"kind": "check", "client_ids": [cid]},
                    headers=_hdr(999)).json()["id"]
    assert site.post(f"/api/tg/jobs/{job}/cancel", headers=_hdr(999)).json() == {
        "ok": True, "status": "cancelled"}
    assert site.post(f"/api/tg/jobs/{job}/cancel", headers=_hdr(999)).status_code == 400
    assert site.post("/api/tg/jobs/9999/cancel", headers=_hdr(999)).status_code == 404


def test_new_session_file_forgets_the_old_check(site, env):
    cid = _account(env, "1.2.1 Иван")
    with db.connect() as conn:
        db.tg_set_check(conn, cid, "dead", "сессия отозвана", {"username": "ivan"})
    h = _hdr(999)
    site.post("/api/tg/upload", data={"group_id": env}, headers=h,
              files=[("files", ("1.2.1 Иван.json", GOOD_JSON, "application/octet-stream"))])
    assert _client(cid)["check_state"] == "dead"            # сменили только конфиг
    site.post("/api/tg/upload", data={"group_id": env}, headers=h,
              files=[("files", ("1.2.1 Иван.session", b"NEW", "application/octet-stream"))])
    c = _client(cid)
    assert c["check_state"] is None and c["tg_info"] is None


def test_old_database_gets_the_check_columns(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    raw = sqlite3.connect(path)
    raw.execute("CREATE TABLE tg_clients (id INTEGER PRIMARY KEY AUTOINCREMENT, group_id INTEGER, "
                "name TEXT, status TEXT, error TEXT, created_at TEXT, updated_at TEXT)")
    raw.execute("INSERT INTO tg_clients(group_id, name, status) VALUES(1, '1.2.1 Иван', 'ready')")
    raw.commit()
    raw.close()
    with db.connect(path) as conn:
        row = dict(conn.execute("SELECT * FROM tg_clients").fetchone())
        assert row["name"] == "1.2.1 Иван" and row["check_state"] is None
        assert db.tg_jobs_recent(conn) == []


# --- скрипты: перевод ошибок и сама проверка -------------------------------------

def _ops(name):
    ops = Path(__file__).resolve().parent.parent / "ops"
    if str(ops) not in sys.path:
        sys.path.insert(0, str(ops))    # скрипты импортируют tg_common как соседа
    spec = importlib.util.spec_from_file_location(name + "_under_test", ops / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _err(name, *bases, **attrs):
    return type(name, bases or (Exception,), attrs)


@pytest.mark.parametrize("exc, state, said", [
    (_err("FloodWaitError", seconds=300)(), "flood", "300 с"),
    (_err("SessionRevokedError")(), "dead", "отозвана"),
    (_err("AuthKeyUnregisteredError")(), "dead", "не действует"),
    (_err("AuthKeyDuplicatedError", _err("AuthKeyError"))(), "dead", "с двух адресов"),
    (_err("UserDeactivatedBanError")(), "banned", "заблокирован"),
    (_err("PhoneNumberBannedError")(), "banned", "номер"),
    (_err("SessionPasswordNeededError")(), "need_2fa", "пароль"),
    (_err("ProxyError")("auth failed"), "network", "прокси"),
    (asyncio.TimeoutError(), "network", "таймаут"),
    (ConnectionResetError(), "network", "нет связи"),
    (ConnectionError("Connection to Telegram failed 5 time(s)"), "network", "нет связи"),
    (RuntimeError("database is locked"), "busy", "занят"),
    (_err("AuthKeyNotFound")(), "error", "не узнаёт ключ"),
    (ValueError("что-то новое"), "error", "ValueError: что-то новое"),
])
def test_errors_are_translated_by_class_name(exc, state, said):
    err = _ops("tg_common").explain(exc)
    assert err.state == state and said in str(err)


def test_real_telethon_errors_land_in_the_same_buckets():
    """Таблица составлена по именам классов — сверяем её с настоящей библиотекой."""
    errors = pytest.importorskip("telethon.errors")
    common = _ops("tg_common")
    expect = {"FloodWaitError": "flood", "SessionRevokedError": "dead",
              "SessionExpiredError": "dead", "AuthKeyUnregisteredError": "dead",
              "AuthKeyDuplicatedError": "dead", "UserDeactivatedBanError": "banned",
              "UserDeactivatedError": "banned", "PhoneNumberBannedError": "banned",
              "SessionPasswordNeededError": "need_2fa"}
    for name, state in expect.items():
        exc = getattr(errors, name)(request=None)
        assert common.explain(exc).state == state, name


class _Me:
    id, username, first_name, last_name, premium, phone = 7, "ivan", "Иван", None, True, "7900"


class _Client:
    """Подставной клиент. Профиль отдаёт на прямой запрос (client(request)), как
    его и спрашивает tg_common.authorized_me — без is_user_authorized()."""

    def __init__(self, authorized=True, boom=None, refuse=None):
        self.authorized, self.boom, self.refuse, self.closed = authorized, boom, refuse, False

    async def connect(self):
        if self.boom:
            raise self.boom

    async def __call__(self, request):
        if self.refuse:
            raise self.refuse
        if not self.authorized:
            raise _err("AuthKeyUnregisteredError", _err("UnauthorizedError"))()
        return [_Me()]

    async def disconnect(self): self.closed = True


def _check_cli(monkeypatch, capsys, tmp_path, client, cfg=GOOD):
    check = _ops("tg_check")
    session = tmp_path / "1.2.1 Иван.session"
    session.write_bytes(b"S")
    (tmp_path / "1.2.1 Иван.json").write_text(json.dumps(cfg), encoding="utf-8")
    made = {}

    def make(session_path, config, **kw):
        made.update(session=session_path, cfg=config, kw=kw)
        return client

    monkeypatch.setattr(check.tg_common, "make_client", make)
    monkeypatch.setattr(check.tg_common, "self_request", lambda: "who-am-i")  # telethon тут нет

    async def spam(client, timeout):
        return {"spam": "free", "spam_until": "", "spam_text": "Good news"}
    monkeypatch.setattr(check.tg_common, "spam_status", spam)
    monkeypatch.setattr(sys, "argv", ["tg_check.py", "--session", str(session)])
    code = check.main()
    return code, json.loads(capsys.readouterr().out.strip().splitlines()[-1]), made


def test_check_script_reports_the_owner_without_the_phone(monkeypatch, capsys, tmp_path):
    client = _Client()
    code, out, made = _check_cli(monkeypatch, capsys, tmp_path, client)
    assert code == 0 and client.closed
    assert out == {"status": "ok", "state": "alive", "user_id": 7, "username": "ivan",
                   "first_name": "Иван", "last_name": "", "premium": True,
                   "spam": "free", "spam_until": "", "spam_text": "Good news"}
    assert made["kw"] == {"receive_updates": False}


def test_check_script_says_dead_for_an_unauthorized_session(monkeypatch, capsys, tmp_path):
    client = _Client(authorized=False)
    code, out, _ = _check_cli(monkeypatch, capsys, tmp_path, client)
    assert code == 1 and out["state"] == "dead" and client.closed


def test_check_script_does_not_call_a_flooded_or_banned_account_dead(monkeypatch, capsys,
                                                                    tmp_path):
    """is_user_authorized() превращал любую ошибку Telegram в «не авторизована»: живой
    аккаунт под флудом получал «нужен новый файл сессии» и шёл на замену."""
    flood = _err("FloodWaitError", seconds=40)()
    code, out, _ = _check_cli(monkeypatch, capsys, tmp_path, _Client(refuse=flood))
    assert (code, out["state"], out["wait"]) == (1, "flood", 40)
    ban = _err("UserDeactivatedBanError", _err("UnauthorizedError"))()
    code, out, _ = _check_cli(monkeypatch, capsys, tmp_path, _Client(refuse=ban))
    assert (code, out["state"]) == (1, "banned")
    oops = _err("ServerError")("internal")
    code, out, _ = _check_cli(monkeypatch, capsys, tmp_path, _Client(refuse=oops))
    assert (code, out["state"]) == (1, "error")


def test_check_script_does_not_open_a_session_another_process_holds(monkeypatch, capsys,
                                                                    tmp_path):
    from tg import tg_lock
    other = tg_lock.session_lock(tmp_path / "1.2.1 Иван.session")
    assert other.acquire()
    try:
        code, out, made = _check_cli(monkeypatch, capsys, tmp_path, _Client())
    finally:
        other.release()
    assert (code, out["state"]) == (1, "busy") and made == {}
    code, out, _ = _check_cli(monkeypatch, capsys, tmp_path, _Client())
    assert code == 0                               # замок отпущен — проверка проходит


def test_check_script_names_a_missing_session_file_not_the_json(monkeypatch, capsys, tmp_path):
    check = _ops("tg_check")
    monkeypatch.setattr(sys, "argv", ["tg_check.py", "--session", str(tmp_path / "нет.session")])
    assert check.main() == 1
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["state"] == "files" and "сесси" in out["message"]


def test_check_script_says_network_when_the_proxy_is_down(monkeypatch, capsys, tmp_path):
    client = _Client(boom=asyncio.TimeoutError())
    code, out, _ = _check_cli(monkeypatch, capsys, tmp_path, client)
    assert (code, out["state"]) == (1, "network") and client.closed


def test_check_script_stops_on_bad_json_before_connecting(monkeypatch, capsys, tmp_path):
    cfg = {k: v for k, v in GOOD.items() if k != "system_lang_pack"}
    code, out, made = _check_cli(monkeypatch, capsys, tmp_path, _Client(), cfg)
    assert (code, out["state"]) == (1, "config") and "язык системы" in out["message"]
    assert made == {}                    # клиент даже не создавался


def test_real_client_is_built_with_the_fingerprint_and_proxy(tmp_path, monkeypatch):
    """Сборка настоящего TelegramClient: отпечаток и прокси из JSON, без сети."""
    pytest.importorskip("telethon")
    common = _ops("tg_common")
    monkeypatch.setattr(common, "require_proxy_support", lambda: None)
    session = tmp_path / "1.2.1 Иван.session"

    async def build():                  # клиенту нужен цикл событий, сети — нет
        client = common.make_client(session, dict(GOOD), receive_updates=False)
        try:
            init = client._init_request
            assert (init.device_model, init.system_version, init.app_version) == (
                "PC", "Windows 10", "5.0 x64")
            assert (init.lang_code, init.system_lang_code) == ("en", "en-US")
            assert client._proxy == {"proxy_type": "socks5", "addr": "10.0.0.1", "port": 8000,
                                     "rdns": True, "username": "login", "password": "secret"}
            assert client.flood_sleep_threshold == 0
        finally:
            client.session.close()
    asyncio.run(build())


def test_client_is_not_built_when_the_proxy_library_is_missing(tmp_path, monkeypatch):
    """Без python-socks Telethon молча подключился бы напрямую, мимо прокси."""
    pytest.importorskip("telethon")
    common = _ops("tg_common")
    monkeypatch.setitem(sys.modules, "python_socks", None)      # импорт даст ImportError
    with pytest.raises(common.ScriptError, match="python-socks"):
        common.make_client(tmp_path / "1.2.1 Иван.session", dict(GOOD))


# --- то, что нашло ревью -----------------------------------------------------------

def test_database_hiccup_mid_job_does_not_leave_it_running_forever(env, monkeypatch):
    """Брошенная «в работе» задача держала бы аккаунты занятыми до перезапуска сайта."""
    import sqlite3
    ids = [_account(env, f"1.2.{n} Акк") for n in (1, 2, 3)]
    job = _job(ids)
    real, calls = db.tg_job_item_start, []

    def flaky(conn, item_id, now=None):
        calls.append(item_id)
        if len(calls) == 2:
            raise sqlite3.OperationalError("database is locked")
        return real(conn, item_id, now)

    monkeypatch.setattr(db, "tg_job_item_start", flaky)
    runner, script = _runner(ALIVE)
    assert runner.run_next() is True
    with db.connect() as conn:
        assert db.tg_job_get(conn, job)["status"] == "interrupted"
        assert db.tg_busy_clients(conn) == set()
    items = _items(job)
    assert items["1.2.1 Акк"]["status"] == "ok"
    assert [items[n]["status"] for n in ("1.2.2 Акк", "1.2.3 Акк")] == ["skipped", "skipped"]


def test_item_left_running_when_a_job_closes_is_marked_unknown(env):
    cid = _account(env, "1.2.1 Иван")
    job = _job([cid])
    with db.connect() as conn:
        db.tg_job_start(conn, job)
        db.tg_job_item_start(conn, db.tg_job_items(conn, job)[0]["id"])
        db.tg_job_finish(conn, job, "interrupted")
    item = _items(job)["1.2.1 Иван"]
    assert item["status"] == "failed" and "исход неизвестен" in item["result"]["message"]


def test_second_site_process_does_not_run_or_recover_the_queue(env):
    """Тестовая копия сайта на той же базе не должна трогать живую задачу."""
    cid = _account(env, "1.2.1 Иван")
    busy, go = threading.Event(), threading.Event()
    script = _script(ALIVE)

    def slow(cmd, **kw):                    # первый процесс занят аккаунтом, пока не отпустим
        busy.set()
        go.wait(10)
        return script(cmd, **kw)

    first = tg_jobs.Runner(run=slow, pause=lambda k: 0)
    second = tg_jobs.Runner(run=_script(ALIVE), pause=lambda k: 0)
    assert first.start() is True
    try:
        job = _job([cid])
        first.wake()
        assert busy.wait(10)                # «первый процесс» как раз работает над задачей
        assert second.start() is False
        try:
            second.wake()
            threading.Event().wait(0.3)     # второй успел бы тронуть очередь, если бы мог
            with db.connect() as conn:
                assert db.tg_job_get(conn, job)["status"] == "running"   # не «восстановлена»
            assert second._plock is None
        finally:
            second.stop()
    finally:
        go.set()
        first.stop()
    assert second.start() is True            # первый ушёл — очередь можно принять
    second.stop()


def test_waiting_site_process_takes_the_queue_over_when_the_first_one_goes(env, monkeypatch):
    """Раньше замок пробовали один раз при старте: погасили копию, державшую очередь, —
    и задачи принимались, но исполнять их было некому до перезапуска сайта."""
    monkeypatch.setattr(tg_jobs, "POLL", 0.05)
    cid = _account(env, "1.2.1 Иван")
    first = tg_jobs.Runner(run=_script(ALIVE), pause=lambda k: 0)
    second = tg_jobs.Runner(run=_script(ALIVE), pause=lambda k: 0)
    assert first.start() is True and second.start() is False
    try:
        first.stop()
        job = _job([cid])
        for _ in range(100):
            with db.connect() as conn:
                if db.tg_job_get(conn, job)["status"] == "done":
                    break
            threading.Event().wait(0.05)
        with db.connect() as conn:
            assert db.tg_job_get(conn, job)["status"] == "done"
    finally:
        second.stop()
        first.stop()


def test_job_the_database_refused_to_close_is_closed_on_the_next_pass(env, monkeypatch):
    """Не закрытая задача осталась бы «идёт» навсегда: её аккаунты заняты, а новую
    из очереди исполнитель не взял бы — берёт он только те, что ждут."""
    import sqlite3
    cid = _account(env, "1.2.1 Иван")
    job = _job([cid])
    real, fails = db.tg_job_finish, [1]

    def flaky(conn, job_id, status, now=None, **kw):
        if fails:
            fails.pop()
            raise sqlite3.OperationalError("database is locked")
        return real(conn, job_id, status, now, **kw)

    monkeypatch.setattr(db, "tg_job_finish", flaky)
    runner, script = _runner(ALIVE)
    with pytest.raises(sqlite3.OperationalError):
        runner.run_next()
    with db.connect() as conn:
        assert db.tg_job_get(conn, job)["status"] == "running"
    assert runner.run_next() is False            # долг закрыт, новых задач нет
    with db.connect() as conn:
        assert db.tg_job_get(conn, job)["status"] == "done"
        assert db.tg_busy_clients(conn) == set()
    assert len(script.calls) == 1                # аккаунт второй раз не трогали


def test_busy_answer_from_the_script_keeps_the_previous_check(env):
    """Скрипт сессию не открывал (её держал другой процесс) — о ней ничего нового."""
    cid = _account(env, "1.2.1 Иван")
    with db.connect() as conn:
        db.tg_set_check(conn, cid, "alive", "", {"username": "ivan"})
    job = _job([cid])
    runner, _ = _runner({"status": "error", "state": "busy", "message": "занят"})
    runner.run_next()
    item = _items(job)["1.2.1 Иван"]
    assert item["status"] == "failed" and item["result"]["state"] == "busy"
    assert _client(cid)["check_state"] == "alive"


def test_files_are_not_touched_while_another_process_works_with_the_session(site, env):
    """Идёт запрос кода (в этой копии сайта или в соседней): файл сессии открыт."""
    from tg import tg_lock
    cid = _account(env, "1.2.1 Иван")
    h = _hdr(999)
    other = tg_lock.session_lock(tg_store.session_file("рилликс", 2, "1.2.1 Иван"))
    assert other.acquire()
    try:
        up = site.post("/api/tg/upload", data={"group_id": env}, headers=h, files=[
            ("files", ("1.2.1 Иван.session", b"NEW", "application/octet-stream"))]).json()
        assert up["saved"] == 0 and any("сейчас работают" in e for e in up["errors"])
        assert tg_store.session_file("рилликс", 2, "1.2.1 Иван").read_bytes() == b"S"
        assert site.delete(f"/api/tg/clients/{cid}", headers=h).status_code == 409
        assert site.post(f"/api/tg/groups/{env}/title", json={"title": "Новое"},
                         headers=h).status_code == 409
        assert site.post(f"/api/tg/groups/{env}/assign", json={"owner": "другой"},
                         headers=h).status_code == 409
        assert site.delete(f"/api/tg/groups/{env}", headers=h).status_code == 409
    finally:
        other.release()
    with tg_code.lock_for(tg_store.session_file("рилликс", 2, "1.2.1 Иван")):   # код в этой копии
        assert site.delete(f"/api/tg/clients/{cid}", headers=h).status_code == 409
    assert site.delete(f"/api/tg/clients/{cid}", headers=h).status_code == 200


def test_fixed_json_forgets_a_verdict_that_was_about_the_json(site, env):
    cid = _account(env, "1.2.1 Иван")
    h = _hdr(999)
    for state in ("config", "network"):
        with db.connect() as conn:
            db.tg_set_check(conn, cid, state, "JSON не годится")
        site.post("/api/tg/upload", data={"group_id": env}, headers=h,
                  files=[("files", ("1.2.1 Иван.json", GOOD_JSON, "application/octet-stream"))])
        assert _client(cid)["check_state"] is None, state


def test_cancel_never_claims_a_job_the_runner_already_took(env):
    cid = _account(env, "1.2.1 Иван")
    job = _job([cid])
    with db.connect() as conn:
        assert db.tg_job_start(conn, job) is True
        assert db.tg_job_cancel(conn, job) == "cancelling"
        assert db.tg_job_get(conn, job)["status"] == "running"
        assert db.tg_job_items(conn, job)[0]["status"] == "queued"   # не «пропущен» заранее
        assert db.tg_job_start(conn, job) is False                   # и второй раз не взять


def test_script_gets_more_time_than_its_own_worst_case():
    common = _ops("tg_common")
    worst = common.CONNECT_TIMEOUT * 3 + 15      # подключение, авторизация, профиль, отключение
    assert tg_jobs.KINDS["check"].timeout > worst + 20


# --- находки ревью выложенного кода -------------------------------------------------

def test_upload_with_a_forbidden_character_is_a_line_in_the_report_not_a_crash(site, env):
    files = [("files", ("1.2.3 Иван: тест?.session", b"S", "application/octet-stream")),
             ("files", ("1.2.3 Иван: тест?.json", GOOD_JSON, "application/json")),
             ("files", ("1.2.4 Пётр.session", b"S", "application/octet-stream")),
             ("files", ("1.2.4 Пётр.json", GOOD_JSON, "application/json"))]
    r = site.post("/api/tg/upload", data={"group_id": str(env)}, files=files, headers=_hdr("999"))
    assert r.status_code == 200, r.text
    assert r.json()["saved"] == 1                         # второй аккаунт пачки лёг
    assert any("недопустимые символы" in e for e in r.json()["errors"])


def test_locks_live_next_to_the_database_not_in_a_per_user_temp_folder(monkeypatch, tmp_path):
    from tg import tg_lock
    monkeypatch.delenv("VK_TG_LOCK_DIR", raising=False)
    monkeypatch.setenv("VK_DB_PATH", str(tmp_path / "data" / "ads.db"))
    assert tg_lock.lock_dir() == tmp_path / "data" / "tg-locks"
    monkeypatch.delenv("VK_DB_PATH")
    assert tg_lock.lock_dir() == Path(tg_lock.__file__).parent.parent / "data" / "tg-locks"


def test_site_starts_even_if_the_queue_cannot_be_taken_right_now(env, monkeypatch):
    runner, _ = _runner(ALIVE)
    monkeypatch.setattr(tg_jobs, "POLL", 0.05)
    monkeypatch.setattr(db, "tg_jobs_recover",
                        lambda conn: (_ for _ in ()).throw(RuntimeError("database is locked")))
    try:
        assert runner.start() is False                    # не бросил — сайт поднимется
        assert runner._thread.is_alive()
    finally:
        runner.stop()


def test_account_moved_while_the_job_waited_for_it_is_not_called_broken(env, monkeypatch):
    cid = _account(env, "1.2.1 Иван")
    job = _job([cid])
    session = tg_store.session_file("рилликс", 2, "1.2.1 Иван")
    real = tg_code.lock_for

    class Moving:
        """Замок, за время ожидания которого группу успели переименовать."""
        def __init__(self, lock): self.lock = lock
        def acquire(self, timeout=None):
            with db.connect() as conn:
                tg_store.rename_group("рилликс", 2, "", "Рилликс")
                db.tg_set_title(conn, env, "Рилликс")
            return self.lock.acquire(timeout=timeout)
        def release(self): self.lock.release()

    monkeypatch.setattr(tg_code, "lock_for", lambda path: Moving(real(path)))
    runner, script = _runner(ALIVE)
    runner.run_next()
    item = _items(job)["1.2.1 Иван"]
    assert not script.calls and item["status"] == "failed" and item["result"]["state"] == "busy"
    assert _client(cid)["check_state"] is None            # вердикта «файлы не в порядке» нет
    assert not session.exists()                           # файл и правда уже в другом месте
