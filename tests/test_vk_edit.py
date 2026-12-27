"""Правка профилей VK: разбор таблицы, очередь, исполнитель, API и итог скрипта."""

import json
import re
import os
import subprocess
from datetime import date
from pathlib import Path

import pytest

from core import db
from vk import vk_edit

import importlib.util  # noqa: E402

# скрипт ops/vk_edit.py грузим под своим именем: «vk_edit» занято модулем очереди
_spec = importlib.util.spec_from_file_location(
    "ops_vk_edit", Path(__file__).resolve().parent.parent / "ops" / "vk_edit.py")
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)


@pytest.fixture(autouse=True)
def _no_last_save(monkeypatch):
    """Ответ VK на «Сохранить» из одного теста не должен попасть в другой."""
    monkeypatch.setitem(script.LAST_SAVE, "text", None)
    monkeypatch.setitem(script.LAST_SAVE, "toast", False)


@pytest.fixture
def base(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    return tmp_path


def _acc(name, vk_id="123456789", status="logged_in"):
    with db.connect() as c:
        db.upsert_account(c, {"name": name, "vk_login": "l", "vk_password": "p"})
        if vk_id:
            db.set_vk_id(c, name, vk_id)
        db.set_status(c, name, status)


# --- разбор ------------------------------------------------------------------

def test_parse_fio():
    assert vk_edit.parse_fio("  Иван   Петров ") == ("Иван", "Петров")
    assert vk_edit.parse_fio("Анна-Мария О'Нил") == ("Анна-Мария", "О'Нил")
    for bad in ("Иван", "Иван Петрович Сидоров", "Иван 123", ""):
        with pytest.raises(ValueError):
            vk_edit.parse_fio(bad)


def test_parse_sex():
    assert vk_edit.parse_sex("М") == "m" and vk_edit.parse_sex("жен.") == "f"
    assert vk_edit.parse_sex("female") == "f"
    with pytest.raises(ValueError):
        vk_edit.parse_sex("?")


def test_parse_bday():
    today = date(2026, 12, 19)
    assert vk_edit.parse_bday("1.2.1990", today) == "01.02.1990"
    assert vk_edit.parse_bday("1990-02-01", today) == "01.02.1990"
    assert vk_edit.parse_bday("19/12/2012", today) == "19.12.2012"      # ровно 14
    for bad in ("31.02.1990", "20.12.2012", "01.01.1900", "1990"):
        with pytest.raises(ValueError):
            vk_edit.parse_bday(bad, today)


def test_norm_vk_id():
    assert vk_edit.norm_vk_id("id123456789") == "123456789"
    assert vk_edit.norm_vk_id("https://vk.com/id42 ") == "42"
    assert vk_edit.norm_vk_id("123 | Иван") == "123"
    assert vk_edit.norm_vk_id("vk.ru/Durov") == "durov"
    assert vk_edit.norm_vk_id("") == "" and vk_edit.norm_vk_id("а б") == ""


def test_plan_item_and_steps():
    p = vk_edit.plan_item({"fio": "Иван Петров", "sex": "м", "bday": "01.02.1990",
                           "city": " Санкт-Петербург ", "photo": "a.jpg"}, {"a.jpg"})
    assert p == {"first": "Иван", "last": "Петров", "sex": "m", "bday": "01.02.1990",
                 "city": "Санкт-Петербург", "photo": "a.jpg"}
    assert vk_edit.steps_of(p) == ["name", "sex", "bday", "city", "photo"]
    assert vk_edit.steps_of({"city": "X"}) == ["city"]
    with pytest.raises(ValueError, match="не загружено"):
        vk_edit.plan_item({"photo": "b.jpg"}, {"a.jpg"})
    with pytest.raises(ValueError, match="нечего"):
        vk_edit.plan_item({"fio": " "}, set())


def test_safe_file_name():
    assert vk_edit.safe_file_name("..\\..\\x/1.1.1 Денис.JPG") == "1.1.1 Денис.jpg"
    assert vk_edit.safe_file_name("a<b>.png") == "a_b_.png"


# --- очередь -----------------------------------------------------------------

def test_queue_lifecycle(base):
    with db.connect() as c:
        a, b = db.vk_edit_add(c, "b1", [("A", {"city": "X"}), ("B", {"city": "Y"})], "me")
        assert db.vk_edit_busy(c) == {"A", "B"}
        assert db.vk_edit_next(c)["id"] == a
        assert db.vk_edit_start(c, a) and not db.vk_edit_start(c, a)
        assert db.vk_edit_cancel(c, ["B"]) == ["B"]
        assert not db.vk_edit_start(c, b)                 # снятую не начать
        db.vk_edit_finish(c, a, "ok", {"done": ["city"]})
        last = db.vk_edit_latest(c)
    assert last["A"]["status"] == "ok" and last["A"]["result"]["done"] == ["city"]
    assert last["B"]["status"] == "cancelled"


def test_recover_marks_running_unknown(base):
    with db.connect() as c:
        a, b = db.vk_edit_add(c, "b1", [("A", {}), ("B", {})])
        db.vk_edit_start(c, a)
        assert db.vk_edit_recover(c) == 1
        assert db.vk_edit_get(c, a)["status"] == "failed"
        assert "исход неизвестен" in db.vk_edit_get(c, a)["result"]["message"]
        assert db.vk_edit_get(c, b)["status"] == "queued"   # очередь доделается


# --- исполнитель -------------------------------------------------------------

class FakeRun:
    def __init__(self, answers):
        self.answers = list(answers)
        self.payloads = []

    def __call__(self, cmd, input=None, **kw):
        self.payloads.append(json.loads(input))
        ans = self.answers.pop(0)
        if isinstance(ans, Exception):
            raise ans
        return subprocess.CompletedProcess(cmd, 0, stdout="log\n" + json.dumps(ans), stderr="")


def _runner(answers):
    run = FakeRun(answers)
    rests = []
    r = vk_edit.Runner(run=run, pause=lambda: rests.append(1) or 0)
    return r, run, rests


def _drain(r):
    while r.run_next():
        pass


def test_runner_passes_task_and_records(base, monkeypatch):
    monkeypatch.setattr(vk_edit, "SWEEP_AGE", -1)
    _acc("1.1.1 Ден", vk_id="id42")
    folder = vk_edit.files_root() / "b1"
    folder.mkdir(parents=True)
    (folder / "a.jpg").write_bytes(b"\xff\xd8\xff")
    with db.connect() as c:
        db.vk_edit_add(c, "b1", [("1.1.1 Ден", {"first": "И", "last": "П", "photo": "a.jpg"})])
    r, run, _ = _runner([{"status": "ok", "stage": "steps", "done": ["name", "photo"]}])
    _drain(r)
    p = run.payloads[0]
    assert p["vk_id"] == "42" and p["steps"] == ["name", "photo"]
    assert p["photo"] == str(folder / "a.jpg")
    assert p["budget"] < vk_edit.TIMEOUT and p["run_lock"].endswith("vk-edit-run.lock")
    with db.connect() as c:
        assert db.vk_edit_latest(c)["1.1.1 Ден"]["status"] == "ok"
    assert not folder.exists()                    # отправка закончена — фото убраны


def test_runner_skips_without_id_or_account(base):
    _acc("A", vk_id="")
    with db.connect() as c:
        db.vk_edit_add(c, "b1", [("A", {"city": "X"}), ("Нет", {"city": "X"})])
    r, run, rests = _runner([])
    _drain(r)
    assert run.payloads == [] and rests == []     # скрипт не звали, паузы не было
    with db.connect() as c:
        last = db.vk_edit_latest(c)
    assert last["A"]["status"] == "skipped" and "ID" in last["A"]["result"]["message"]
    assert last["Нет"]["status"] == "skipped"


def test_runner_pauses_only_after_touched(base):
    for n in ("A", "B", "C"):
        _acc(n)
    with db.connect() as c:
        db.vk_edit_add(c, "b1", [(n, {"city": "X"}) for n in ("A", "B", "C")])
    r, run, rests = _runner([
        {"status": "skipped", "stage": "preflight", "message": "занят"},
        {"status": "ok", "stage": "steps", "done": ["city"]},
        {"status": "ok", "stage": "steps", "done": ["city"]}])
    _drain(r)
    assert len(run.payloads) == 3 and len(rests) == 1


def test_runner_pause_survives_empty_queue_and_cancel(base):
    for n in ("A", "B", "C"):
        _acc(n)
    with db.connect() as c:
        db.vk_edit_add(c, "b1", [("A", {"city": "X"})])
    run = FakeRun([{"status": "ok", "stage": "steps", "done": ["city"]}] * 2)
    r = vk_edit.Runner(run=run, pause=lambda: 0.4)
    _drain(r)
    with db.connect() as c:          # очередь опустела — и тут же новая отправка
        db.vk_edit_add(c, "b2", [("B", {"city": "X"}), ("C", {"city": "X"})])
    assert r.run_next() and len(run.payloads) == 1     # сначала ждёт, не правит
    with db.connect() as c:
        db.vk_edit_cancel(c, ["B"])  # пока ждали, строку сняли
    _drain(r)
    assert [p["name"] for p in run.payloads] == ["A", "C"]


def test_runner_waits_for_old_script_after_restart(base):
    from tg.tg_lock import ProcessLock
    _acc("A")
    with db.connect() as c:
        (a,) = db.vk_edit_add(c, "b1", [("A", {"city": "X"})])
        db.vk_edit_start(c, a)
    old = ProcessLock(vk_edit.run_lock_path())
    assert old.acquire()             # скрипт от прежнего процесса ещё работает
    r = vk_edit.Runner(run=FakeRun([]), pause=lambda: 0)
    try:
        assert not r._own()
        with db.connect() as c:
            assert db.vk_edit_get(c, a)["status"] == "running"
    finally:
        old.release()
    assert r._own()
    with db.connect() as c:
        assert db.vk_edit_get(c, a)["status"] == "failed"
    assert r._rest[0] and r._rest[1]  # оборванная правка — пауза и перед следующей
    r._plock.release()


def test_sweep_keeps_fresh_folders(base):
    d = vk_edit.files_root() / "gone"
    d.mkdir(parents=True)
    vk_edit.sweep()
    assert d.exists()                # только что записали — отправка ещё не в базе
    os.utime(d, (0, 0))
    vk_edit.sweep()
    assert not d.exists()


def test_runner_halt_cancels_rest_of_batch(base):
    for n in ("A", "B", "C"):
        _acc(n)
    with db.connect() as c:
        db.vk_edit_add(c, "b1", [("A", {"city": "X"}), ("B", {"city": "X"})])
        db.vk_edit_add(c, "b2", [("C", {"city": "X"})])
    r, run, _ = _runner([
        {"status": "failed", "stage": "steps", "halt": True, "message": "VK показал капчу"},
        {"status": "ok", "stage": "steps", "done": ["city"]}])
    _drain(r)
    with db.connect() as c:
        last = db.vk_edit_latest(c)
    assert last["B"]["status"] == "cancelled" and "капчу" in last["B"]["result"]["message"]
    assert last["C"]["status"] == "ok"            # другая отправка своё доделала


def test_runner_antik_down_three_times_stops_all(base):
    for n in "ABCD":
        _acc(n)
    with db.connect() as c:
        db.vk_edit_add(c, "b1", [(n, {"city": "X"}) for n in "ABCD"])
    down = {"status": "skipped", "stage": "preflight", "state": "antik", "message": "антик"}
    r, run, _ = _runner([down, down, down])
    _drain(r)
    with db.connect() as c:
        assert db.vk_edit_latest(c)["D"]["status"] == "cancelled"


def test_runner_bad_answer_and_timeout(base):
    _acc("A")
    _acc("B")
    with db.connect() as c:
        db.vk_edit_add(c, "b1", [("A", {"city": "X"}), ("B", {"city": "X"})])
    run_calls = []

    def run(cmd, **kw):
        run_calls.append(1)
        if len(run_calls) == 1:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Traceback\nBoom")
        raise subprocess.TimeoutExpired(cmd, 1)
    r = vk_edit.Runner(run=run, pause=lambda: 0)
    _drain(r)
    with db.connect() as c:
        last = db.vk_edit_latest(c)
    assert last["A"]["status"] == "failed" and "Boom" in last["A"]["result"]["message"]
    assert "исход неизвестен" in last["B"]["result"]["message"]


# --- API -----------------------------------------------------------------------

fastapi = pytest.importorskip("fastapi")


@pytest.fixture
def client(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from service import bot
    from panel import webapp, webauth
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    for env in ("TELEGRAM_ADMINS", "TELEGRAM_ISSUERS", "TELEGRAM_USERS"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setattr(bot, "ADMINS_FILE", tmp_path / "a.txt")
    monkeypatch.setattr(bot, "ISSUERS_FILE", tmp_path / "i.txt")
    monkeypatch.setattr(bot, "USERS_FILE", tmp_path / "u.txt")
    monkeypatch.setattr(webapp, "_bot_token", lambda: "1:T")
    monkeypatch.setattr(vk_edit.runner, "wake", lambda: None)
    with db.connect() as c:
        db.set_role(c, "1", "admin")
        db.set_role(c, "2", "issuer")
    cl = TestClient(webapp.app, base_url="https://testserver")
    cl.hdr = lambda uid: {"X-Telegram-Init-Data": webauth.build_init_data("1:T", {"id": uid})}
    return cl


JPG = b"\xff\xd8\xff" + b"0" * 10


def _post(cl, items, files=(), uid=1):
    return cl.post("/api/vk/edit", headers=cl.hdr(uid),
                   data={"plan": json.dumps({"items": items})},
                   files=[("photos", (n, b, "image/jpeg")) for n, b in files])


def test_api_queues_and_saves_photos(client):
    _acc("A")
    _acc("B", vk_id="")
    _acc("C")
    r = _post(client, [{"name": "A", "fio": "Иван Петров", "photo": "x.jpg"},
                       {"name": "B", "city": "Москва"}, {"name": "C", "city": "Москва"}],
              files=[("x.jpg", JPG)])
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["queued"] == 2 and [s["name"] for s in d["skipped"]] == ["B"]
    with db.connect() as c:
        rows = {e["name"]: e for e in db.vk_edit_latest(c).values()}
    p = rows["A"]["params"]
    assert p["photo"] == "001.jpg"
    assert (vk_edit.files_root() / rows["A"]["batch"] / p["photo"]).read_bytes() == JPG
    # второй раз — уже в очереди
    r = _post(client, [{"name": "C", "city": "Москва"}])
    assert r.status_code == 400 and "уже в очереди" in r.json()["detail"]


def test_api_admin_only_and_validates(client):
    _acc("A")
    assert _post(client, [{"name": "A", "city": "Москва"}], uid=2).status_code == 403
    r = _post(client, [{"name": "A", "fio": "Иван"}])
    assert r.status_code == 400 and "Имя Фамилия" in r.json()["detail"]
    r = _post(client, [{"name": "A", "photo": "x.jpg"}], files=[("x.jpg", b"not an image")])
    assert r.status_code == 400 and "не картинка" in r.json()["detail"]


def test_api_accounts_shows_edit_to_admin_only(client):
    _acc("A")
    with db.connect() as c:
        (i,) = db.vk_edit_add(c, "b", [("A", {"city": "X"})])
        db.vk_edit_start(c, i)
        db.vk_edit_finish(c, i, "partial", {"done": ["city"], "failed": {"photo": "нет"},
                                            "message": "фото: нет", "stage": "steps"})
    adm = client.get("/api/accounts", headers=client.hdr(1)).json()["items"]
    v = next(x for x in adm if x["name"] == "A")["vk_edit"]
    assert v["status"] == "partial" and v["steps"] == ["city"] and v["failed"] == {"photo": "нет"}
    iss = client.get("/api/accounts", headers=client.hdr(2)).json()["items"]
    assert "vk_edit" not in next(x for x in iss if x["name"] == "A")


def test_api_accounts_shows_same_steps(client):
    _acc("A")
    with db.connect() as c:
        (i,) = db.vk_edit_add(c, "b", [("A", {"sex": "m", "city": "X"})])
        db.vk_edit_start(c, i)
        db.vk_edit_finish(c, i, "ok", {"done": ["sex", "city"], "same": ["sex"], "stage": "steps"})
    adm = client.get("/api/accounts", headers=client.hdr(1)).json()["items"]
    assert next(x for x in adm if x["name"] == "A")["vk_edit"]["same"] == ["sex"]


def test_api_cancel(client):
    _acc("A")
    _post(client, [{"name": "A", "city": "Москва"}])
    r = client.post("/api/vk/edit/cancel", headers=client.hdr(1), json={"names": ["A"]})
    assert r.json()["cancelled"] == ["A"]


# --- скрипт: итог ------------------------------------------------------------

def test_finish_statuses():
    t = {"steps": ["name", "city", "photo"]}
    ok = script.finish(t, {"done": ["name", "city"], "pending": [], "failed": {},
                           "stage": "steps"})
    assert ok["failed"] == {"photo": "не дошли"} and ok["status"] == "partial"
    full = script.finish(t, {"done": ["city", "photo"], "pending": ["name"], "failed": {},
                             "stage": "steps"})
    assert full["status"] == "ok"
    pre = script.finish(t, {"done": [], "pending": [], "failed": {}, "stage": "preflight",
                            "message": "занят: идёт замена"})
    assert pre["status"] == "skipped" and pre["message"] == "занят: идёт замена"
    bad = script.finish(t, {"done": [], "pending": [], "failed": {"city": "нет"},
                            "stage": "steps"})
    assert bad["status"] == "failed" and bad["message"].startswith("город: нет")


def test_run_skips_without_opening(monkeypatch):
    task = {"name": "1.1.1 Ден", "vk_id": "42", "steps": ["city"], "city": "X"}
    monkeypatch.setattr(script.undetectable, "list_profiles", lambda: [])
    assert script.run(task)["state"] == "antik"
    profs = [{"id": "p1", "name": "1.1.1 Ден"}, {"id": "p2", "name": "1.1.1  ден"}]
    monkeypatch.setattr(script.undetectable, "list_profiles", lambda: profs)
    res = script.run(task)
    assert res["status"] == "skipped" and "2 профиля" in res["message"]
    monkeypatch.setattr(script.undetectable, "list_profiles", lambda: profs[:1])
    monkeypatch.setattr(script.check_vk, "busy_reason", lambda *a: "идёт замена")
    opened = []
    monkeypatch.setattr(script.check_vk, "check", lambda *a, **k: opened.append(1))
    res = script.run(task)
    assert res["status"] == "skipped" and "идёт замена" in res["message"] and not opened


def test_run_other_account_in_profile_is_untouched(monkeypatch):
    task = {"name": "A", "vk_id": "42", "steps": ["city"], "city": "X"}
    monkeypatch.setattr(script.undetectable, "list_profiles", lambda: [{"id": "p", "name": "A"}])
    monkeypatch.setattr(script.check_vk, "busy_reason", lambda *a: "")
    monkeypatch.setattr(script.check_vk, "look", lambda c, p: (script.check_vk.ALIVE, ""))
    monkeypatch.setattr(script, "session_ids", lambda page: {"777"})
    touched = []
    monkeypatch.setattr(script, "edit_city", lambda *a: touched.append(1))
    monkeypatch.setattr(script.check_vk, "check",
                        lambda prof, inspect=None, hold_min=0: inspect(object(), object()))
    res = script.run(task)
    assert res["status"] == "skipped" and "другой аккаунт" in res["message"] and not touched
    monkeypatch.setattr(script, "session_ids", lambda page: {"42"})
    monkeypatch.setattr(script, "edit_city",
                        lambda page, t, r: r["done"].append("city"))
    res = script.run(task)
    assert res["status"] == "ok" and res["done"] == ["city"]


def test_city_part():
    assert script.city_part("Москва, Россия") == "москва"
    assert script.city_part("Киров (Кировская обл.)") == "киров"
    assert script.city_part(" Орёл\nРоссия") == "орел"


class FakeOption:
    def __init__(self, first, full):
        self.first, self.full = first, full

    def evaluate(self, js):
        return self.first

    def inner_text(self, timeout=0):
        return self.full


def test_city_options_exact_name_and_region():
    kirov = FakeOption("Киров", "Киров\nКировская область")
    kaluga = FakeOption("Киров", "Киров\nКалужская область")
    kirovsk = FakeOption("Кировск", "Кировск\nМурманская область")
    want = script.city_want("Киров")
    assert want == ("киров", "")
    assert [script.option_matches(o, *want) for o in (kirovsk, kirov, kaluga)] == \
        [False, True, True]
    want = script.city_want("Киров, Калужская область")
    assert [script.option_matches(o, *want) for o in (kirov, kaluga)] == [False, True]


def _open(monkeypatch, close_fails=False):
    """check_vk.check без антика: inspect зовётся сразу, закрытие можно уронить."""
    monkeypatch.setattr(script.undetectable, "list_profiles", lambda: [{"id": "p", "name": "A"}])
    monkeypatch.setattr(script.check_vk, "busy_reason", lambda *a: "")
    monkeypatch.setattr(script, "pause", lambda *a: None)

    def check(prof, inspect=None, hold_min=0):
        try:
            return inspect(object(), object())
        finally:
            if close_fails:
                raise script.check_vk.LeftOpen("A")
    monkeypatch.setattr(script.check_vk, "check", check)


def test_run_captcha_in_preflight_halts(monkeypatch):
    _open(monkeypatch)
    monkeypatch.setattr(script.check_vk, "look", lambda c, p: (script.check_vk.UNCLEAR, "капча"))
    res = script.run({"name": "A", "vk_id": "42", "steps": ["city"], "city": "X"})
    assert res["halt"] and res["status"] == "skipped"


def test_run_keeps_halt_when_profile_left_open(monkeypatch):
    _open(monkeypatch, close_fails=True)
    monkeypatch.setattr(script, "preflight", lambda c, p, t: "42")

    def boom(page, t, r):
        raise script.Halt("VK показал капчу")
    monkeypatch.setattr(script, "edit_city", boom)
    res = script.run({"name": "A", "vk_id": "42", "steps": ["city"], "city": "X"})
    assert res["halt"] and "капчу" in res["message"] and "не закрылся" in res["message"]


def test_run_stops_steps_when_time_is_up(monkeypatch):
    _open(monkeypatch)
    monkeypatch.setattr(script, "preflight", lambda c, p, t: "42")
    calls = []
    monkeypatch.setattr(script, "edit_personal", lambda *a: calls.append("p"))
    monkeypatch.setattr(script, "edit_city", lambda *a: calls.append("c"))
    res = script.run({"name": "A", "vk_id": "42", "steps": ["sex", "city"], "sex": "m",
                      "city": "X", "budget": -1})
    assert not calls and res["status"] == "failed"
    assert "не хватило времени" in res["failed"]["city"]


def test_run_refuses_while_old_script_runs(monkeypatch, tmp_path):
    from tg.tg_lock import ProcessLock
    _open(monkeypatch)
    old = ProcessLock(tmp_path / "run.lock")
    assert old.acquire()
    try:
        res = script.run({"name": "A", "vk_id": "42", "steps": ["city"], "city": "X",
                          "run_lock": str(tmp_path / "run.lock")})
    finally:
        old.release()
    assert res["status"] == "skipped" and "прежняя правка" in res["message"]


def test_run_halt_reports_and_flags(monkeypatch):
    task = {"name": "A", "vk_id": "42", "steps": ["name", "city"], "first": "И", "last": "П",
            "city": "X"}
    monkeypatch.setattr(script.undetectable, "list_profiles", lambda: [{"id": "p", "name": "A"}])
    monkeypatch.setattr(script.check_vk, "busy_reason", lambda *a: "")
    monkeypatch.setattr(script, "preflight", lambda c, p, t: "42")

    def boom(page, t, r):
        r["done"].append("name")
        raise script.Halt("VK показал капчу")
    monkeypatch.setattr(script, "edit_personal", boom)
    monkeypatch.setattr(script, "pause", lambda *a: None)
    monkeypatch.setattr(script.check_vk, "check",
                        lambda prof, inspect=None, hold_min=0: inspect(object(), object()))
    res = script.run(task)
    assert res["halt"] and res["status"] == "partial"
    assert res["failed"] == {"city": "VK показал капчу"}


# --- фото из папок -------------------------------------------------------------

def _photos(root):
    """Как на сервере: Фото\\Работа фото\\<сотрудник>\\<место>\\фото."""
    base = root / "Фото" / "Работа фото"
    tree = {"Нокс (Альва)": ["1. Илья", "4. Илья", "2. Никита"],
            "Дарси (Мисти)": ["9. Руслан Леонов", "1. Егор Шальков", "15. Егор Алдошин"],
            "Дарси Личные": ["1 - Денис"],
            "Фред (Эго)": ["11.  Антон Пименов"],
            "Фред (Эго) — старые до 15.12": ["11.  Антон Пименов"]}
    for person, slots in tree.items():
        for s in slots:
            (base / person / s).mkdir(parents=True)
            (base / person / s / f"{s}.jpg").write_bytes(JPG)
    (base / "Нокс (Альва)" / "Даты.txt").write_text("x", encoding="utf-8")
    return root / "Фото"


def test_photo_match_by_folder_and_name(tmp_path):
    people = vk_edit.photo_people(_photos(tmp_path))
    m = lambda n, f: vk_edit.match_photo(people, n, f)
    got = m("1.1.2 Илья Васильев", "[Нокс] Альва 1")       # два «Ильи» — решает номер
    assert (got["person"], got["slot"]) == ("Нокс (Альва)", "1. Илья")
    got = m("9.1.5 Руслан Павлович", "[Мисти] Дарси 2")     # имя, номер не нужен
    assert got["slot"] == "9. Руслан Леонов"
    got = m("3.1.1 Руслан Петров", "[Мисти] Дарси 1")       # номер другой — всё равно по имени
    assert got["slot"] == "9. Руслан Леонов"
    got = m("11.2.1 Антон Пименов", "[Эго] Фред 1")         # «старые до 15.12» не подходят
    assert got["person"] == "Фред (Эго)"
    assert m("1.1.1 Денис Иванов", "Дарси Личные")["person"] == "Дарси Личные"
    assert "номер не помог" in m("7.1.1 Егор Новый", "[Мисти] Дарси 1")["why"]
    assert "нет места" in m("2.1.1 Пётр Пётров", "[Нокс] Альва 1")["why"]
    assert "нет папки фото" in m("1.1.1 Илья", "[Зевс] Вегас 1")["why"]
    assert "не указана папка" in m("1.1.1 Илья", "")["why"]


def test_photo_folder_with_hyphen_means_either_name(tmp_path):
    """«Гоблин (Эльвенто-Демвос)» — фото и для Эльвенто, и для Демвоса; «старые» — нет."""
    def people(*names):
        for n in names:
            (tmp_path / n / "1 Сергей").mkdir(parents=True, exist_ok=True)
            (tmp_path / n / "1 Сергей" / "1.jpg").write_bytes(JPG)
        return vk_edit.photo_people(tmp_path)
    main, old = "Гоблин (Эльвенто-Демвос)", "Гоблин (Эльвенто-Демвос) — старые до 20.12"
    ps = people(main, old, "Нокс (Альва)")
    m = lambda f: vk_edit.match_photo(ps, "1.4.1 Сергей Иванов", f)
    for f in ("[Гоблин] Эльвенто 1", "[Гоблин] Демвос 4", "[Гоблин] Эльвенто-Демвос 1",
              "Гоблин-Демвос 2 пачка", "[Гоблин] Эльвиенто 3", "[Гоблин] Эльвенто Резерв 1"):
        assert m(f).get("person") == main, f
    for f in ("[Новый] Гоблин 1", "[Зевс] Демвос 1", "[Нокс] Эльвенто 1"):
        assert "нет папки фото" in m(f)["why"], f
    # появилась отдельная папка одного из них — она точнее, но только для него
    ps = people("Гоблин (Эльвенто)")
    assert m("[Гоблин] Эльвенто 1")["person"] == "Гоблин (Эльвенто)"
    assert m("[Гоблин] Демвос 1")["person"] == main
    assert m("[Гоблин] Эльвенто-Демвос 1")["person"] == main


def test_photo_folders_of_every_employee(tmp_path):
    """Папки с фото с сервера и папки антика, как они названы на деле."""
    for n in ("Вегас (Зевс)", "Гоблин (Эльвенто-Демвос)", "Горилла (Лисбоа)", "Дарси (Мисти)",
              "Дарси Личные", "Декстер", "Нокс (Альва)", "Риликс", "Фред (Эго)",
              "Фред (Эго) — старые до 15.12"):
        (tmp_path / n / "1 Сергей").mkdir(parents=True)
        (tmp_path / n / "1 Сергей" / "1.jpg").write_bytes(JPG)
    ps = vk_edit.photo_people(tmp_path)
    m = lambda f: vk_edit.match_photo(ps, "1.4.1 Сергей Иванов", f)
    for person, folders in {
        "Вегас (Зевс)": ("[Вегас] Зевс  5", "[Зевс] Вегас 1", "[Вегас] 1", "[Вегас] Резерв 2"),
        "Гоблин (Эльвенто-Демвос)": ("[Гоблин] Демвос 4", "[Гоблин] Эльвенто 6", "[Гоблин] 1",
                                     "Эльвиенто 3 пачка", "Демвос 2 [запас]"),
        "Горилла (Лисбоа)": ("[Лисбоа] Горилла 1", "[Лисбоа] Горилла Резерв 2", "Горилла 3 пачка"),
        "Дарси (Мисти)": ("[Мисти] Дарси 6", "[Мисти]  дарси 1", "Дарси 5 пачка", "[Мисти] 1"),
        "Дарси Личные": ("Дарси Личные", "[Дарси] Личные 1", "[Мисти] Дарси Личные 1"),
        "Декстер": ("[Декстер] Зевс 1", "[Декстер] Запас 1", "Декстер 1 пачка"),
        "Нокс (Альва)": ("[Нокс] Альва Резерв 1", "[Альва] Нокс 3", "Нокс 2 пачка", "Альва 3 папка"),
        "Риликс": ("[Рилликс] 2", "[Рилликс] Резерв 1", "[Риликс] Рилликс 1", "Рилликс 2 себе"),
        "Фред (Эго)": ("[Его] Фред 1", "[Эго] Фред 1", "[Его] Фред Резерв 2", "[Фред] 1",
                       "Его 1 пачка", "Пачка 6 Фред ВК"),
    }.items():
        for f in folders:
            assert m(f).get("person") == person, (f, m(f))
    # чужое слово или общее на двоих имя — не угадываем
    for f in ("[Новый] Гоблин 1", "[Новый] Дарси 1", "[Мисти] Зевс 3 пачка", "[Нокс] Эльвенто 1",
              "Зевс 3 пачка", "[Фред] Кто 1", "Пачка 3 Эссенс ВК", "Резерв 1", "7"):
        assert "нет папки фото" in m(f)["why"], (f, m(f))


# таблица городов как её прислали: «кто ⇥ город ⇥ второе имя», с лишними пробелами
CITIES = ("Вегас\tРостов-на-Дону\tZeus\nДарси \tРостов-на-Дону\t\nДекстер\tРостов-на-Дону\t\n"
          "Эго\tКонстантиновск\tФред \nЛисбоа\tБатайск\tГорилла\nМисти\tРостов-на-Дону\tДарси\n"
          "Гоблин\tРостов-на-Дону\tЭльвиенто\nНокс \tРостов-на-Дону\tАльва \nРилликс\tВоронеж\tРилликс\n")


def test_city_rules_by_antik_folder():
    rules = vk_edit.parse_city_rules(CITIES)
    assert len(rules) == 14              # второе имя — тоже сотрудник; Дарси и Рилликс уже в 1-м столбце
    c = lambda f: vk_edit.match_city(rules, f)
    assert c("[Его] Фред 1") == ("Константиновск", "")          # в антике «Его», в таблице «Эго»
    assert c("[Эго] Фред 1") == ("Константиновск", "")
    assert c("[Фред] Кто 1") == ("Константиновск", "")
    assert c("[Альва] Нокс 3")[0] == "Ростов-на-Дону"
    assert c("[Лисбоа] Горилла 2") == ("Батайск", "")
    assert c("[Мисти] Дарси 1")[0] == "Ростов-на-Дону"
    assert c("[Риликс] Риликс 1")[0] == "Воронеж"              # опечатка в одну букву
    assert c("[Гоблин] Эльвенто-Демвос 1")[0] == "Ростов-на-Дону"
    assert "нет города" in c("[Новый] Гоблин 1")[1]          # в скобках — не сотрудник из таблицы
    assert c("Дарси Личные")[0] == "Ростов-на-Дону"         # без скобок — любое слово папки
    assert "нет города" in c("[Зевсик] Кто-то 1")[1]
    assert "не указана папка" in c("")[1]
    two = vk_edit.parse_city_rules("Альфа\tМосква\nБета\tКазань")
    assert "разные города" in vk_edit.match_city(two, "Альфа Бета")[1]
    # второе имя не спорит с тем, кто сам стоит в первом столбце; заметки дальше — не сотрудники
    r2 = vk_edit.parse_city_rules("Дарси\tРостов-на-Дону\nМисти\tБатайск\tДарси\tстарые до 15.12")
    assert vk_edit.match_city(r2, "[Дарси] Кто 1") == ("Ростов-на-Дону", "")
    assert "нет города" in vk_edit.match_city(r2, "[Старые] Кто 1")[1]
    with pytest.raises(ValueError, match="строка 2"):
        vk_edit.parse_city_rules("Нокс\tРостов\nтолько имя")
    assert vk_edit.parse_city_rules("Нокс; Ростов-на-Дону; Альва") == [
        ({"нокс"}, "Ростов-на-Дону"), ({"альва"}, "Ростов-на-Дону")]


def test_photo_by_ref_stays_inside(tmp_path):
    root = _photos(tmp_path)
    (tmp_path / "secret.jpg").write_bytes(JPG)
    ok = vk_edit.photo_by_ref(root, "Работа фото/Нокс (Альва)/1. Илья/1. Илья.jpg")
    assert ok and ok.is_file()
    assert vk_edit.photo_by_ref(root, "../secret.jpg") is None
    for bad in ("//host/share/a.jpg", "\\\\host\\share\\a.jpg", "C:/x.jpg", "Работа фото/./x.jpg"):
        assert vk_edit.photo_by_ref(root, bad) is None
    assert vk_edit.photo_by_ref(root, "Работа фото/Нокс (Альва)/Даты.txt") is None


def test_api_photos_flow(client, tmp_path):
    root = _photos(tmp_path)
    _acc("1.1.2 Илья Васильев")
    _acc("2.1.1 Пётр Пётров")
    with db.connect() as c:
        db.set_folder(c, "1.1.2 Илья Васильев", "[Нокс] Альва 1")
        db.set_folder(c, "2.1.1 Пётр Пётров", "[Нокс] Альва 1")
    names = {"names": ["1.1.2 Илья Васильев", "2.1.1 Пётр Пётров"]}
    r = client.post("/api/vk/photos/match", headers=client.hdr(1), json=names)
    assert r.json() == {"dir": "", "cities": False,              # ни папки, ни городов
                        "items": {n: {} for n in names["names"]}}
    st = client.get("/api/vk/edit/settings", headers=client.hdr(1)).json()
    assert st == {"dir": "", "dir_ok": False, "cities": "", "saved": False}
    assert client.post("/api/vk/edit/settings", headers=client.hdr(2),
                       json={"dir": str(root)}).status_code == 403
    r = client.post("/api/vk/edit/settings", headers=client.hdr(1), json={"dir": str(tmp_path / "нет")})
    assert r.status_code == 400
    r = client.post("/api/vk/edit/settings", headers=client.hdr(1), json={"dir": "", "cities": "Нокс\tМосква!"})
    assert r.status_code == 400 and "строка 1" in r.json()["detail"]
    r = client.post("/api/vk/edit/settings", headers=client.hdr(1),   # кавычки из «Копировать путь»
                    json={"dir": f'"{root}"', "cities": CITIES})
    assert r.json()["rules"] == 14
    st = client.get("/api/vk/edit/settings", headers=client.hdr(1)).json()
    assert st["dir_ok"] and st["saved"] and st["cities"].count("\n") == 8
    items = client.post("/api/vk/photos/match", headers=client.hdr(1), json=names).json()["items"]
    it = items["1.1.2 Илья Васильев"]
    assert it["label"] == "Нокс (Альва) — 1. Илья.jpg" and "нет места" in items["2.1.1 Пётр Пётров"]["why"]
    assert it["city"] == "Ростов-на-Дону"
    f = client.get("/api/vk/photos/file", params={"ref": it["ref"]}, headers=client.hdr(1))
    assert f.status_code == 200 and f.content == JPG
    bad = client.get("/api/vk/photos/file", params={"ref": "../../x.jpg"}, headers=client.hdr(1))
    assert bad.status_code == 404
    # фото из папки браузер не пересылает: сервер берёт его по ссылке сам
    r = _post(client, [{"name": "1.1.2 Илья Васильев", "fio": "Илья Васильев", "photo": it["label"],
                        "photo_ref": it["ref"]}])
    assert r.status_code == 200 and r.json()["queued"] == 1
    with db.connect() as c:
        row = db.vk_edit_latest(c)["1.1.2 Илья Васильев"]
    assert (vk_edit.files_root() / row["batch"] / row["params"]["photo"]).read_bytes() == JPG
    r = _post(client, [{"name": "2.1.1 Пётр Пётров", "photo": "x.jpg", "photo_ref": "../../x.jpg"}])
    assert r.status_code == 400 and "не найдено" in r.json()["detail"]
    assert client.post("/api/vk/edit/settings", headers=client.hdr(1),
                       json={"dir": "\\\\host\\share"}).status_code == 400
    # папку угадали по пачке — фото по догадке не берём
    with db.connect() as c:
        db.set_folder(c, "1.1.2 Илья Васильев", "[Нокс] Альва 1", guess=True)
    items = client.post("/api/vk/photos/match", headers=client.hdr(1), json=names).json()["items"]
    assert "угадана" in items["1.1.2 Илья Васильев"]["why"]


class _El:
    """Поле формы «Мои данные» для edit_personal: value — что на странице."""
    def __init__(self, value=None):
        self.value = value
        self.first = self

    def count(self):
        return 0 if self.value is None else 1


def _personal(monkeypatch, form):
    monkeypatch.setattr(script, "goto", lambda *a: None)
    monkeypatch.setattr(script, "open_personal", lambda *a: None)
    monkeypatch.setattr(script, "pause", lambda *a: None)
    monkeypatch.setattr(script, "diag", lambda *a: None)
    monkeypatch.setattr(script, "body", lambda *a: "")
    monkeypatch.setattr(script, "personal_fields", lambda page: form)
    monkeypatch.setattr(script, "value_of", lambda el: el.value)
    monkeypatch.setattr(script, "type_into", lambda page, el, text: setattr(el, "value", text))
    saved = []
    monkeypatch.setattr(script, "press_save", lambda page, el, **k: saved.append(1) or "ok")
    return saved


def test_personal_sex_already_male_is_not_touched(monkeypatch):
    monkeypatch.setattr(script, "SAVE_PARTS", (("name", "sex", "bday"),))  # логика одного приёма
    form = {"first": _El("Илья"), "last": _El("Васильев"), "sex": _El("Мужской"),
            "date": [], "save": _El("")}
    monkeypatch.setattr(script, "choose", lambda *a: pytest.fail("пол уже мужской — список не трогаем"))
    saved = _personal(monkeypatch, form)
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    task = {"steps": ["name", "sex"], "first": "Илья", "last": "Васильев", "sex": "m"}
    script.edit_personal(None, task, res)
    assert not saved and res["done"] == ["name", "sex"] and res["same"] == ["name", "sex"]
    form["first"].value = "Пётр"                      # имя другое — сохраняем, пол всё равно «уже было»
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    task["first"] = "Илья"
    script.edit_personal(None, task, res)
    assert saved == [1] and res["done"] == ["name", "sex"] and res["same"] == ["sex"]


class _Combo:
    """Список VK для choose: закрыт, не нажимается или принимает выбор."""

    def __init__(self, value, locked=False, stuck=False, takes=True):
        self.value, self.locked, self.stuck, self.takes = value, locked, stuck, takes

    def evaluate(self, js, timeout=0):
        return self.locked

    def get_attribute(self, name, timeout=0):
        return None

    def click(self, timeout=0):
        if self.stuck:
            raise RuntimeError("Timeout 8000ms exceeded")


class _ComboPage:
    def __init__(self, combo, options, dialog=""):
        self.combo, self.options, self.dialog, self.keys = combo, options, dialog, []
        self.keyboard = self

    def press(self, k):
        self.keys.append(k)

    def locator(self, sel):
        page = self
        assert "role=\"option\"" in sel

        class Opt:
            def __init__(self, t):
                self.t = t

            def is_visible(self):
                return True

            def inner_text(self, timeout=0):
                return self.t

            def scroll_into_view_if_needed(self, timeout=0):
                pass

            def click(self, timeout=0):
                if page.combo.takes:
                    page.combo.value = self.t

        class L:
            def all(self):
                return [Opt(t) for t in page.options]
        return L()


def test_choose_says_why_list_did_not_change(monkeypatch):
    monkeypatch.setattr(script, "pause", lambda *a: None)
    monkeypatch.setattr(script, "value_of", lambda el: el.value)
    want = lambda t: script.norm(t) == "мужской"
    c = _Combo("Женский")
    assert script.choose(_ComboPage(c, ["Женский", "Мужской"]), c, want, "Пол") == ""
    assert c.value == "Мужской"
    c = _Combo("Женский", locked=True)
    assert "не даёт менять" in script.choose(_ComboPage(c, []), c, want, "Пол")
    c = _Combo("Женский", stuck=True)
    page = _ComboPage(c, [])
    monkeypatch.setattr(script, "dialog_text", lambda p: p.dialog)
    assert script.choose(page, c, want, "Пол") == "список «Пол» не нажимается"
    page.dialog = "изменение имени на проверке"
    assert script.choose(page, c, want, "Пол") == "мешает окно VK: «изменение имени на проверке»"
    assert page.keys == ["Escape"]
    c = _Combo("Женский", takes=False)             # нажали, а VK не выбрал — так и говорим
    assert script.choose(_ComboPage(c, ["Мужской"]), c, want, "Пол") == "VK не принял выбор в списке «Пол»"
    c = _Combo("Женский")
    assert "нет нужного значения" in script.choose(_ComboPage(c, ["Женский"]), c, want, "Пол")


def test_human_error_hides_playwright_text():
    class TimeoutError(Exception):
        pass
    e = TimeoutError('Locator.click: Timeout 30000ms exceeded.\nCall log:\n  - waiting for '
                     'get_by_role("combobox", name="Пол", exact=True)')
    assert script.human_error(e) == "VK не ответил вовремя: «Пол» не нажимается"
    assert "Call log" not in script.human_error(e)
    assert script.human_error(ValueError("")) == "сбой скрипта (ValueError) — подробности в логе"
    # свои сообщения уже словами — не прячем
    assert script.human_error(RuntimeError("страница не открылась: ERR_PROXY_CONNECTION_FAILED")) \
        == "страница не открылась: ERR_PROXY_CONNECTION_FAILED"


def test_personal_missing_sex_list_does_not_block_name(monkeypatch):
    form = {"first": _El("Пётр"), "last": _El("Петров"), "sex": _El(None),
            "date": [], "save": _El("")}
    saved = _personal(monkeypatch, form)
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    script.edit_personal(None, {"steps": ["name", "sex"], "first": "Илья", "last": "Васильев",
                                "sex": "m"}, res)
    assert saved == [1] and res["done"] == ["name"] and "не найден" in res["failed"]["sex"]


def test_random_bday_keeps_date_of_same_year(monkeypatch):
    assert vk_edit.plan_item({"bday": "05.07.1993", "bday_auto": True}, set())["bday_keep_year"]
    assert "bday_keep_year" not in vk_edit.plan_item({"bday": "05.07.1993"}, set())
    form = {"first": _El("Илья"), "last": _El("Васильев"), "sex": _El("Мужской"),
            "date": [_El("12"), _El("марта"), _El("1993")], "save": _El("")}
    monkeypatch.setattr(script, "choose", lambda *a: pytest.fail("год уже 1993 — дату не трогаем"))
    saved = _personal(monkeypatch, form)
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    task = {"steps": ["bday"], "bday": "05.07.1993", "bday_keep_year": True}
    script.edit_personal(None, task, res)
    assert not saved and res["same"] == ["bday"]
    # год другой (даже взрослый, 2003) — ставим выбранную дату
    form["date"][2].value = "2003"
    picked = []
    monkeypatch.setattr(script, "choose", lambda page, el, ok, what="": picked.append(1) or "")
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    script.edit_personal(None, task, res)
    # поддельный список значение не меняет — недозаполненную форму не сохраняем
    assert picked and not saved and "bday" in res["failed"]
    # без флага дата 1993 года, но другая — меняем
    form["date"][2].value = "1993"
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    picked.clear()
    script.edit_personal(None, {"steps": ["bday"], "bday": "05.07.1993"}, res)
    assert picked


class _LangPage:
    """Страница VK для шага «язык»: код языка, строка «Язык» в настройках, окно выбора."""

    def __init__(self, lang, row="", ru=True, after=0):
        self.lang, self.row, self.ru, self.after = lang, row, ru, after
        self.urls, self.clicks, self.keys = [], [], []
        self.keyboard = self

    def press(self, k):
        self.keys.append(k)

    def evaluate(self, js, arg=None):
        if "vke-ui-ru" in js:
            return getattr(self, "ui", False)
        if "window.vk.lang" in js:
            return self.lang
        if "data-vke-lang" in js:
            return self.row
        if "data-vke-ru" in js:
            return self.ru
        raise AssertionError(js)

    def wait_for_selector(self, *a, **k):
        pass

    def expect_navigation(self, **k):
        import contextlib
        return contextlib.nullcontext()

    def locator(self, sel):
        page = self

        class L:
            first = None

            def click(self, timeout=0):
                page.clicks.append(sel)
                if sel == "[data-vke-ru]":
                    page.lang = page.after
        L.first = L()
        return L()


def _lang(monkeypatch, page):
    monkeypatch.setattr(script, "goto", lambda p, url: page.urls.append(url))
    monkeypatch.setattr(script, "pause", lambda *a: None)
    monkeypatch.setattr(script, "watch", lambda *a: None)
    monkeypatch.setattr(script, "notices", lambda p: "")
    monkeypatch.setattr(script, "diag", lambda *a: None)


def test_lang_russian_or_unknown_is_not_touched(monkeypatch):
    for lang in (0, None, "0"):
        page = _LangPage(lang)
        _lang(monkeypatch, page)
        res = {}
        script.ensure_russian(page, {"name": "A"}, res)
        assert not page.urls and not page.clicks and "lang" not in res


def test_lang_switches_to_russian(monkeypatch):
    page = _LangPage(75)
    _lang(monkeypatch, page)
    res = {}
    script.ensure_russian(page, {"name": "A"}, res)
    assert page.urls == [script.SETTINGS_URL, script.vk_login.VK_FEED_URL]
    assert page.clicks == ["[data-vke-lang]", "[data-vke-ru]"] and res["lang"] == 75
    assert res["stage"] == "steps"      # язык поменяли — аккаунт уже не «не тронут»


def test_lang_switch_problems_skip_before_edits(monkeypatch):
    for kw, want, stage in (({"row": "нет строки «Язык»"}, "нет строки", None),
                            ({"ru": False}, "нет «Русского»", None),
                            ({"after": 75}, "после выбора", "steps")):
        page = _LangPage(75, **kw)
        _lang(monkeypatch, page)
        res = {}
        with pytest.raises(script.Skip) as e:
            script.ensure_russian(page, {"name": "A"}, res)
        assert want in str(e.value) and "код языка 75" in str(e.value)
        assert res.get("stage") == stage
    assert page.urls.count(script.vk_login.VK_FEED_URL) == 9   # 3 раза после каждого из 3 выборов
    assert page.keys == []          # окно закрываем только когда «Русского» в нём нет
    page = _LangPage(75, ru=False)
    _lang(monkeypatch, page)
    with pytest.raises(script.Skip):
        script.ensure_russian(page, {"name": "A"}, {})
    assert page.keys == ["Escape"] and "[data-vke-ru]" not in page.clicks


def test_lang_second_pick_when_first_did_not_apply(monkeypatch):
    page = _LangPage(3)
    _lang(monkeypatch, page)
    picks = []
    orig = page.locator

    def locator(sel):
        loc = orig(sel)
        if sel == "[data-vke-ru]":
            def click(timeout=0):
                picks.append(1)
                page.lang = 3 if len(picks) == 1 else 0     # VK применил только со второго
            loc.first.click = click
        return loc
    page.locator = locator
    res = {}
    script.ensure_russian(page, {"name": "A"}, res)
    assert len(picks) == 2 and page.lang == 0 and res["lang"] == 3


def test_run_failed_switch_after_click_is_not_untouched(monkeypatch):
    _open(monkeypatch)
    monkeypatch.setattr(script, "preflight", lambda c, p, t: "42")
    page = _LangPage(75, after=75)
    _lang(monkeypatch, page)
    monkeypatch.setattr(script.check_vk, "check",
                        lambda prof, inspect=None, hold_min=0: inspect(object(), page))
    res = script.run({"name": "A", "vk_id": "42", "steps": ["city"], "city": "X"})
    assert res["status"] == "failed" and res["stage"] == "steps"
    assert "после выбора" in res["failed"]["city"]


def test_personal_form_in_other_language_says_so(monkeypatch):
    _personal(monkeypatch, None)

    class P:
        def evaluate(self, js):
            return "vi"
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    script.edit_personal(P(), {"steps": ["sex"], "sex": "m"}, res)
    assert "не на русском (lang vi)" in res["failed"]["sex"]


def test_run_switches_language_before_steps(monkeypatch):
    _open(monkeypatch)
    monkeypatch.setattr(script, "preflight", lambda c, p, t: "42")
    order = []
    monkeypatch.setattr(script, "ensure_russian", lambda p, t, r: order.append("lang"))
    monkeypatch.setattr(script, "edit_city", lambda p, t, r: order.append("city"))
    script.run({"name": "A", "vk_id": "42", "steps": ["city"], "city": "X"})
    assert order == ["lang", "city"]

    def skip(p, t, r):
        raise script.Skip("VK не на русском")
    monkeypatch.setattr(script, "ensure_russian", skip)
    order.clear()
    res = script.run({"name": "A", "vk_id": "42", "steps": ["city"], "city": "X"})
    assert res["status"] == "skipped" and "не на русском" in res["message"] and not order


class _SavePage:
    """Страница для press_save: что появится после нажатия «Сохранить»."""

    def __init__(self, after="", alert=""):
        self.after, self.alert, self.clicked = after, alert, False
        self.alert_type, self.answer = "alert", None
        self.handler, self.keys, self.ok_clicks, self.net = None, [], 0, {}
        self.keyboard = self

    def on(self, ev, fn):
        if ev == "dialog":
            self.handler = fn
        else:
            self.net[ev] = fn

    def remove_listener(self, ev, fn):
        if ev == "dialog":
            assert fn is self.handler
            self.handler = None
        else:
            assert self.net.pop(ev) is fn

    def press(self, k):
        self.keys.append(k)

    def get_by_role(self, role, name=None):
        page = self

        class Ok:
            def is_visible(self):
                return True

            def click(self, timeout=0):
                page.ok_clicks += 1

        class L:
            def all(self):
                return [Ok()] if page.clicked and page.after else []
        return L()


class _Btn:
    def __init__(self, page):
        self.page = page

    def is_enabled(self, timeout=0):
        return True

    def click(self):
        self.page.clicked = True
        if self.page.alert and self.page.handler:
            page = self.page

            class D:
                message = page.alert
                type = page.alert_type

                def accept(self):
                    page.answer = "accept"

                def dismiss(self):
                    page.answer = "dismiss"
            self.page.handler(D())


def _save(monkeypatch, page):
    monkeypatch.setattr(script, "pause", lambda *a: None)
    monkeypatch.setattr(script, "watch", lambda *a: None)
    monkeypatch.setattr(script, "notices", lambda p: "")
    monkeypatch.setattr(script, "dialog_text", lambda p: "")
    monkeypatch.setattr(script, "body", lambda p: p.after if p.clicked else "")
    monkeypatch.setattr(script, "mark_notices", lambda p: None)
    monkeypatch.setattr(script, "fresh_notices", lambda p: getattr(p, "fresh", "") if p.clicked else "")


def test_save_glitch_window_is_closed_with_ok(monkeypatch):
    page = _SavePage(after="мои данные что-то пошло не так ок")
    _save(monkeypatch, page)
    assert script.press_save(page, _Btn(page)) == "error:" + script.GLITCH_TEXT
    assert page.ok_clicks == 1 and page.handler is None


def test_save_glitch_as_browser_alert(monkeypatch):
    page = _SavePage(alert="Что-то пошло не так")
    _save(monkeypatch, page)
    assert script.press_save(page, _Btn(page)) == "error:" + script.GLITCH_TEXT
    assert page.answer == "accept"
    page = _SavePage(alert="Другое окно")
    page.alert_type = "confirm"
    _save(monkeypatch, page)
    assert script.press_save(page, _Btn(page)) == "error:VK открыл окно: другое окно"
    assert page.answer == "dismiss"          # вопрос VK не подтверждаем


def test_save_glitch_wins_over_not_saved_word(monkeypatch):
    page = _SavePage(after="что-то пошло не так. изменения не сохранены")
    _save(monkeypatch, page)
    assert script.press_save(page, _Btn(page)) == "error:" + script.GLITCH_TEXT


def test_save_sees_fresh_toast_even_if_old_one_still_shown(monkeypatch):
    # «Изменения сохранены» от прошлого сохранения ещё висит — новая такая же всплывашка
    # всё равно считается ответом на это нажатие
    page = _SavePage(after="изменения сохранены")
    page.fresh = "изменения сохранены"
    _save(monkeypatch, page)
    monkeypatch.setattr(script, "body", lambda p: "изменения сохранены")
    assert script.press_save(page, _Btn(page)) == "saved"
    page = _SavePage(after="изменения сохранены")
    _save(monkeypatch, page)
    monkeypatch.setattr(script, "body", lambda p: "изменения сохранены")
    assert script.press_save(page, _Btn(page)) == "unknown"     # только старая — не ответ
    page = _SavePage(after="изменения не сохранены")
    page.fresh = "изменения не сохранены"
    _save(monkeypatch, page)
    assert script.press_save(page, _Btn(page)) == "unknown"


class _BoxBtn:
    """Кнопка «Сохранить» в окне аватарки: рядом галки (подпись → включена ли)."""

    def __init__(self, boxes, stuck=()):
        self.boxes, self.stuck = dict(boxes), set(stuck)

    def evaluate(self, js):
        return [{"i": i, "on": on, "text": t} for i, (t, on) in enumerate(self.boxes.items())]


class _BoxPage:
    def __init__(self, btn, label_works=True):
        self.btn, self.label_works, self.clicks = btn, label_works, []

    def locator(self, sel):
        page, i = self, int(re.search(r'"(\d+)"', sel).group(1))
        name = list(self.btn.boxes)[i]

        class L:
            first = None

            def click(self, timeout=0):
                page.clicks.append(("label", name))
                if page.label_works and name not in page.btn.stuck:
                    page.btn.boxes[name] = False

            def evaluate(self, js):
                page.clicks.append(("box", name))
                if name not in page.btn.stuck:
                    page.btn.boxes[name] = False
        loc = L()
        loc.first = loc
        return loc


def test_photo_publish_boxes_are_unchecked(monkeypatch):
    monkeypatch.setattr(script, "pause", lambda *a: None)
    btn = _BoxBtn({"Опубликовать в посте": True, "Опубликовать в истории": True, "Другое": True})
    page = _BoxPage(btn)
    assert script.unpublish(page, btn) == ""
    assert btn.boxes == {"Опубликовать в посте": False, "Опубликовать в истории": False,
                         "Другое": True}                       # чужую галку не трогаем
    btn = _BoxBtn({"Опубликовать в истории": True})
    page = _BoxPage(btn, label_works=False)                   # подпись не переключила
    assert script.unpublish(page, btn) == "" and ("box", "Опубликовать в истории") in page.clicks
    btn = _BoxBtn({"Опубликовать в посте": True}, stuck={"Опубликовать в посте"})
    assert script.unpublish(_BoxPage(btn), btn) == "опубликовать в посте"
    assert script.unpublish(_BoxPage(_BoxBtn({})), _BoxBtn({})) == ""
    assert script.PUBLISH.search("Опубликовать в посте") and script.PUBLISH.search("на стене")
    assert not script.PRIV_OK.search("Закрыть") and script.PRIV_OK.search("Да, закрыть")
    assert not script.PUBLISH.search("Показывать записи")
    btn = _BoxBtn({"": True})                                  # включена, подписи нет
    assert script.unpublish(_BoxPage(btn), btn) == "без подписи"


def test_personal_second_try_only_for_unsaved(monkeypatch):
    calls = []

    def once(page, task, res):
        calls.append(list(task["steps"]))
        if len(calls) == 1:
            res["done"].append("name")
            res["_pressed"].update(["name", "sex", "bday"])     # «Сохранить» нажимали
            res["failed"].update(sex="VK не сохранил пол", bday=script.GLITCH_TEXT)
        else:
            res["done"] += task["steps"]
            res["same"] += task["steps"]     # VK успел сохранить в первый заход
    monkeypatch.setattr(script, "_personal_once", once)
    monkeypatch.setattr(script, "pause", lambda *a: None)
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    script.edit_personal(None, {"steps": ["name", "sex", "bday", "city"]}, res)
    assert calls == [["name", "sex", "bday", "city"], ["sex", "bday"]]
    assert res["done"] == ["name", "sex", "bday"] and not res["failed"] and res["same"] == []
    calls.clear()
    res = {"done": [], "pending": [], "failed": {"sex": "список «Пол» не найден"}, "same": []}
    monkeypatch.setattr(script, "_personal_once", lambda p, t, r: calls.append(1))
    script.edit_personal(None, {"steps": ["sex"]}, res)
    assert calls == [1]                     # не «не сохранил» — второй заход не нужен
    # имя без явного сбоя не повторяем (могло уйти на проверку), и без времени — тоже
    calls.clear()
    res = {"done": [], "pending": [], "failed": {"name": "VK не сохранил имя"}, "same": []}
    script.edit_personal(None, {"steps": ["name"]}, res)
    assert calls == [1]
    calls.clear()
    res = {"done": [], "pending": [], "failed": {"sex": "VK не сохранил пол"}, "same": []}
    script.edit_personal(None, {"steps": ["sex"], "deadline_at": 0}, res)
    assert calls == [1] and res["failed"]["sex"] == "VK не сохранил пол"


def test_photo_menu_item_in_dropdown_not_only_dialog():
    class El:
        def __init__(self, vis=True):
            self.vis = vis

        def is_visible(self):
            return self.vis

    class Loc:
        def __init__(self, els):
            self.els = els

        def get_by_text(self, t, exact=False):
            return self

        def all(self):
            return self.els

    class Page:
        def __init__(self, dialog, menu, anywhere):
            self.d, self.m, self.a = dialog, menu, anywhere

        def locator(self, sel):
            return Loc(self.d if sel == "[role=dialog]" else self.m)

        def get_by_text(self, t, exact=False):
            return Loc(self.a)
    d, m, a = El(), El(), El()
    assert script.photo_menu_item(Page([d], [m], [a])) is d
    assert script.photo_menu_item(Page([El(False)], [m], [a])) is m
    assert script.photo_menu_item(Page([], [], [El(False), a])) is a      # выпадающий список
    assert script.photo_menu_item(Page([], [], [a, El()])) is None       # два таких — не гадаем
    assert script.photo_menu_item(Page([], [], [])) is None


def test_edit_view_shows_what_was_asked(client):
    from panel import webapp
    v = webapp._vk_edit_view({"status": "ok", "params": {
        "first": "Илья", "last": "Петров", "sex": "m", "bday": "01.02.1993",
        "photo": "001.jpg", "photo_label": "1.1.1.jpg"}, "result": {}})
    assert v["want"] == {"fio": "Илья Петров", "sex": "м", "bday": "01.02.1993",
                         "photo": "1.1.1.jpg"}          # города не было — его нет и тут
    assert webapp._vk_edit_view({"status": "queued", "params": {}})["want"] == {}


def test_edit_view_turns_old_raw_errors_into_words(client):
    from panel import webapp
    raw = ('сбой: TimeoutError: Locator.click: Timeout 30000ms exceeded.\nCall log:\n  - waiting '
           'for get_by_role("combobox", name="Пол')
    v = webapp._vk_edit_view({"status": "partial", "params": {"sex": "m"}, "result": {
        "failed": {"sex": raw, "bday": "кнопка «Сохранить» не нажимается — VK не принял введённое"},
        "message": "пол: " + raw + "; дата рождения: " + raw}})
    assert v["failed"]["sex"] == "VK не ответил вовремя: «Пол» не нажимается"
    assert v["failed"]["bday"] == "VK не дал сохранить — кнопка «Сохранить» неактивна"
    assert v["message"] == ("пол: VK не ответил вовремя: «Пол» не нажимается; "
                            "дата рождения: VK не ответил вовремя: «Пол» не нажимается")
    assert webapp._vk_edit_human("сбой: Error: Locator.fill: x\nCall log: y") == "сбой скрипта (Error)"
    # свои сообщения скрипта уже словами — их не трогаем
    assert webapp._vk_edit_human("сбой: RuntimeError: страница не открылась: ERR_PROXY") == \
        "страница не открылась: ERR_PROXY"


class _PrivPage:
    """Настройки → Приватность: значение «Закрытый профиль» и список после нажатия."""

    def __init__(self, value="открытый", opts=1, takes=True, row=""):
        self.value, self.opts, self.takes, self.row = value, opts, takes, row
        self.clicks, self.keys = [], []
        self.keyboard = self

    def press(self, k):
        self.keys.append(k)

    def evaluate(self, js):
        if js is script.FIND_PRIV:
            return {"why": self.row} if self.row else {"why": "", "value": self.value}
        if js is script.FIND_PRIV_OPT:
            return self.opts
        raise AssertionError(js)

    def locator(self, sel):
        page = self

        class L:
            def click(self, timeout=0):
                page.clicks.append(sel)
                if sel == "[data-vke-privopt]" and page.takes:
                    page.value = "закрытый"
        loc = L()
        loc.first = loc
        return loc

    def get_by_role(self, role, name=None):
        class D:
            def count(self):
                return 0
        return D()

    def on(self, ev, fn):
        self.handler = fn

    def remove_listener(self, ev, fn):
        self.handler = None


def _priv(monkeypatch):
    for f in ("goto", "pause", "watch", "diag"):
        monkeypatch.setattr(script, f, lambda *a: None)
    monkeypatch.setattr(script, "notices", lambda p: "")


def test_private_profile_is_closed_and_checked(monkeypatch):
    _priv(monkeypatch)
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    page = _PrivPage()
    script.edit_private(page, {"steps": ["private"]}, res)
    assert res["done"] == ["private"] and not res["same"] and not res["failed"]
    assert page.clicks == ["[data-vke-priv]", "[data-vke-privopt]"]
    # уже закрыт — не трогаем
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    page = _PrivPage(value="закрытый")
    script.edit_private(page, {"steps": ["private"]}, res)
    assert res["same"] == ["private"] and not page.clicks
    # в списке нет «Закрытый» или их два — не гадаем
    for n, why in ((0, "нет пункта"), (2, "пунктов «Закрытый» 2")):
        res = {"done": [], "pending": [], "failed": {}, "same": []}
        page = _PrivPage(opts=n)
        script.edit_private(page, {"steps": ["private"]}, res)
        assert why in res["failed"]["private"] and page.keys == ["Escape"]
    # VK не сохранил — говорим, что в настройках
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    script.edit_private(_PrivPage(takes=False), {"steps": ["private"]}, res)
    assert res["failed"]["private"] == "VK не закрыл профиль — в настройках «открытый»"
    # строки нет — так и пишем
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    script.edit_private(_PrivPage(row="нет строки «Закрытый профиль»"), {"steps": ["private"]}, res)
    assert res["failed"]["private"] == "нет строки «Закрытый профиль»"


def test_plan_private_only_when_asked():
    assert vk_edit.plan_item({"private": True}, set()) == {"private": True}
    assert vk_edit.steps_of({"private": True, "first": "А", "last": "Б"}) == ["name", "private"]
    with pytest.raises(ValueError):
        vk_edit.plan_item({"private": "false"}, set())      # только настоящее true


def test_personal_recheck_counts_what_vk_actually_saved(monkeypatch):
    # первый заход споткнулся о «Пол», а VK всё сохранил — засчитываем, второй заход не нужен
    form = {"first": _El("Илья"), "last": _El("Михайлович"), "sex": _El("Мужской"),
            "date": [_El("6"), _El("января"), _El("1993")], "save": _El("")}
    _personal(monkeypatch, form)
    calls = []

    def once(page, task, res):
        calls.append(list(task["steps"]))
        res["_pressed"].update(["sex", "bday"])
        raise RuntimeError("Timeout 30000ms exceeded. Call log: get_by_role(\"combobox\", name=\"Пол\")")
    monkeypatch.setattr(script, "_personal_once", once)
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    task = {"steps": ["sex", "bday"], "sex": "m", "bday": "06.01.1993"}
    script.edit_personal(None, task, res)
    assert calls == [["sex", "bday"]]                      # повтора не было
    assert res["done"] == ["sex", "bday"] and not res["failed"] and not res["same"]
    assert "_pressed" not in res                           # служебное в итог не уходит
    # «Сохранить» не жали, а на странице уже так — это «уже было»
    def once2(page, task, res):
        raise RuntimeError("Timeout 30000ms exceeded. Call log: x")
    monkeypatch.setattr(script, "_personal_once", once2)
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    script.edit_personal(None, task, res)
    assert res["same"] == ["sex", "bday"]
    # на странице не то — остаётся «не вышло» с понятной причиной
    form["sex"].value = "Женский"
    calls.clear()
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    monkeypatch.setattr(script, "_personal_once", once2)
    script.edit_personal(None, {"steps": ["sex"], "sex": "m"}, res)
    assert res["failed"]["sex"] == "VK не ответил вовремя — страница не отреагировала"


def test_personal_name_retried_only_if_not_sent(monkeypatch):
    calls = []

    def once(page, task, res):
        calls.append(list(task["steps"]))
        if len(calls) == 1:
            res["failed"]["name"] = "VK не ответил вовремя: «Введите имя» не нажимается"
        else:
            res["done"] += task["steps"]
    monkeypatch.setattr(script, "_personal_once", once)
    monkeypatch.setattr(script, "pause", lambda *a: None)
    monkeypatch.setattr(script, "_personal_recheck", lambda *a: None)
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    script.edit_personal(None, {"steps": ["name"]}, res)
    assert calls == [["name"], ["name"]] and res["done"] == ["name"]     # не отправляли — повторили
    calls.clear()

    def once_sent(page, task, res):
        calls.append(1)
        res["_pressed"].add("name")
        res["failed"]["name"] = "VK не ответил вовремя — страница не отреагировала"
    monkeypatch.setattr(script, "_personal_once", once_sent)
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    script.edit_personal(None, {"steps": ["name"]}, res)
    assert calls == [1]                     # уже отправили — вторую заявку на имя не шлём


def test_personal_glitch_reload_and_save_again(monkeypatch):
    """«Что-то пошло не так» — страницу перезагружаем и сохраняем ещё раз (как человек)."""
    monkeypatch.setattr(script, "SAME_PAGE_RESAVES", 0)  # здесь — повтор с перезагрузкой
    form = {"first": _El("Илья"), "last": _El("Васильев"), "sex": _El("Женский"),
            "date": [], "save": _El("")}
    _personal(monkeypatch, form)
    loads, answers = [], ["error:" + script.GLITCH_TEXT, "saved"]

    def reopen(*a):                       # перезагрузка: VK показывает то, что сохранено
        loads.append(1)
        form["sex"].value = stored["sex"]
    stored = {"sex": "Женский"}

    def save(page, el, **k):
        a = answers.pop(0)
        if a == "saved":
            stored["sex"] = form["sex"].value
        return a
    monkeypatch.setattr(script, "open_personal", reopen)
    monkeypatch.setattr(script, "press_save", save)
    monkeypatch.setattr(script, "choose", lambda page, el, ok, what="": setattr(el, "value", "Мужской") or "")
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    script.edit_personal(None, {"steps": ["sex"], "sex": "m"}, res)
    assert res["done"] == ["sex"] and not res["failed"] and not answers and res["same"] == []
    assert len(loads) == 3                # заход, повтор после сбоя, проверка


def test_personal_glitch_but_vk_saved_counts_done(monkeypatch):
    monkeypatch.setattr(script, "SAME_PAGE_RESAVES", 0)  # здесь — повтор с перезагрузкой
    form = {"first": _El("Илья"), "last": _El("Васильев"), "sex": _El("Женский"),
            "date": [], "save": _El("")}
    _personal(monkeypatch, form)
    saves = []
    monkeypatch.setattr(script, "press_save", lambda page, el, **k: saves.append(1) or "error:" + script.GLITCH_TEXT)
    monkeypatch.setattr(script, "choose", lambda page, el, ok, what="": setattr(el, "value", "Мужской") or "")
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    script.edit_personal(None, {"steps": ["sex"], "sex": "m"}, res)   # форма не перезагружается: «сохранено»
    assert saves == [1] and res["done"] == ["sex"] and res["same"] == [] and not res["failed"]


def test_personal_glitch_every_time_gives_up_once(monkeypatch):
    form = {"first": _El("Илья"), "last": _El("Васильев"), "sex": _El("Женский"),
            "date": [], "save": _El("")}
    _personal(monkeypatch, form)
    monkeypatch.setattr(script, "open_personal", lambda *a: setattr(form["sex"], "value", "Женский"))
    saves = []
    monkeypatch.setattr(script, "press_save", lambda page, el, **k: saves.append(1) or "error:" + script.SAVE_OFF)
    monkeypatch.setattr(script, "choose", lambda page, el, ok, what="": setattr(el, "value", "Мужской") or "")
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    script.edit_personal(None, {"steps": ["sex"], "sex": "m"}, res)
    # три нажатия в одном заходе — и второй заход уже не нужен
    assert len(saves) == script.SAVE_RETRIES + 1
    assert res["failed"]["sex"] == script.SAVE_OFF + script.AGAIN_TEXT


def test_runner_keeps_script_log(base, tmp_path):
    _acc("A")
    with db.connect() as c:
        db.vk_edit_add(c, "b1", [("A", {"city": "X"})])

    def run(cmd, **kw):
        return subprocess.CompletedProcess(
            cmd, 0, stdout=json.dumps({"status": "ok", "done": ["city"]}),
            stderr="шаг город\nпрокси user:secretpw@1.2.3.4:80\n")
    _drain(vk_edit.Runner(run=run, pause=lambda: 0))
    log = (vk_edit.LOG_DIR / "A_run.txt").read_text(encoding="utf-8")
    assert "шаг город" in log and "secretpw" not in log


def test_personal_glitch_does_not_resend_name(monkeypatch):
    monkeypatch.setattr(script, "SAVE_PARTS", (("name", "sex", "bday"),))  # логика одного приёма
    form = {"first": _El("Пётр"), "last": _El("Васильев"), "sex": _El("Женский"),
            "date": [], "save": _El("")}
    _personal(monkeypatch, form)
    stored = {"first": "Пётр", "sex": "Женский"}

    def reopen(*a):
        form["first"].value, form["sex"].value = stored["first"], stored["sex"]
    answers = ["error:" + script.GLITCH_TEXT, "saved"]
    typed = []

    def save(page, el, **k):
        a = answers.pop(0)
        if a == "saved":
            stored["sex"] = form["sex"].value
        return a
    monkeypatch.setattr(script, "open_personal", reopen)
    monkeypatch.setattr(script, "press_save", save)
    monkeypatch.setattr(script, "type_into", lambda page, el, text: typed.append(text) or setattr(el, "value", text))
    monkeypatch.setattr(script, "choose", lambda page, el, ok, what="": setattr(el, "value", "Мужской") or "")
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    script._personal_once(None, {"steps": ["name", "sex"], "first": "Илья", "last": "Васильев",
                                 "sex": "m"}, res)
    assert typed == ["Илья"]                          # имя ввели один раз
    assert res["done"] == ["sex"] and res["failed"] == {"name": script.GLITCH_TEXT}


def test_personal_glitch_retry_respects_deadline(monkeypatch):
    monkeypatch.setattr(script, "SAME_PAGE_RESAVES", 0)  # здесь — повтор с перезагрузкой
    form = {"first": _El("Илья"), "last": _El("Васильев"), "sex": _El("Женский"),
            "date": [], "save": _El("")}
    _personal(monkeypatch, form)
    monkeypatch.setattr(script, "open_personal", lambda *a: setattr(form["sex"], "value", "Женский"))
    saves = []
    monkeypatch.setattr(script, "press_save", lambda page, el, **k: saves.append(1) or "error:" + script.GLITCH_TEXT)
    monkeypatch.setattr(script, "choose", lambda page, el, ok, what="": setattr(el, "value", "Мужской") or "")
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    script._personal_once(None, {"steps": ["sex"], "sex": "m",
                                 "deadline_at": script.time.monotonic() + 200}, res)
    assert saves == [1] and res["failed"]["sex"] == script.GLITCH_TEXT


def test_press_save_counts_button_going_grey_as_saved(monkeypatch):
    """«Мои данные»: всплывашки нет, запрос вернулся, кнопка снова серая — VK принял."""
    class Req:
        method, resource_type = "POST", "xhr"

    class Grey(_Btn):
        def is_enabled(self, timeout=0):
            return not self.page.clicked

        def click(self):
            super().click()
            self.req = Req()
            self.page.net["request"](self.req)

    page = _SavePage(after="мои данные")
    _save(monkeypatch, page)
    btn = Grey(page)
    ticks = []

    def tick(*a):                         # запрос в пути первые три проверки
        ticks.append(1)
        if len(ticks) == 4:
            page.net["request"](Req())    # фоновый запрос — не наш, его не ждём
            page.net["requestfinished"](btn.req)
    monkeypatch.setattr(script, "pause", tick)
    assert script.press_save(page, btn, grey_ok=True) == "saved" and len(ticks) >= 5
    assert not page.net                   # слушатели сняты
    page = _SavePage(after="мои данные")
    _save(monkeypatch, page)
    btn = Grey(page)
    assert script.press_save(page, btn) == "unknown"            # без grey_ok — как раньше
    page = _SavePage(after="мои данные")
    _save(monkeypatch, page)
    btn = Grey(page)                      # запрос так и не вернулся — не «сохранено»
    ticks.clear()
    monkeypatch.setattr(script, "pause", lambda *a: ticks.append(1))
    assert script.press_save(page, btn, grey_ok=True) == "unknown"
    assert len(ticks) == 1 + 30 + 40      # пауза после «стала активной», ждали и его


def test_choose_closes_glitch_window(monkeypatch):
    closed = []
    monkeypatch.setattr(script, "is_locked", lambda el: False)
    monkeypatch.setattr(script, "glitch_open", lambda page: True)
    monkeypatch.setattr(script, "close_glitch", lambda page: closed.append(1) or True)
    monkeypatch.setattr(script, "pause", lambda *a: None)
    monkeypatch.setattr(script, "say", lambda *a: None)

    class El:
        def click(self, **k):
            raise RuntimeError("element intercepts pointer events")
    # окно закрыли и попробовали ещё раз — снова окно: так и говорим
    assert script.choose(None, El(), lambda t: True, "день") == script.GLITCH_TEXT and len(closed) >= 2


def test_choose_tries_again_when_pick_did_not_take(monkeypatch):
    """Пункт нажали, а VK не выбрал — ещё одна попытка, и со второй выбралось."""
    monkeypatch.setattr(script, "pause", lambda *a: None)
    monkeypatch.setattr(script, "say", lambda *a: None)
    monkeypatch.setattr(script, "value_of", lambda el: el.value)
    monkeypatch.setattr(script, "glitch_open", lambda page: False)
    c = _Combo("Женский", takes=False)
    page = _ComboPage(c, ["Женский", "Мужской"])
    calls = []
    real = script._choose_once

    def once(p, el, ok, what=""):
        calls.append(1)
        if len(calls) == 2:
            el.takes = True
        return real(p, el, ok, what)
    monkeypatch.setattr(script, "_choose_once", once)
    assert script.choose(page, c, lambda t: script.norm(t) == "мужской", "Пол") == ""
    assert c.value == "Мужской" and len(calls) == 2


def test_personal_glitch_while_choosing_reloads_and_retries(monkeypatch):
    form = {"first": _El("Илья"), "last": _El("Васильев"), "sex": _El("Женский"),
            "date": [], "save": _El("")}
    saved = _personal(monkeypatch, form)
    monkeypatch.setattr(script, "close_glitch", lambda page: True)
    answers = [script.GLITCH_TEXT, ""]

    def choose(page, el, ok, what=""):
        a = answers.pop(0)
        if not a:
            el.value = "Мужской"
        return a
    monkeypatch.setattr(script, "choose", choose)
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    script._personal_once(None, {"steps": ["sex"], "sex": "m"}, res)
    assert saved == [1] and not answers                # после сбоя — заново и сохранили


def test_personal_check_waits_for_form_to_fill(monkeypatch):
    """После перезагрузки VK показывает старое, а через секунду — сохранённое."""
    form = {"first": _El("Илья"), "last": _El("Васильев"), "sex": _El("Женский"),
            "date": [], "save": _El("")}
    _personal(monkeypatch, form)
    monkeypatch.setattr(script, "choose", lambda page, el, ok, what="": setattr(el, "value", "Мужской") or "")
    monkeypatch.setattr(script, "open_personal", lambda *a: setattr(form["sex"], "value", "Женский"))
    monkeypatch.setattr(script, "pause", lambda *a: setattr(form["sex"], "value", "Мужской"))
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    script.edit_personal(None, {"steps": ["sex"], "sex": "m"}, res)
    assert res["done"] == ["sex"] and not res["failed"]


def test_fio_latin_lookalikes_become_russian():
    first, last = vk_edit.parse_fio("Илья Aлексеевич")          # латинская «A»
    assert last == "Алексеевич" and not re.search(r"[A-Za-z]", first + last)
    assert vk_edit.parse_fio("Ivan Petrov") == ("Ivan", "Petrov")
    with pytest.raises(ValueError):
        vk_edit.parse_fio("Илья Smith")                           # не двойники — не угадываем
    assert script.one_alphabet("Aлексеевич") == "Алексеевич" and script.one_alphabet("Ivan") == "Ivan"


def test_personal_form_error_from_vk_blocks_blind_save(monkeypatch):
    monkeypatch.setattr(script, "SAVE_PARTS", (("name", "sex", "bday"),))  # логика одного приёма
    form = {"first": _El("Пётр"), "last": _El("Васильев"), "sex": _El("Женский"),
            "date": [], "save": _El("")}
    saved = _personal(monkeypatch, form)
    monkeypatch.setattr(script, "body_lines", lambda page: {"Мои данные"})
    stored = {"sex": "Женский"}
    monkeypatch.setattr(script, "open_personal", lambda *a: (setattr(form["first"], "value", "Пётр"),
                                                             setattr(form["sex"], "value", stored["sex"])))
    monkeypatch.setattr(script, "press_save", lambda page, el, **k: saved.append(1) or
                        stored.update(sex=form["sex"].value) or "ok")
    monkeypatch.setattr(script, "choose", lambda page, el, ok, what="": setattr(el, "value", "Мужской") or "")
    errs = [("name", "Имя и фамилия должны быть на одном языке")]
    monkeypatch.setattr(script, "form_errors", lambda page, before: errs.pop(0) if errs else ("", ""))
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    script._personal_once(None, {"steps": ["name", "sex"], "first": "Илья", "last": "Васильев",
                                 "sex": "m"}, res)
    # имя — со словами VK, пол сохранили заново без имени
    assert "на одном языке" in res["failed"]["name"] and saved == [1]
    assert "sex" not in res["failed"]


def test_log_save_hides_tokens(monkeypatch):
    said = []
    monkeypatch.setattr(script, "say", lambda *a: said.append(" ".join(map(str, a))))

    class Resp:
        status = 200

        def text(self):
            return '{"error":{"error_code":100,"error_msg":"bad"},"access_token":"vk1.a.SECRETVALUE"}'

    class Req:
        method, url = "POST", "https://api.vk.ru/method/account.saveProfileInfo?access_token=vk1.a.URLSECRET"
        post_data = "sex=2&bdate=4.2.2002&access_token=vk1.a.BODYSECRET&device_id=abcdef"

        def response(self):
            return Resp()
    script.log_save([Req()])
    text = "\n".join(said)
    assert "SECRET" not in text and "sex=2" in text and "error_code" in text
    said.clear()
    script.log_save([])
    assert "не ушёл" in said[0]



def test_lang_code_stale_but_page_russian(monkeypatch):
    """Код языка старый, а страница уже на русском — не переключаем и не бросаем правку."""
    page = _LangPage(3)
    page.ui = True
    _lang(monkeypatch, page)
    res = {}
    script.ensure_russian(page, {"name": "A"}, res)
    assert not page.clicks and "lang" not in res
    page = _LangPage(3, after=3)            # после выбора код тот же, а лента уже русская
    _lang(monkeypatch, page)
    orig = page.locator

    def locator(sel):
        loc = orig(sel)
        if sel == "[data-vke-ru]":
            def click(timeout=0):
                page.clicks.append(sel)
                page.ui = True
            loc.first.click = click
        return loc
    page.locator = locator
    res = {}
    script.ensure_russian(page, {"name": "A"}, res)
    assert page.clicks.count("[data-vke-ru]") == 1 and res["lang"] == 3
    assert page.urls.count(script.vk_login.VK_FEED_URL) == 1


def test_choose_waits_for_list_to_draw(monkeypatch):
    """Список дня рисуется не сразу — ждём пункты, а не говорим «нет значения»."""
    monkeypatch.setattr(script, "pause", lambda *a: None)
    monkeypatch.setattr(script, "value_of", lambda el: el.value)
    c = _Combo("1")
    page = _ComboPage(c, ["25", "26"])
    real, calls = script.list_options, []

    def late(p, el):
        calls.append(1)
        return [] if len(calls) < 4 else real(p, el)
    monkeypatch.setattr(script, "list_options", late)
    assert script.choose(page, c, lambda t: t == "26", "день") == ""
    assert c.value == "26" and len(calls) == 4


def test_personal_no_partial_save_when_pick_failed(monkeypatch):
    """Список есть, а выбор не прошёл — имя одно не сохраняем: VK считает смены данных."""
    monkeypatch.setattr(script, "SAVE_PARTS", (("name", "sex", "bday"),))  # логика одного приёма
    form = {"first": _El("Пётр"), "last": _El("Петров"), "sex": _El("Женский"),
            "date": [], "save": _El("")}
    saved = _personal(monkeypatch, form)
    monkeypatch.setattr(script, "choose", lambda *a, **k: "VK не принял выбор в списке «Пол»")
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    script._personal_once(None, {"steps": ["name", "sex"], "first": "Илья", "last": "Васильев",
                                 "sex": "m"}, res)
    assert saved == [] and not res["done"]
    assert res["failed"]["sex"] == "VK не принял выбор в списке «Пол»"
    assert res["failed"]["name"].startswith("не сохраняли")


def test_private_confirms_close_anyway_window(monkeypatch):
    """VK переспрашивает окном «Закрытие профиля» — жмём «Всё равно закрыть профиль»."""
    _priv(monkeypatch)
    monkeypatch.setattr(script, "say", lambda *a: None)
    page = _PrivPage(takes=False)
    shown = []

    class Btn:
        def is_visible(self):
            return True

        def click(self, timeout=0):
            page.clicks.append("anyway")
            page.value = "закрытый"

    def get_by_role(role, name=None):
        class L:
            def count(self):
                return 0

            def all(self):
                shown.append(1)
                ok = role == "button" and name is script.PRIV_ANYWAY and len(shown) >= 2
                return [Btn()] if ok else []
        return L()
    page.get_by_role = get_by_role
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    script.edit_private(page, {"steps": ["private"]}, res)
    assert page.clicks == ["[data-vke-priv]", "[data-vke-privopt]", "anyway"]
    assert res["done"] == ["private"] and not res["failed"]
    assert script.PRIV_ANYWAY.match("Всё равно закрыть профиль")
    assert script.PRIV_OK.match("Все равно закрыть профиль") and not script.PRIV_OK.match("Отмена")


def test_press_save_waits_for_button_to_light_up(monkeypatch):
    """«Сохранить» бледная (выключена классом) — ждём, пока станет яркой, потом жмём."""
    monkeypatch.setattr(script, "pause", lambda *a: None)
    monkeypatch.setattr(script, "say", lambda *a: None)
    state = {"checks": 0}

    class Pale:
        def is_enabled(self, timeout=0):
            return True

        def evaluate(self, js, timeout=0):
            state["checks"] += 1
            return state["checks"] < 5            # 4 раза бледная, потом яркая
    assert script.enabled(Pale()) is False
    state["checks"] = 0
    seen = []
    monkeypatch.setattr(script, "enabled", lambda b: seen.append(1) or len(seen) >= 5)
    page = _SavePage()
    btn = _Btn(page)
    script.press_save(page, btn)
    assert page.clicked and len(seen) >= 5
    seen.clear()
    monkeypatch.setattr(script, "enabled", lambda b: False)
    assert script.press_save(_SavePage(), _Btn(_SavePage())) == "error:" + script.SAVE_OFF


def test_log_checks_writes_only_vk_refusals(monkeypatch):
    said = []
    monkeypatch.setattr(script, "say", lambda *a: said.append(" ".join(map(str, a))))

    class Req:
        post_data = "first_name=x&birthday=1.4.1999&access_token=vk1.a.SECRETX"

    class R:
        request, status = Req(), 200

        def __init__(self, text):
            self.t = text

        def text(self):
            return self.t
    script.log_checks([R('{"response":{"success":true}}'),
                       R('{"error":{"error_code":15,"error_msg":"Access denied"}}')])
    text = "\n".join(said)
    assert "error_code" in text and "SECRET" not in text and text.count("проверка полей VK") == 1
    said.clear()
    script.log_checks([R('{"response":{"success": true}}')])
    assert said == ["проверка полей VK: 1 раз, всё «success»"]


def test_personal_does_not_save_half_filled_form(monkeypatch):
    """Выбор «прошёл», а на форме не то — «Сохранить» не жмём, пишем, что на форме."""
    form = {"first": _El("Илья"), "last": _El("Васильев"), "sex": _El("Женский"),
            "date": [], "save": _El("")}
    saved = _personal(monkeypatch, form)
    said = []
    monkeypatch.setattr(script, "say", lambda *a: said.append(" ".join(map(str, a))))
    monkeypatch.setattr(script, "choose", lambda *a, **k: "")      # «выбрал», а не поменялось
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    script._personal_once(None, {"steps": ["sex"], "sex": "m"}, res)
    assert saved == [] and res["failed"]["sex"].startswith(script.NOT_SET)
    assert any("sex = «Женский»" in s for s in said)


def test_personal_saved_in_two_parts(monkeypatch):
    """Имя и пол — одним сохранением, дата — вторым."""
    parts = []
    monkeypatch.setattr(script, "_personal_part",
                        lambda page, task, res, steps, form=None: parts.append(list(steps)))
    script._personal_once(None, {"steps": ["bday", "sex", "name", "city"]}, {})
    assert parts == [["name", "sex"], ["bday"]]
    parts.clear()
    script._personal_once(None, {"steps": ["bday"]}, {})
    assert parts == [["bday"]]


def test_lang_russian_already_ticked_goes_through_english(monkeypatch):
    """В окне VK уже отмечен «Русский», а страница английская: English и снова «Русский»."""
    page = _LangPage(3)
    _lang(monkeypatch, page)
    monkeypatch.setattr(script, "say", lambda *a: None)
    answers = ["selected", "selected", True, True, True]

    def evaluate(js, arg=None):
        if "vke-ui-ru" in js:
            return False
        if "window.vk.lang" in js:
            return page.lang
        if "data-vke-lang" in js:
            return ""
        if "data-vke-ru" in js:
            return answers.pop(0) if answers else True
        raise AssertionError(js)
    page.evaluate = evaluate
    page.after = 0
    res = {}
    script.ensure_russian(page, {"name": "A"}, res)
    assert "[data-vke-en]" in page.clicks and page.clicks[-1] == "[data-vke-ru]"
    assert page.clicks.index("[data-vke-en]") < page.clicks.index("[data-vke-ru]")
    assert page.lang == 0 and res["lang"] == 3


def test_personal_leaves_last_field_before_save(monkeypatch):
    """Перед «Сохранить» фокус уходит из поля: пока он в списке, кнопка бывает бледной."""
    form = {"first": _El("Илья"), "last": _El("Васильев"), "sex": _El("Женский"),
            "date": [], "save": _El("")}
    order = []
    _personal(monkeypatch, form)
    monkeypatch.setattr(script, "SAVE_PARTS", (("name", "sex", "bday"),))
    monkeypatch.setattr(script, "choose", lambda page, el, ok, what="": setattr(el, "value", "Мужской") or "")
    monkeypatch.setattr(script, "leave_field", lambda page: order.append("leave"))
    monkeypatch.setattr(script, "press_save", lambda page, el, **k: order.append("save") or "ok")
    script._personal_once(None, {"steps": ["sex"], "sex": "m"}, {"done": [], "pending": [],
                                                                  "failed": {}, "same": []})
    assert order[:2] == ["leave", "save"]


def test_personal_glitch_with_vk_error_retypes_name(monkeypatch):
    """VK ответил на сохранение ошибкой — имя он не принял: после перезагрузки набираем снова."""
    monkeypatch.setattr(script, "SAME_PAGE_RESAVES", 0)  # здесь — повтор с перезагрузкой
    monkeypatch.setattr(script, "SAVE_PARTS", (("name", "sex"),))
    form = {"first": _El("Sharmin"), "last": _El("Islam"), "sex": _El("Женский"),
            "date": [], "save": _El("")}
    _personal(monkeypatch, form)
    stored = {"first": "Sharmin", "last": "Islam", "sex": "Женский"}

    def reopen(*a):
        form["first"].value, form["last"].value = stored["first"], stored["last"]
        form["sex"].value = stored["sex"]
    answers = ["error:" + script.GLITCH_TEXT, "saved"]
    typed = []

    def save(page, el, **k):
        a = answers.pop(0)
        if a == "saved":
            stored.update(first=form["first"].value, last=form["last"].value, sex=form["sex"].value)
            script.LAST_SAVE["text"] = '{"response":{"success":true}}'
        else:
            script.LAST_SAVE["text"] = '{"error":{"error_code":10,"error_msg":"Something went wrong"}}'
        return a
    monkeypatch.setattr(script, "open_personal", reopen)
    monkeypatch.setattr(script, "press_save", save)
    monkeypatch.setattr(script, "type_into", lambda page, el, text: typed.append(text) or setattr(el, "value", text))
    monkeypatch.setattr(script, "choose", lambda page, el, ok, what="": setattr(el, "value", "Мужской") or "")
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    script._personal_once(None, {"steps": ["name", "sex"], "first": "Илья", "last": "Васильев",
                                 "sex": "m"}, res)
    assert typed == ["Илья", "Васильев", "Илья", "Васильев"]      # после ошибки VK — снова
    assert sorted(res["done"]) == ["name", "sex"] and not res["failed"]
    script.LAST_SAVE["text"] = None


def test_accept_cookies_clicks_only_found_banner(monkeypatch):
    monkeypatch.setattr(script, "pause", lambda *a: None)
    monkeypatch.setattr(script, "say", lambda *a: None)
    clicks = []

    class P:
        def __init__(self, found):
            self.found = found

        def evaluate(self, js):
            assert js is script.FIND_COOKIE_OK
            return self.found

        def locator(self, sel):
            class L:
                first = None

                def click(self, timeout=0):
                    clicks.append(sel)
            L.first = L()
            return L()
    script.accept_cookies(P(False))
    assert clicks == []
    script.accept_cookies(P(True))
    assert clicks == ["[data-vke-cookie]"]


def test_personal_glitch_resaves_on_same_page(monkeypatch):
    """«Что-то пошло не так» — закрыли окно, пауза, «Сохранить» ещё раз без перезагрузки."""
    monkeypatch.setattr(script, "SAVE_PARTS", (("name", "sex", "bday"),))
    form = {"first": _El("Илья"), "last": _El("Васильев"), "sex": _El("Женский"),
            "date": [], "save": _El("")}
    _personal(monkeypatch, form)
    stored = {"sex": "Женский"}
    loads = []
    monkeypatch.setattr(script, "open_personal", lambda *a: loads.append(1) or
                        setattr(form["sex"], "value", stored["sex"]))
    answers = ["error:" + script.GLITCH_TEXT, "saved"]

    def save(page, el, **k):
        a = answers.pop(0)
        if a == "saved":
            stored["sex"] = form["sex"].value
        return a
    monkeypatch.setattr(script, "press_save", save)
    monkeypatch.setattr(script, "choose", lambda page, el, ok, what="": setattr(el, "value", "Мужской") or "")
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    script._personal_once(None, {"steps": ["sex"], "sex": "m"}, res)
    assert not answers and res["done"] == ["sex"] and not res["failed"]
    assert len(loads) == 2              # форма и перепроверка — без лишней перезагрузки


def test_close_promo_window(monkeypatch):
    """«Красивый адрес для вашей страницы» — закрываем крестиком, а нет крестика — Escape."""
    monkeypatch.setattr(script, "pause", lambda *a: None)
    monkeypatch.setattr(script, "say", lambda *a: None)

    class P:
        def __init__(self, title, has_x):
            self.title, self.has_x, self.clicks, self.keys = title, has_x, [], []
            self.keyboard = self

        def press(self, k):
            self.keys.append(k)

        def evaluate(self, js, arg=None):
            assert js is script.FIND_PROMO and arg == list(script.PROMO_TITLES)
            return self.title

        def locator(self, sel):
            page = self

            class L:
                first = None

                def count(self):
                    return int(page.has_x)

                def click(self, timeout=0):
                    page.clicks.append(sel)
            L.first = L()
            return L()
    p = P("", True)
    script.close_promo(p)
    assert not p.clicks and not p.keys
    p = P("Красивый адрес для вашей страницы", True)
    script.close_promo(p)
    assert p.clicks == ["[data-vke-promo-x]"] and not p.keys
    p = P("Красивый адрес для вашей страницы", False)
    script.close_promo(p)
    assert p.keys == ["Escape"] and not p.clicks


def test_personal_name_typed_after_lists(monkeypatch):
    """Сначала пол и дата, имя — последним (с новым именем VK ругался на старый пол)."""
    monkeypatch.setattr(script, "SAVE_PARTS", (("name", "sex", "bday"),))
    form = {"first": _El("Rachel"), "last": _El("Cook"), "sex": _El("Женский"),
            "date": [], "save": _El("")}
    _personal(monkeypatch, form)
    order = []
    monkeypatch.setattr(script, "type_into", lambda page, el, text: order.append("type") or setattr(el, "value", text))
    monkeypatch.setattr(script, "choose", lambda page, el, ok, what="": order.append("pick") or
                        setattr(el, "value", "Мужской") or "")
    script._personal_once(None, {"steps": ["name", "sex"], "first": "Илья", "last": "Борисович",
                                 "sex": "m"}, {"done": [], "pending": [], "failed": {}, "same": []})
    assert order[:3] == ["pick", "type", "type"]


def test_lang_row_waits_for_settings_to_render(monkeypatch):
    """Строка «Язык» появляется не сразу — ждём, а не бросаем правку."""
    monkeypatch.setattr(script, "pause", lambda *a: None)
    monkeypatch.setattr(script, "say", lambda *a: None)
    gone = []
    monkeypatch.setattr(script, "goto", lambda page, url: gone.append(url))
    answers = ["нет строки «Язык»"] * 5 + [""]

    class P:
        def evaluate(self, js, *a):
            return answers.pop(0)
    assert script.find_lang_btn(P()) == "" and not gone
    # не появилась вовсе — перезагрузили настройки и сказали почему
    answers[:] = ["нет строки «Язык»"] * 24

    class Q:
        def evaluate(self, js, *a):
            return answers.pop(0)
    assert script.find_lang_btn(Q()) == "нет строки «Язык»" and gone == [script.SETTINGS_URL]


def test_saved_toast_is_recognised_and_logged(monkeypatch):
    """«Изменения сохранены» слева внизу — подтверждение VK: и ответ, и строка в журнале."""
    said = []
    page = _SavePage(after="изменения сохранены")
    _save(monkeypatch, page)
    monkeypatch.setattr(script, "limit_ask", lambda p: None)
    monkeypatch.setattr(script, "log_save", lambda sent: None)
    monkeypatch.setattr(script, "say", lambda *a: said.append(" ".join(map(str, a))))
    assert script.press_save(page, _Btn(page), grey_ok=True) == "saved"
    assert any("подтвердил сохранение" in s for s in said)


def _check(sent, answer):
    from types import SimpleNamespace as NS
    from urllib.parse import urlencode
    return NS(status=200, request=NS(post_data=urlencode(dict(sent, vkui=1))), text=lambda: json.dumps(answer))


_LANG7 = {"response": {"success": False, "field_errors": [{"field": "first_name", "code": 7}]}}
_CRASH10 = {"error": {"error_code": 10}}
_GOOD = {"response": {"success": True}}
_BOTH = {"first_name": "Сергей", "last_name": "Валентинович"}


def test_name_verdict_reads_the_check_of_both_fields(monkeypatch):
    task = {"first": "Сергей", "last": "Валентинович"}
    half = _check({"first_name": "Сергей"}, _LANG7)
    both = {"first", "last"}
    for checks, want in (([half], ""), ([half, _check(_BOTH, _CRASH10)], "crash"),
                         ([half, _check(_BOTH, _GOOD)], "ok"), ([half, _check(_BOTH, _LANG7)], "bad"),
                         ([_check(_BOTH, _GOOD), half], "ok")):       # запоздалый ответ на половину
        monkeypatch.setattr(script, "CHECKS", checks)
        assert script.name_verdict(task, both) == want
    # фамилия уже была та же — VK присылают только имя
    monkeypatch.setattr(script, "CHECKS", [_check({"first_name": "Сергей"}, _GOOD)])
    assert script.name_verdict(task, {"first"}) == "ok"


def _stale_name(monkeypatch, answers):
    """Форма, где под именем висит «на одном языке», а VK отвечает на оба поля answers."""
    form = {"first": _El("Ivan"), "last": _El("Petrov"), "sex": _El("Женский"), "date": [],
            "save": _El("")}
    saved, opened = [], []
    stored = {"first": "Ivan", "last": "Petrov", "sex": "Женский"}
    _personal(monkeypatch, form)

    def reopen(*a):
        opened.append(1)
        script.CHECKS[:] = [_check({"first_name": "Сергей"}, _LANG7)]
        if answers:
            script.CHECKS.append(_check(_BOTH, answers.pop(0)))
        for k, v in stored.items():
            form[k].value = v

    def save(page, el, **k):
        saved.append(1)
        stored.update({k: form[k].value for k in stored})
        return "ok"
    monkeypatch.setattr(script, "open_personal", reopen)
    monkeypatch.setattr(script, "press_save", save)
    monkeypatch.setattr(script, "body_lines", lambda page: set())
    monkeypatch.setattr(script, "choose", lambda page, el, ok, what="": setattr(el, "value", "Мужской") or "")
    monkeypatch.setattr(script, "form_errors", lambda page, before:
                        ("name", "Все поля должны быть заполнены на одном языке")
                        if form["first"].value == "Сергей" else ("", ""))
    res = {"done": [], "pending": [], "failed": {}, "same": []}
    script.edit_personal(None, {"steps": ["name", "sex"], "first": "Сергей",
                                "last": "Валентинович", "sex": "m"}, res)
    return res, saved, opened


def test_stale_language_label_does_not_stop_an_accepted_name(monkeypatch):
    res, saved, _ = _stale_name(monkeypatch, [_GOOD])
    assert not res["failed"] and sorted(res["done"]) == ["name", "sex"] and saved == [1]


def test_name_check_crash_is_retried(monkeypatch):
    res, saved, _ = _stale_name(monkeypatch, [_CRASH10, _GOOD])
    assert not res["failed"] and saved == [1]


def test_name_check_crash_every_time_keeps_the_sex(monkeypatch):
    res, saved, opened = _stale_name(monkeypatch, [_CRASH10] * 9)
    assert res["failed"] == {"name": script.NAME_CRASH} and res["done"] == ["sex"]
    assert saved == [1] and len(opened) < 8


def test_choose_reopens_a_list_that_did_not_open(monkeypatch):
    monkeypatch.setattr(script, "pause", lambda *a: None)
    monkeypatch.setattr(script, "glitch_open", lambda page: False)
    c = _Combo("7")
    assert script.choose(_ComboPage(c, []), c, lambda t: t == "20", "день") == "список «день» не открылся"
    tries = iter(["список «день» не открылся", ""])
    monkeypatch.setattr(script, "_choose_once", lambda *a: next(tries))
    assert script.choose(None, c, lambda t: t == "20", "день") == ""


# --- медленный VK и лишние отправки (проверка на стенде, 2026-12) ---------------------

def _res():
    return {"done": [], "pending": [], "failed": {}, "same": []}


def test_name_is_not_saved_alone_when_sex_was_not_picked(monkeypatch):
    form = {"first": _El("Анна"), "last": _El("Петрова"), "sex": _El("Женский"),
            "date": [], "save": _El("")}
    saved = _personal(monkeypatch, form)
    stored = {"first": "Анна", "last": "Петрова", "sex": "Женский"}
    monkeypatch.setattr(script, "open_personal",
                        lambda *a: [setattr(form[k], "value", v) for k, v in stored.items()])
    monkeypatch.setattr(script, "press_save", lambda page, el, **k: saved.append(form["sex"].value)
                        or stored.update({k: form[k].value for k in stored}) or "saved")
    left = [2]                                  # столько раз список пола не слушается

    def choose(page, el, ok, what=""):
        if left[0] > 0:
            left[0] -= 1
            return "VK не принял выбор в списке «Пол»"
        el.value = "Мужской"
        return ""
    monkeypatch.setattr(script, "choose", choose)
    task = {"steps": ["name", "sex"], "first": "Иван", "last": "Петров", "sex": "m"}
    left[0] = 1
    res = _res()
    script.edit_personal(None, dict(task), res)
    assert saved == ["Мужской"] and sorted(res["done"]) == ["name", "sex"]    # одно сохранение, целиком
    # пол так и не выбрался — имя отдельно не шлём
    saved.clear()
    stored.update(first="Анна", last="Петрова", sex="Женский")
    left[0] = 99
    res = _res()
    script.edit_personal(None, dict(task), res)
    assert saved == [] and set(res["failed"]) == {"name", "sex"}


def test_vk_always_glitching_is_not_flooded(monkeypatch):
    monkeypatch.setattr(script, "glitch_open", lambda page: False)
    form = {"first": _El("А"), "last": _El("Б"), "sex": _El("Женский"), "date": [], "save": _El("")}
    _personal(monkeypatch, form)
    monkeypatch.setattr(script, "open_personal", lambda *a: setattr(form["sex"], "value", "Женский"))
    sent = []
    monkeypatch.setattr(script, "press_save",
                        lambda page, el, **k: sent.append(1) or "error:" + script.GLITCH_TEXT)
    monkeypatch.setattr(script, "choose",
                        lambda page, el, ok, what="": setattr(el, "value", "Мужской") or "")
    res = _res()
    script.edit_personal(None, {"steps": ["sex"], "sex": "m"}, res)
    assert len(sent) == 4 and script.GLITCH_TEXT in res["failed"]["sex"]


def test_run_keeps_skip_reason_when_profile_left_open(monkeypatch):
    _open(monkeypatch, close_fails=True)

    def out(*a):
        raise script.Skip("разлогинен — сначала обычный вход")
    monkeypatch.setattr(script, "preflight", out)
    res = script.run({"name": "A", "vk_id": "42", "steps": ["city"], "city": "X"})
    assert res["status"] == "skipped"
    assert "разлогинен" in res["message"] and "не закрылся" in res["message"]


def test_privacy_row_may_come_late(monkeypatch):
    _priv(monkeypatch)
    page, n = _PrivPage(value="закрытый"), []
    real = page.evaluate

    def late(js):
        n.append(1)
        if len(n) == 2:
            raise RuntimeError("Execution context was destroyed")
        return real(js) if len(n) > 15 else {"why": "нет строки «Закрытый профиль»"}
    page.evaluate = late
    res = _res()
    script.edit_private(page, {"steps": ["private"]}, res)
    assert res["same"] == ["private"]


def test_photo_key_ignores_server_and_params():
    a = "https://sun9-1.userapi.com/s/v1/ig2/abc.jpg?quality=95&u=1"
    assert script.photo_key(a) == script.photo_key("https://sun6-22.userapi.com/s/v1/ig2/abc.jpg?u=9")
    assert script.photo_key(a) != script.photo_key("https://sun9-1.userapi.com/s/v1/ig2/new.jpg?quality=95&u=1")
    assert script.photo_key("") == ""


class _CityPage:
    def __init__(self, late=0):
        self.late, self.asked, self.clicked, self.keyboard = late, 0, [], self

    def press(self, k):
        pass

    def locator(self, sel):
        return _El("Город")

    def get_by_role(self, role):
        self.asked += 1
        page = self

        class Opts:
            def all(self):
                return [] if page.asked <= page.late else [_Opt()]

        class _Opt:
            def click(self, timeout=0):
                page.clicked.append(1)
        return Opts()


def _city(monkeypatch, now, outcome="saved"):
    for f in ("goto", "pause", "diag", "type_into"):
        monkeypatch.setattr(script, f, lambda *a: None)
    monkeypatch.setattr(script, "appear", lambda *a: True)
    monkeypatch.setattr(script, "option_matches", lambda o, want, region: True)
    monkeypatch.setattr(script, "city_now", lambda box: now.pop(0) if len(now) > 1 else now[0])
    monkeypatch.setattr(script, "press_save", lambda *a, **k: outcome)
    monkeypatch.setattr(_El, "get_by_role", lambda self, role: self, raising=False)


def test_city_waits_for_hints_and_for_its_value(monkeypatch):
    _city(monkeypatch, ["москва", "киров"])
    page, res = _CityPage(late=5), _res()
    script.edit_city(page, {"steps": ["city"], "city": "Киров"}, res)
    assert page.clicked == [1] and res["done"] == ["city"] and not res["same"]
    # значение пришло не сразу, город уже тот — не трогаем
    _city(monkeypatch, ["", "", "киров"])
    page, res = _CityPage(), _res()
    script.edit_city(page, {"steps": ["city"], "city": "Киров"}, res)
    assert page.clicked == [] and res["same"] == ["city"]


def test_city_with_region_already_set(monkeypatch):
    off = "error:" + script.SAVE_OFF
    _city(monkeypatch, ["киров"], off)
    res = _res()
    script.edit_city(_CityPage(), {"steps": ["city"], "city": "Киров, Кировская область"}, res)
    assert res["same"] == ["city"] and not res["failed"]
    _city(monkeypatch, ["москва"], off)              # город был другой — это настоящая ошибка
    res = _res()
    script.edit_city(_CityPage(), {"steps": ["city"], "city": "Киров, Кировская область"}, res)
    assert res["failed"]["city"] == script.SAVE_OFF


def test_old_marks_only_on_fields_we_do_not_edit():
    got = []

    class P:
        def evaluate(self, js, own):
            got.append(own)
    script.mark_old_bad(P(), ["name", "sex"])
    script.mark_old_bad(P(), ["bday"])
    assert got == [["введите имя", "введите фамилию", "пол"], [""]]


# --- сбои 22.12.2026: день 30, меню аватарки, пустая форма, город, язык -----------

@pytest.mark.parametrize("bday,order", [("30.10.1993", ["месяц", "год", "день"]),
                                        ("28.10.1993", ["день", "месяц", "год"])])
def test_bday_end_of_month_picks_month_first(monkeypatch, bday, order):
    """Чисел 29–31 нет в списке, пока в анкете короткий месяц: сначала месяц и год."""
    form = {"first": _El("А"), "last": _El("Б"), "sex": _El("Мужской"), "save": _El(""),
            "date": [_El("3"), _El("Фев"), _El("1990")]}
    _personal(monkeypatch, form)
    picked = []
    monkeypatch.setattr(script, "choose", lambda page, el, ok, what="": picked.append(what) or "")
    monkeypatch.setattr(script, "leave_field", lambda p: None)
    monkeypatch.setattr(script, "settle", lambda p: None)
    monkeypatch.setattr(script, "form_errors", lambda *a: ("", ""))
    monkeypatch.setattr(script, "body_lines", lambda p: None)
    monkeypatch.setattr(script, "mark_old_bad", lambda *a: None)
    script._personal_try(None, {"steps": ["bday"], "bday": bday}, _res(), ["bday"], 0)
    assert picked == order


def test_personal_form_reloads_once(monkeypatch):
    opened, forms = [], [None, {"last": 1}, None, None]
    monkeypatch.setattr(script, "open_personal", lambda p: opened.append(1))
    monkeypatch.setattr(script, "personal_fields", lambda p: forms.pop(0))
    monkeypatch.setattr(script, "say", lambda *a: None)
    assert script.personal_form(None) == {"last": 1} and len(opened) == 2
    assert script.personal_form(None) is None and len(opened) == 4      # и не бесконечно


def test_city_not_saved_is_tried_once_more(monkeypatch):
    monkeypatch.setattr(script, "say", lambda *a: None)
    # был другой → после сохранения прежний → второй заход: прежний → сохранился
    _city(monkeypatch, ["москва"] * 22 + ["киров"])
    page, res = _CityPage(), _res()
    script.edit_city(page, {"steps": ["city"], "city": "Киров"}, res)
    assert res["done"] == ["city"] and not res["failed"] and page.clicked == [1, 1]
    # не сохраняется вовсе — два захода и причина
    _city(monkeypatch, ["москва"])
    page, res = _CityPage(), _res()
    script.edit_city(page, {"steps": ["city"], "city": "Киров"}, res)
    assert res["failed"]["city"] == "VK не сохранил город" and page.clicked == [1, 1]
    # сохранился с опозданием: на втором заходе уже стоит — это наша правка, не «уже было»
    _city(monkeypatch, ["москва"] * 21 + ["киров"])
    page, res = _CityPage(), _res()
    script.edit_city(page, {"steps": ["city"], "city": "Киров"}, res)
    assert res["done"] == ["city"] and not res["same"] and page.clicked == [1]


class _AvaPage:
    """Страница с аватаркой: на каком нажатии появится меню и что в нём нового."""
    def __init__(self, opens_at=1, other="", chooser=None):
        self.opens_at, self.other, self.chooser = opens_at, other, chooser
        self.clicks, self.enters, self.keyboard = 0, 0, self

    def press(self, k):
        pass

    def evaluate(self, js, arg=None):
        return [] if arg is None or self.clicks < self.opens_at else ["Новая история", self.other]

    def locator(self, sel):
        page = self

        class L:
            def count(self):
                return int(bool(page.other) and page.clicks >= page.opens_at)

            def click(self, timeout=0):
                page.clicks += 1
                if page.chooser is not None:
                    page.chooser.append("файл")

            def press(self, key, timeout=0):
                page.enters += 1

            def inner_text(self, timeout=0):
                return page.other
        L.first = property(lambda self: self)
        return L()


def test_photo_menu_waits_clicks_again_and_reloads(monkeypatch):
    gone = []
    monkeypatch.setattr(script, "pause", lambda *a: None)
    monkeypatch.setattr(script, "say", lambda *a: None)
    monkeypatch.setattr(script, "appear", lambda *a: True)
    monkeypatch.setattr(script, "goto", lambda p, url: gone.append(url))
    monkeypatch.setattr(script, "photo_menu_item",
                        lambda p: "пункт" if not p.other and p.clicks >= p.opens_at else None)
    page = _AvaPage(opens_at=2)
    assert script.open_photo_menu(page, "7", []) == ("пункт", "") and page.clicks == 2 and not gone
    page = _AvaPage(opens_at=9)                      # глухо: третий раз — на свежей странице
    assert script.open_photo_menu(page, "7", []) == (None, "меню аватарки не открылось")
    assert page.clicks == 3 and page.enters == 1 and len(gone) == 1
    item, why = script.open_photo_menu(_AvaPage(other="Загрузить фото"), "7", [])
    assert item is not None and not why              # страница без фото: пункт назван иначе
    got = []                                         # меню нет вовсе — сразу выбор файла
    assert script.open_photo_menu(_AvaPage(opens_at=9, chooser=got), "7", got) == (None, "")


def test_photo_item_words():
    rx = re.compile(script.PHOTO_ITEM_ELSE, re.I)
    for t in ("Загрузить фото", "Добавить фотографию", "Загрузить новую фотографию",
              "Обновить фото профиля", "Изменить аватарку"):
        assert rx.match(t), t
    for t in ("Удалить фото", "Открыть фото", "Новая история", "Добавить эффекты", "Загрузить видео"):
        assert not rx.match(t), t


def test_lang_menu_is_awaited_and_more_languages_opened(monkeypatch):
    """Код языка старый, русское меню рисуется позже — ждём его, а не лезем в настройки."""
    page = _LangPage(3)
    _lang(monkeypatch, page)
    answers = ["empty", "empty", True]
    orig = page.evaluate
    page.evaluate = lambda js, arg=None: answers.pop(0) if "vke-ui-ru" in js else orig(js, arg)
    script.ensure_russian(page, {"name": "A"}, {})
    assert not page.urls and not page.clicks and not answers
    # «Русский» спрятан за «All languages»
    page = _LangPage(3, ru=False)
    _lang(monkeypatch, page)
    monkeypatch.setattr(script, "say", lambda *a: None)
    orig2, loc = page.evaluate, page.locator

    def evaluate(js, arg=None):
        return True if "vke-more-langs" in js else [] if "vke-lang-rows" in js else orig2(js, arg)

    def locator(sel):
        if sel == "[data-vke-more]":
            page.ru = True
        return loc(sel)
    page.evaluate, page.locator = evaluate, locator
    script.ensure_russian(page, {"name": "A"}, {})
    assert page.lang == 0 and "[data-vke-more]" in page.clicks


def test_city_saved_but_drawn_late_is_done(monkeypatch):
    """8.2.2: город сохранился, а поле сначала показало прежнее — ждём, а не «не сохранил»."""
    _city(monkeypatch, ["москва", "москва", "", "москва", "киров"])
    page, res = _CityPage(), _res()
    script.edit_city(page, {"steps": ["city"], "city": "Киров"}, res)
    assert res["done"] == ["city"] and page.clicked == [1]
    for t in ("не указан", "выберите город", "не выбрано"):
        assert bool(script.CITY_EMPTY.match(t)) == (t != "не выбрано"), t


def test_lang_account_russian_but_page_follows_cookie(monkeypatch):
    """7.2.2: «Русский» в аккаунте уже есть, а страницу держит старая кука языка."""
    page = _LangPage(3, after=3)
    _lang(monkeypatch, page)
    monkeypatch.setattr(script, "say", lambda *a: None)
    jar = [{"name": "remixlang", "value": "3", "domain": ".vk.ru", "path": "/"},
           {"name": "remixsid", "value": "x", "domain": ".vk.ru", "path": "/"}]

    class Ctx:
        put = []

        def cookies(self):
            return jar

        def add_cookies(self, cs):
            self.put += cs
            page.lang = 0
    page.context = Ctx()
    script.ensure_russian(page, {"name": "A"}, {})
    assert [(c["name"], c["value"]) for c in Ctx.put] == [("remixlang", "0")]     # и только её
    assert page.clicks.count("[data-vke-ru]") == 1


# --- окно «Изменения сохранены»: без лишних перезагрузок (2026-12) ----------------

def _confirmed(monkeypatch, toast):
    def save(page, el, **k):
        script.LAST_SAVE["toast"] = toast
        return "saved"
    monkeypatch.setattr(script, "press_save", save)


@pytest.mark.parametrize("toast,loads", [(True, 2), (False, 4)])
def test_personal_reloads_less_when_vk_confirmed(monkeypatch, toast, loads):
    """Окно было: открыли, сверили имя и пол — и на той же форме дата, после неё без сверки.
    Окна не было — как раньше: свежая форма на каждый приём и сверка после каждого."""
    form = {"first": _El("Анна"), "last": _El("Петрова"), "sex": _El("Женский"),
            "date": [_El("3"), _El("марта"), _El("1990")], "save": _El("")}
    _personal(monkeypatch, form)
    opened, want = [], {"Пол": "Мужской", "день": "20", "месяц": "апреля", "год": "1993"}
    monkeypatch.setattr(script, "open_personal", lambda p: opened.append(1))
    monkeypatch.setattr(script, "choose",
                        lambda page, el, ok, what="": setattr(el, "value", want[what]) or "")
    monkeypatch.setattr(script, "type_into", lambda page, el, text: setattr(el, "value", text))
    _confirmed(monkeypatch, toast)
    res = _res()
    script.edit_personal(None, {"steps": ["name", "sex", "bday"], "first": "Иван",
                                "last": "Петрович", "sex": "m", "bday": "20.04.1993"}, res)
    assert sorted(res["done"]) == ["bday", "name", "sex"] and not res["failed"] and not res["same"]
    assert len(opened) == loads


def test_personal_name_is_checked_even_when_confirmed(monkeypatch):
    """Имя VK может отправить на проверку, показав то же окно, — его сверяем всегда."""
    form = {"first": _El("Анна"), "last": _El("Петрова"), "sex": _El("Женский"),
            "date": [], "save": _El("")}
    _personal(monkeypatch, form)
    monkeypatch.setattr(script, "type_into", lambda page, el, text: setattr(el, "value", text))
    monkeypatch.setattr(script, "open_personal", lambda p: form["first"].__setattr__("value", "Анна"))
    _confirmed(monkeypatch, True)
    res = _res()
    script._personal_once(None, {"steps": ["name"], "first": "Иван", "last": "Петрова"}, res)
    assert res["failed"]["name"] == "VK не сохранил имя" and not res["done"]


def test_confirmed_save_with_vk_error_is_not_trusted(monkeypatch):
    monkeypatch.setitem(script.LAST_SAVE, "toast", True)
    monkeypatch.setitem(script.LAST_SAVE, "text", '{"error":{"error_code":10}}')
    assert not script.saved_for_sure("saved")
    script.LAST_SAVE["text"] = None
    assert script.saved_for_sure("saved") and not script.saved_for_sure("unknown")


@pytest.mark.parametrize("toast,loads", [(True, 1), (False, 2)])
def test_city_reloads_only_without_confirmation(monkeypatch, toast, loads):
    _city(monkeypatch, ["москва", "киров"])
    opened = []
    monkeypatch.setattr(script, "goto", lambda *a: opened.append(1))
    _confirmed(monkeypatch, toast)
    res = _res()
    script.edit_city(_CityPage(), {"steps": ["city"], "city": "Киров"}, res)
    assert res["done"] == ["city"] and len(opened) == loads


def test_press_save_marks_only_the_real_toast(monkeypatch):
    for text, toast in (("изменения сохранены", True), ("черновик сохранен", False)):
        page = _SavePage(after=text)
        _save(monkeypatch, page)
        assert script.press_save(page, _Btn(page)) == "saved"
        assert script.LAST_SAVE["toast"] is toast, text
    # ответа не было — метка прошлого сохранения не остаётся
    script.LAST_SAVE["toast"] = True
    page = _SavePage(after="")
    _save(monkeypatch, page)
    assert script.press_save(page, _Btn(page)) == "unknown" and script.LAST_SAVE["toast"] is False


def test_press_save_toast_before_the_request_returned(monkeypatch):
    """Окно есть, а запрос так и не вернулся — перезагрузка со сверкой остаётся."""
    page = _SavePage(after="изменения сохранены")
    _save(monkeypatch, page)

    class Req:
        method, resource_type, url, post_data = "POST", "fetch", "https://vk.ru/al_x.php", ""
    btn, click = _Btn(page), _Btn.click
    btn.click = lambda: (click(btn), page.net["request"](Req()))
    assert script.press_save(page, btn) == "saved" and script.LAST_SAVE["toast"] is False


def test_settle_waits_for_vk_check_not_a_fixed_pause(monkeypatch):
    """Перед «Сохранить» ждём ответа VK на проверку полей; пришёл — лишней паузы нет."""
    waits, late = [], [0]

    def pause(page, a=1200, b=2600):
        waits.append((a, b))
        late[0] -= 1
        if late[0] == 0:
            script.CHECKING.clear()

    class P:
        def wait_for_load_state(self, *a, **k):
            pass
    monkeypatch.setattr(script, "pause", pause)
    monkeypatch.setattr(script, "say", lambda *a: None)
    script.CHECKING.clear()
    script.settle(P())
    assert waits == [(2000, 3000)]                    # проверок в пути нет — сразу дальше
    waits.clear()
    script.CHECKING.append("запрос")
    late[0] = 4
    script.settle(P())
    assert waits == [(2000, 3000)] + [(400, 600)] * 3  # ждали ровно до ответа
    waits.clear()
    script.CHECKING.append("запрос")
    script.settle(P())
    assert len(waits) == 21                           # не вернулась — не ждём вечно
    script.CHECKING.clear()


def test_check_requests_are_tracked(monkeypatch):
    class Req:
        method, post_data = "POST", ""

        def __init__(self, url):
            self.url = url

    class P:
        def __init__(self):
            self.fns = {}

        def on(self, ev, fn):
            self.fns[ev] = fn

        def remove_listener(self, ev, fn):
            assert self.fns.pop(ev) is fn
    page, seen = P(), []
    a, b = (Req("https://api.vk.ru/method/accountPersonal.validateProfileInfo") for _ in range(2))

    def attempt(*args):
        page.fns["request"](Req("https://vk.ru/al_stat.php"))
        seen.append(len(script.CHECKING))
        page.fns["request"](a)
        page.fns["request"](b)
        seen.append(len(script.CHECKING))
        page.fns["requestfinished"](a)
        page.fns["requestfailed"](b)
        seen.append(len(script.CHECKING))
    monkeypatch.setattr(script, "_personal_try", attempt)
    script._personal_try_logged(page, {}, {}, [], 0)
    assert seen == [0, 2, 0] and not page.fns


# --- два профиля сразу (выключено, пока не включат) --------------------------------

class SlowRun:
    """Скрипт правки «идёт», пока его не отпустят: видно, кто шёл одновременно."""

    def __init__(self, answers=None):
        import threading
        self.cv, self.now, self.started, self.most = threading.Condition(), {}, [], 0
        self.answers = answers or {}

    def __call__(self, cmd, input=None, **kw):
        p = json.loads(input)
        with self.cv:
            self.now[p["name"]] = p["run_lock"]
            self.started.append(p["name"])
            self.most = max(self.most, len(self.now))
            self.cv.notify_all()
            assert self.cv.wait_for(lambda: p["name"] not in self.now, 10)
        ans = self.answers.get(p["name"]) or {"status": "ok", "stage": "steps", "done": ["city"]}
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(ans), stderr="")

    def wait(self, *names):
        with self.cv:
            assert self.cv.wait_for(lambda: set(self.now) == set(names), 10), (names, self.now)

    def let_go(self, name):
        with self.cv:
            del self.now[name]
            self.cv.notify_all()


@pytest.fixture
def duo(base, monkeypatch):
    """Запущенный исполнитель: duo(очередь {имя: прокси}, сколько сразу) → (runner, run)."""
    monkeypatch.setattr(vk_edit, "START_GAP", 0.0)
    monkeypatch.setattr(vk_edit, "POLL", 0.05)
    made = []

    def make(queue, n=2, answers=None):
        for name, proxy in queue.items():
            _acc(name)
            with db.connect() as c:
                db.set_proxy(c, name, proxy)
        with db.connect() as c:
            db.set_setting(c, vk_edit.PARALLEL_SETTING, str(n))
            db.vk_edit_add(c, "b1", [(name, {"city": "X"}) for name in queue])
        run = SlowRun(answers)
        r = vk_edit.Runner(run=run, pause=lambda: 0)
        made.append((r, run))
        r.start()
        return r, run
    yield make
    for r, run in made:
        r._stop.set()
        with run.cv:
            run.now.clear()
            run.cv.notify_all()
        r.stop(10)
        assert not any(t.is_alive() for t in r._threads) and r._plock is None


def _done(*names):
    import time
    until = time.monotonic() + 10
    while time.monotonic() < until:
        with db.connect() as c:
            last = db.vk_edit_latest(c)
        if all(last[n]["status"] not in ("queued", "running") for n in names):
            return last
        time.sleep(0.02)
    raise AssertionError({n: last[n]["status"] for n in names})


def test_one_at_a_time_unless_switched_on(duo):
    import time
    with db.connect() as c:
        assert vk_edit.parallel(c) == 1               # никто не включал
    r, run = duo({"A": "1.1.1.1:80", "B": "2.2.2.2:80"}, n=1)
    run.wait("A")
    time.sleep(0.3)
    assert run.started == ["A"]
    run.let_go("A")
    run.wait("B")
    run.let_go("B")
    _done("A", "B")
    assert run.most == 1


def test_two_at_once_with_own_locks(duo):
    r, run = duo({n: f"{i}.1.1.1:80" for i, n in enumerate("ABCD", 1)})
    run.wait("A", "B")
    assert len(set(run.now.values())) == 2            # у каждого скрипта свой замок
    run.let_go("B")
    run.wait("A", "C")                                # освободилось место — следующий
    run.let_go("A")
    run.wait("C", "D")
    run.let_go("C")
    run.let_go("D")
    assert all(e["status"] == "ok" for e in _done(*"ABCD").values())
    assert sorted(run.started) == list("ABCD") and run.most == 2


def test_same_proxy_never_together(duo):
    """Общий ip:порт — по очереди, даже если логин другой; чужой прокси идёт рядом."""
    import time
    r, run = duo({"A": "1.1.1.1:80:u:p", "B": "http://1.1.1.1:80:x:y", "C": "2.2.2.2:80:u:p"})
    run.wait("A", "C")                                # B перешагнули
    run.let_go("C")
    run.wait("A")
    time.sleep(0.3)
    assert "B" not in run.started                     # место есть, а прокси занят
    run.let_go("A")
    run.wait("B")
    run.let_go("B")
    _done("A", "B", "C")


def test_captcha_stops_both(duo):
    halt = {"status": "failed", "stage": "steps", "halt": True, "message": "VK показал капчу"}
    r, run = duo({n: f"{i}.1.1.1:80" for i, n in enumerate("ABCD", 1)}, answers={"A": halt})
    run.wait("A", "B")
    run.let_go("A")
    last = _done("A", "C", "D")
    assert last["C"]["status"] == last["D"]["status"] == "cancelled"
    run.let_go("B")                                   # начатый доделывается
    assert _done("B")["B"]["status"] == "ok" and sorted(run.started) == ["A", "B"]


def test_switching_back_to_one_on_the_fly(duo, capsys):
    import time
    r, run = duo({n: f"{i}.1.1.1:80" for i, n in enumerate("ABC", 1)})
    run.wait("A", "B")
    assert vk_edit.main(["1"]) == 0 and "сразу 1" in capsys.readouterr().out
    second = next(n for n in "AB" if run.now[n].endswith("-1.lock"))
    run.let_go(second)                                # второе место больше не берёт
    time.sleep(0.3)
    assert run.started in (["A", "B"], ["B", "A"])
    run.let_go("A" if second == "B" else "B")
    run.wait("C")
    run.let_go("C")
    _done("A", "B", "C")


def test_second_profile_opens_later(base, monkeypatch):
    for n in "AB":
        _acc(n)
    with db.connect() as c:
        db.set_setting(c, vk_edit.PARALLEL_SETTING, "2")
        db.vk_edit_add(c, "b1", [(n, {"city": "X"}) for n in "AB"])
    r, run, _ = _runner([{"status": "ok", "stage": "steps", "done": ["city"]}] * 2)
    slept = []
    monkeypatch.setattr(r, "_sleep", lambda left: slept.append(left) or True)
    r._active[0], r._last_start = {"name": "Z", "proxy": ""}, vk_edit.time.monotonic()
    assert r.run_next(1) and run.payloads == [] and 10 < slept[0] <= vk_edit.START_GAP
    r._active.clear()                                 # рядом никого — ждать нечего
    assert r.run_next(1) and len(run.payloads) == 1


def test_parallel_setting_is_bounded(base, capsys):
    with db.connect() as c:
        for v, want in (("9", 2), ("0", 1), ("два", 1), ("", 1), ("2", 2)):
            db.set_setting(c, vk_edit.PARALLEL_SETTING, v)
            assert vk_edit.parallel(c) == want, v
    assert vk_edit.main(["5"]) == 2 and vk_edit.main([]) == 0
    assert "сразу 2" in capsys.readouterr().out       # неверное число ничего не поменяло


def test_restart_waits_for_both_old_scripts(base):
    from tg.tg_lock import ProcessLock
    old = ProcessLock(vk_edit.run_lock_path(1))
    assert old.acquire()
    try:
        assert vk_edit.script_running()
    finally:
        old.release()
    assert not vk_edit.script_running()


# --- окно VK поверх настроек (7 аккаунтов, 24.12.2026) ----------------------------

class _CoveredPage(_LangPage):
    """Настройки, закрытые окном «Link an email address»: пока оно открыто, до кнопки
    языка не достать. stray — видно до нажатия, late — всплывает после первого нажатия."""

    def __init__(self, stray="", late=""):
        super().__init__(3)
        self.stray, self.late, self.ru = stray, late, False

    def evaluate(self, js, arg=None):
        if js is script.FIND_STRAY:
            return self.stray
        if js is script.FIND_PROMO:
            return self.late if self.clicks else ""
        return super().evaluate(js, arg)

    def locator(self, sel):
        loc, page = super().locator(sel), self
        loc.count = lambda: 1
        real = loc.first.click

        def click(timeout=0):
            real()
            if sel == "[data-vke-stray-x]":
                page.stray = ""
            elif sel == "[data-vke-promo-x]":
                page.late = ""
            elif sel == "[data-vke-lang]":
                page.ru = not page.stray and not page.late
        loc.first.click = click
        return loc


@pytest.mark.parametrize("kw,x", [({"stray": "Link an email address"}, "[data-vke-stray-x]"),
                                  ({"late": "Link an email address"}, "[data-vke-promo-x]")])
def test_lang_window_covering_settings_is_closed(monkeypatch, kw, x):
    page = _CoveredPage(**kw)
    _lang(monkeypatch, page)
    monkeypatch.setattr(script, "say", lambda *a: None)
    script.ensure_russian(page, {"name": "A"}, {})
    assert page.lang == 0 and page.clicks.count(x) == 1
    assert page.clicks[-2:] == ["[data-vke-lang]", "[data-vke-ru]"]


def test_captcha_window_is_never_closed_as_stray():
    assert "captcha" in script.FIND_STRAY


class _CapFrame:
    def __init__(self, url="", box=None, text=""):
        self.url, self.box, self.text, self.parent_frame = url, box, text, True

    def frame_element(self):
        return self

    def bounding_box(self):
        return self.box

    def is_visible(self):
        return bool(self.box)

    def is_detached(self):
        return False

    def inner_text(self, sel):
        return self.text


class _CapPage:
    """Страница VK: текст, фреймы, открытые окна, есть ли шапка вошедшего."""

    def __init__(self, text="", frames=(), dialogs=(), header=True):
        self.frames = [_CapFrame(text=text), *frames]
        self.dialogs, self.header = dialogs, header

    def locator(self, sel):
        page = self

        class L:
            first = property(lambda s: s)

            def is_visible(s):
                return page.header

            def all(s):
                return [_Dlg(t) for t in page.dialogs]
        return L()


class _Dlg:
    def __init__(self, text):
        self.text = text

    def is_visible(self):
        return True

    def inner_text(self, timeout=0):
        return self.text


CAP_URL = "https://id.vk.ru/not_robot_captcha?x=1"


@pytest.mark.parametrize("page, is_captcha", [
    (_CapPage("пост: нарисовал с картинки"), False),                       # слова на стене
    (_CapPage("лента", [_CapFrame(CAP_URL, None)]), False),                 # фрейм невидим
    (_CapPage("лента", [_CapFrame(CAP_URL, {"width": 1, "height": 1})]), False),
    (_CapPage("лента", dialogs=["Link an email address"]), False),
    (_CapPage("лента", [_CapFrame(CAP_URL, {"width": 400, "height": 300})]), True),
    (_CapPage("лента", dialogs=["Введите код с картинки"]), True),
    (_CapPage("Confirm you are not a robot", header=False), True),          # капча вместо страницы
])
def test_only_a_captcha_on_screen_stops_the_edit(monkeypatch, page, is_captcha):
    monkeypatch.setattr(script, "say", lambda *a: None)
    assert bool(script.captcha_on(page)) is is_captcha


def test_stop_leaves_a_shot_to_check_it(monkeypatch):
    _open(monkeypatch)
    monkeypatch.setattr(script, "preflight", lambda c, p, t: "42")
    steps = []
    monkeypatch.setattr(script, "diag", lambda page, task, step: steps.append(step))

    def boom(page, t, r):
        raise script.Halt("VK показал капчу")
    monkeypatch.setattr(script, "edit_city", boom)
    res = script.run({"name": "A", "vk_id": "42", "steps": ["city"], "city": "X"})
    assert res["halt"] and steps == ["halt"]
