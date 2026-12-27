"""Тесты оркестрации батч-входа — login_one и sleep инъектируются (без браузера)."""

import json

from vk import batch_login as b
from vk.vk_login import VkLoginResult


def acc(pid=None, name=None):
    return {"profile_id": pid, "name": name, "vk_login": "+1", "vk_password": "p"}


# Резолверы для инъекции (без реального обращения к Undetectable):
RESOLVE_OK = lambda a: "PID"            # профиль всегда находится
RESOLVE_NONE = lambda a: None           # профиль не найден
RESOLVE_BY_PID = lambda a: ("PID" if a.get("profile_id") else None)


def test_skip_account_not_resolvable(tmp_path):
    calls = []
    results = b.run_batch(
        [acc(name="x")],
        login_one=lambda a, profile_id=None: calls.append(a) or VkLoginResult.LOGGED_IN,
        sleep=lambda s: None,
        results_file=tmp_path / "r.jsonl",
        now=lambda: "T",
        resolve=RESOLVE_NONE,
    )
    assert results[0]["result"] == "skipped_not_found"
    assert calls == []  # вход не вызывался


def test_pause_between_real_logins_only(tmp_path):
    slept = []
    b.run_batch(
        [acc(pid="A"), acc(pid="B"), acc(pid="C")],
        login_one=lambda a, profile_id=None: VkLoginResult.LOGGED_IN,
        sleep=lambda s: slept.append(s),
        pause_between=999,
        results_file=tmp_path / "r.jsonl",
        now=lambda: "T",
        resolve=RESOLVE_OK,
    )
    # пауза только МЕЖДУ аккаунтами: 3 аккаунта → 2 паузы, не перед первым
    assert slept == [999, 999]


def test_skipped_accounts_do_not_trigger_pause(tmp_path):
    slept = []
    b.run_batch(
        [acc(pid=None), acc(pid="A"), acc(pid=None), acc(pid="B")],
        login_one=lambda a, profile_id=None: VkLoginResult.LOGGED_IN,
        sleep=lambda s: slept.append(s),
        pause_between=10,
        results_file=tmp_path / "r.jsonl",
        now=lambda: "T",
        resolve=RESOLVE_BY_PID,  # находятся только те, у кого есть profile_id
    )
    assert slept == [10]  # только одна пауза между двумя реальными входами


def test_flood_retry_then_success(tmp_path):
    seq = iter([VkLoginResult.FLOOD, VkLoginResult.LOGGED_IN])
    slept = []
    results = b.run_batch(
        [acc(pid="A")],
        login_one=lambda a, profile_id=None: next(seq),
        sleep=lambda s: slept.append(s),
        results_file=tmp_path / "r.jsonl",
        now=lambda: "T",
        resolve=RESOLVE_OK,
    )
    assert results[0]["result"] == VkLoginResult.LOGGED_IN
    assert slept == [b.FLOOD_RETRY_SEC]  # одна пауза-ретрай при flood


def test_flood_retries_exhausted(tmp_path):
    calls = []
    result = b.login_with_retry(
        acc(pid="A"),
        login_one=lambda a, profile_id=None: calls.append(1) or VkLoginResult.FLOOD,
        sleep=lambda s: None,
        flood_retries=1,
        flood_wait=0,
    )
    assert result == VkLoginResult.FLOOD
    assert len(calls) == 2  # первая попытка + 1 ретрай


def test_no_flood_no_retry_no_sleep():
    slept = []
    result = b.login_with_retry(
        acc(pid="A"),
        login_one=lambda a, profile_id=None: VkLoginResult.LOGGED_IN,
        sleep=lambda s: slept.append(s),
        flood_retries=3,
    )
    assert result == VkLoginResult.LOGGED_IN
    assert slept == []


def test_exception_isolated_per_account(tmp_path):
    def login_one(a, profile_id=None):
        if a["profile_id"] == "A":
            raise RuntimeError("boom")
        return VkLoginResult.LOGGED_IN

    results = b.run_batch(
        [acc(pid="A"), acc(pid="B")],
        login_one=login_one,
        sleep=lambda s: None,
        pause_between=0,
        results_file=tmp_path / "r.jsonl",
        now=lambda: "T",
        resolve=RESOLVE_OK,
    )
    assert results[0]["result"].startswith("error: RuntimeError")
    assert results[1]["result"] == VkLoginResult.LOGGED_IN  # батч не упал


def test_env_int_fallback(monkeypatch):
    monkeypatch.delenv("VK_PAUSE_BETWEEN_SEC", raising=False)
    assert b._env_int("VK_PAUSE_BETWEEN_SEC", 1500) == 1500
    monkeypatch.setenv("VK_PAUSE_BETWEEN_SEC", "42")
    assert b._env_int("VK_PAUSE_BETWEEN_SEC", 1500) == 42
    monkeypatch.setenv("VK_PAUSE_BETWEEN_SEC", "25m")  # мусор → откат
    assert b._env_int("VK_PAUSE_BETWEEN_SEC", 1500) == 1500


def test_record_result_io_error_does_not_raise(tmp_path):
    # родитель — файл, а не папка → mkdir упадёт; запись не должна бросать
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    bad = blocker / "r.jsonl"
    b.record_result({"ts": "T", "account": "A", "result": "x"}, results_file=bad)  # не бросает


def test_batch_survives_record_failure(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    results = b.run_batch(
        [acc(pid="A"), acc(pid="B")],
        login_one=lambda a, profile_id=None: VkLoginResult.LOGGED_IN,
        sleep=lambda s: None,
        pause_between=0,
        results_file=blocker / "r.jsonl",  # запись будет падать
        now=lambda: "T",
        resolve=RESOLVE_OK,
    )
    assert [r["result"] for r in results] == [VkLoginResult.LOGGED_IN, VkLoginResult.LOGGED_IN]


def test_on_result_called_per_account(tmp_path):
    seen = []
    b.run_batch(
        [acc(pid="A"), acc(name="x")],   # A резолвится, x — нет
        login_one=lambda a, profile_id=None: VkLoginResult.LOGGED_IN,
        sleep=lambda s: None,
        pause_between=0,
        results_file=tmp_path / "r.jsonl",
        now=lambda: "T",
        resolve=RESOLVE_BY_PID,
        on_result=lambda account, result: seen.append(
            (account.get("name") or account.get("profile_id"), result)),
    )
    assert seen == [("A", VkLoginResult.LOGGED_IN), ("x", "skipped_not_found")]


def test_on_result_error_does_not_break_batch(tmp_path):
    def boom(account, result):
        raise RuntimeError("sheet write failed")
    results = b.run_batch(
        [acc(pid="A"), acc(pid="B")],
        login_one=lambda a, profile_id=None: VkLoginResult.LOGGED_IN,
        sleep=lambda s: None,
        pause_between=0,
        results_file=tmp_path / "r.jsonl",
        now=lambda: "T",
        resolve=RESOLVE_OK,
        on_result=boom,
    )
    assert [r["result"] for r in results] == [VkLoginResult.LOGGED_IN, VkLoginResult.LOGGED_IN]


def test_run_batch_writes_status_to_db(tmp_path):
    import sqlite3
    from core import db
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    db.init(c)
    db.upsert_account(c, {"name": "vk-1", "vk_login": "+1", "vk_password": "p",
                          "proxy": "", "action": "", "sheet": "emp1"}, now="T1")
    accounts = db.list_accounts(c)
    b.run_batch(
        accounts,
        login_one=lambda a, profile_id=None: VkLoginResult.LOGGED_IN,
        sleep=lambda s: None,
        pause_between=0,
        results_file=tmp_path / "r.jsonl",
        now=lambda: "T",
        resolve=RESOLVE_OK,
        on_result=lambda account, result: db.set_status(c, account["name"], result),
    )
    assert db.get_account(c, "vk-1")["status"] == VkLoginResult.LOGGED_IN


def test_results_written_to_jsonl(tmp_path):
    rf = tmp_path / "r.jsonl"
    # детерминированные часы: каждый вызов +1.5s, чтобы seconds был стабилен
    ticks = iter([0.0, 1.5, 10.0, 11.5])
    b.run_batch(
        [acc(pid="A"), acc(pid="B")],
        login_one=lambda a, profile_id=None: VkLoginResult.LOGGED_IN,
        sleep=lambda s: None,
        pause_between=0,
        results_file=rf,
        now=lambda: "T",
        resolve=RESOLVE_OK,
        clock=lambda: next(ticks),
    )
    lines = rf.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    rec = json.loads(lines[0])
    assert rec == {"ts": "T", "account": "A", "result": VkLoginResult.LOGGED_IN,
                   "seconds": 1.5}


def test_run_batch_records_login_seconds(tmp_path):
    ticks = iter([0.0, 2.0])  # один аккаунт: старт=0, конец=2.0
    results = b.run_batch(
        [acc(pid="A")],
        login_one=lambda a, profile_id=None: VkLoginResult.LOGGED_IN,
        sleep=lambda s: None,
        results_file=tmp_path / "r.jsonl",
        now=lambda: "T",
        resolve=RESOLVE_OK,
        clock=lambda: next(ticks),
    )
    assert results[0]["seconds"] == 2.0
