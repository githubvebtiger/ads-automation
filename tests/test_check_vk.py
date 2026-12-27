"""ops/check_vk.py — проверка аккаунтов VK без входа и без изменений в панели."""

from datetime import datetime, timedelta

import sys

import pytest

from core import db
from profiles import manual_hold
from core import undetectable
from ops import check_vk as cv


@pytest.fixture(autouse=True)
def _tmp(monkeypatch, tmp_path):
    monkeypatch.setenv("VK_DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db", raising=False)
    monkeypatch.setattr(manual_hold, "FILE", tmp_path / "hold.json")


def _p(pid, name, group):
    return {"id": pid, "name": name, "cloud_group": group}


def test_pick_takes_only_wanted_folders_in_order():
    got = cv.pick([_p("1", "10.1 Б", "[Мисти] Дарси 1"), _p("2", "2.1 А", "[Мисти]  дарси 1"),
                   _p("3", "1.1 В", "Дарси 1 пачка"), _p("4", "1.1 Г", "[Мисти] Дарси Резерв 1"),
                   _p("5", "1.1 Д", "[Вегас] Зевс 4"), _p("6", "1.1 Е", "")], "[Мисти] Дарси")
    assert [p["id"] for p in got] == ["2", "1", "4"]


@pytest.mark.parametrize("row, busy", [
    ({"status": "logged_in"}, ""), ({"status": "vk_blocked"}, ""), ({"status": None}, ""),
    ({"status": "retry_exhausted"}, ""), ({"status": "logged_in", "action": "replace"}, cv.REPLACING),
    ({"held_action": "replace"}, "замена прервана"), ({"request": "requested"}, "открыта заявка"),
    ({"status": "created"}, cv.LOGIN), ({"status": "failed"}, "ждёт повтора входа"),
    ({"status": "error: x"}, "ждёт повтора входа")])
def test_busy_accounts_are_skipped(row, busy):
    """Запись находим и по имени с лишним пробелом, и по id, если профиль переименовали."""
    with db.connect() as c:
        db.upsert_account(c, {"name": "1.1  Иван"})
        db.set_profile_id(c, "1.1  Иван", "P")
        for k, v in row.items():
            c.execute(f"UPDATE accounts SET {k}=?", (v,))
    assert cv.busy_reason("X", "1.1 иван") == cv.busy_reason("P", "другое имя") == busy
    assert cv.busy_reason("X", "чужой") == ""


def test_run_resumes_and_rechecks_only_unanswered(tmp_path):
    out = tmp_path / "c.csv"
    answers = {"1 А": (cv.ALIVE, ""), "1 Б": (cv.UNCLEAR, "капча"), "1 В": (cv.BANNED, "до; 5\nмая")}
    res = {}
    cv.run([_p(n, n, "F") for n in answers], res, out, lambda p: answers[p["name"]], lambda s: None)
    assert res == {cv.ALIVE: ["1 А"], cv.UNCLEAR: ["1 Б"], cv.BANNED: ["1 В"]}
    now = datetime.now()
    assert cv.checked_before(out, now - timedelta(hours=1)) == {"1 А", "1 В"}
    assert cv.checked_before(out, now + timedelta(hours=1)) == set()


def test_run_skips_account_taken_into_work_and_keeps_status(tmp_path):
    with db.connect() as c:
        db.upsert_account(c, {"name": "1.1  Иван", "action": "replace"})
        db.upsert_account(c, {"name": "1.2 Пётр"})
        db.set_status(c, "1.2 Пётр", "logged_in")
    opened, res = [], {}
    cv.run([_p("1", "1.1 иван", "F"), _p("2", "1.2 Пётр", "F")], res, tmp_path / "c.csv",
           lambda p: opened.append(p["id"]) or (cv.BANNED, ""), lambda s: None)
    assert opened == ["2"] and res[cv.BUSY] == ["1.1 иван"]
    with db.connect() as c:
        assert db.get_account(c, "1.2 Пётр")["status"] == "logged_in"


def test_run_stops_when_antik_hangs(tmp_path):
    tried = []

    def down(p):
        tried.append(p["id"])
        raise undetectable.UndetectableTransportError("нет")
    cv.run([_p(str(i), str(i), "F") for i in range(9)], {}, tmp_path / "c.csv", down, lambda s: None)
    assert len(tried) == cv.MAX_ANTIK_FAILS


@pytest.mark.parametrize("text", ["Profile already started", "Profile is locked"])
def test_someone_elses_window_is_not_touched(monkeypatch, text):
    calls = []

    def get(path, **kw):
        if path == "/list":
            return {"data": {"P": {"name": "1.1 Иван", "status": "Available"}}}
        calls.append(path)
        raise undetectable.UndetectableError(text)
    monkeypatch.setattr(undetectable, "_get", get)
    assert cv.check(_p("P", "1.1 Иван", "F"))[0] == cv.BUSY
    assert calls == ["/profile/start/P"]            # ни stop, ни unlock
    assert manual_hold.held() == set()


def test_profile_is_closed_after_a_failure(monkeypatch):
    calls, stuck = [], {"v": "Available"}

    def get(path, **kw):
        calls.append(path)
        if path == "/profile/stop/P":
            stuck["v"] = "Locked"                   # антик не снял замок сам
        return {"data": {"debug_port": 1}} if "start" in path else \
            {"data": {"P": {"name": "x", "status": stuck["v"]}}}
    monkeypatch.setattr(undetectable, "LOCK_WAIT", 0)
    monkeypatch.setattr(undetectable, "_get", get)
    monkeypatch.setattr(cv, "CDP_TIMEOUT_MS", 500)
    with pytest.raises(Exception):
        cv.check(_p("P", "1.1 Иван", "F"))          # к браузеру не подключились
    assert "/profile/stop/P" in calls and calls[-1] == "/profile/unlock/P"


def test_open_or_reserved_profile_is_not_started(monkeypatch):
    calls = []
    status = {"v": "Started"}

    def get(path, **kw):
        calls.append(path)
        return {"data": {"P": {"name": "1.1 Иван", "status": status["v"]}}}
    monkeypatch.setattr(undetectable, "_get", get)
    assert cv.check(_p("P", "1.1 Иван", "F"))[0] == cv.BUSY
    status["v"] = "Available"
    manual_hold.hold("1.1 Иван", 60)
    assert cv.check(_p("P", "1.1 Иван", "F"))[0] == cv.BUSY
    assert manual_hold.held() == {"1.1 Иван"}                  # бронь человека цела
    assert set(calls) == {"/list"}


def _late(monkeypatch, opens_after):
    """Антик не ответил на запуск, а окно поднялось позже."""
    calls, polls = [], []

    def get(path, **kw):
        if path == "/list":
            polls.append(1)
            up = calls and opens_after < len(polls) and "/profile/stop/P" not in calls
            return {"data": {"P": {"name": "1.1 Иван", "status": "Started" if up else "Available"}}}
        calls.append(path)
        if "start" in path:
            raise undetectable.UndetectableTransportError("timeout")
        return {"data": {}}
    monkeypatch.setattr(undetectable, "_get", get)
    monkeypatch.setattr(cv.time, "sleep", lambda s: None)
    return calls


def test_browser_that_opens_late_is_closed(monkeypatch):
    calls = _late(monkeypatch, opens_after=5)
    with pytest.raises(undetectable.UndetectableTransportError):
        cv.check(_p("P", "1.1 Иван", "F"))
    assert calls == ["/profile/start/P", "/profile/stop/P"]     # замка нет — снимать нечего


def test_window_taken_by_the_bot_is_left_alone(monkeypatch):
    with db.connect() as c:
        db.upsert_account(c, {"name": "1.1 Иван", "action": "replace"})
    calls = _late(monkeypatch, opens_after=1)
    with pytest.raises(undetectable.UndetectableTransportError):
        cv.check(_p("P", "1.1 Иван", "F"))
    assert calls == ["/profile/start/P"]


def test_same_names_are_separate_profiles(tmp_path):
    out = tmp_path / "c.csv"
    cv.run([_p("1", "1 А", "F")], {}, out, lambda p: (cv.ALIVE, ""), lambda s: None)
    assert cv.checked_before(out, datetime.now() - timedelta(hours=1)) == {"1"}


def test_database_error_does_not_stop_the_run(monkeypatch, tmp_path):
    monkeypatch.setattr(cv, "busy_reason", lambda *a: 1 / 0)
    res = {}
    cv.run([_p("1", "1 А", "F"), _p("2", "1 Б", "F")], res, tmp_path / "c.csv",
           lambda p: (cv.ALIVE, ""), lambda s: None)
    assert res == {cv.ERROR: ["1 А", "1 Б"]}


def test_ctrl_c_stops_the_run_even_if_profile_did_not_close(monkeypatch, tmp_path):
    opened = []

    def get(path, **kw):
        if path == "/list":
            return {"data": {"P": {"name": "1.1 Иван", "status": "Started" if opened else "Available"}}}
        if "start" in path:
            opened.append(path)
            raise KeyboardInterrupt
        return {"data": {}}                         # stop «прошёл», а профиль всё ещё открыт
    monkeypatch.setattr(undetectable, "_get", get)
    with pytest.raises(KeyboardInterrupt):
        cv.run([_p("P", "1.1 Иван", "F"), _p("Q", "1.2 Пётр", "F")], {}, tmp_path / "c.csv",
               sleep=lambda s: None)
    assert len(opened) == 1


def test_days_picks_accounts_issued_by_requests():
    old, fresh = "2000-01-01T00:00:00+00:00", "2999-01-01T00:00:00+00:00"
    with db.connect() as conn:
        conn.execute("INSERT INTO accounts(name, profile_id) VALUES ('1.1.1 Иван', 'P1')")
        for name, at, res in [("1.1.1 Иван", fresh, "logged_in"), ("1.1.2 Пётр", fresh, None),
                              ("1.1.3 Олег", fresh, "cancelled"), ("1.1.4 Анна", old, "logged_in"),
                              ("1.1.5 Нет", fresh, "logged_in"), ("1.1.1 Иван", fresh, None)]:
            conn.execute("INSERT INTO replacements(name, fulfilled_at, result) VALUES (?, ?, ?)",
                         (name, at, res))
    wanted = cv.issued_since("2026-01-01T00:00:00+00:00")
    assert [w["name"] for w in wanted] == ["1.1.1 Иван", "1.1.2 Пётр", "1.1.5 Нет"]
    profiles = [_p("P1", "1.1.1 Иван (переименован)", "Б"), _p("X", "1.1.1 Иван", "А"),
                _p("P2", "1.1.2  пётр", "А"), _p("P3", "1.1.2 Пётр", "В"), _p("P4", "1.1.3 Олег", "А")]
    got, missing, guessed = cv.pick_issued(profiles, wanted)
    # по id из панели — только свой профиль, хоть его и переименовали; без id — все одноимённые
    assert [p["id"] for p in got] == ["P2", "P1", "P3"] and missing == ["1.1.5 Нет"] and guessed == 1
    assert [p["id"] for p in cv.pick_issued(profiles, wanted, "а")[0]] == ["P2"]
    # id из панели есть, но профиля с ним в антике нет — одноимённый чужой не берём
    got, missing, _ = cv.pick_issued([_p("X", "1.1.1 Иван", "А")], [wanted[0]])
    assert got == [] and missing == ["1.1.1 Иван"]
    # без id: дубль-индекс «(2)» находится, папка из панели отсекает чужие
    w = {"name": "1.1.7 Юля", "ids": set(), "folder": "Наша"}
    got, missing, guessed = cv.pick_issued(
        [_p("A", "1.1.7 Юля (2)", "Наша"), _p("B", "1.1.7 Юля", "Чужая")], [w])
    assert [p["id"] for p in got] == ["A"] and missing == []
    got, _, _ = cv.pick_issued([_p("A", "1.1.7 Юля (2)", "Наша"), _p("C", "1.1.8 Яна", "Наша")], [w])
    assert [p["id"] for p in got] == ["A"]


def test_parallel_run_checks_each_profile_once_and_at_the_same_time(tmp_path):
    import threading
    import time as _t
    now, peak, seen, lock = [0], [0], [], threading.Lock()

    def one(p):
        with lock:
            now[0] += 1
            peak[0] = max(peak[0], now[0])
            seen.append(p["id"])
        _t.sleep(0.05)
        with lock:
            now[0] -= 1
        return cv.ALIVE, ""
    res, out = {}, tmp_path / "c.csv"
    cv.run([_p(str(i), f"1.{i} А", "F") for i in range(7)], res, out, one, lambda s: None, parallel=5)
    assert sorted(seen) == [str(i) for i in range(7)] and len(res[cv.ALIVE]) == 7
    assert 1 < peak[0] <= cv.MAX_PARALLEL                    # одновременно, но не больше потолка
    assert len(cv.checked_before(out, datetime.now() - timedelta(hours=1))) == 7


def test_parallel_run_stops_when_antik_hangs(tmp_path):
    tried = []

    def down(p):
        tried.append(p["id"])
        raise undetectable.UndetectableTransportError("нет")
    cv.run([_p(str(i), str(i), "F") for i in range(30)], {}, tmp_path / "c.csv", down,
           lambda s: None, parallel=3)
    assert cv.MAX_ANTIK_FAILS <= len(tried) < cv.MAX_ANTIK_FAILS + cv.MAX_PARALLEL


def test_check_closes_profile_from_a_worker_thread(monkeypatch):
    """В потоке нельзя трогать сигналы: раньше это роняло закрытие профиля."""
    import threading
    calls = []

    def get(path, **kw):
        calls.append(path)
        if path == "/list":
            return {"data": {"P": {"name": "1.1 Иван", "status": "Available"}}}
        if "start" in path:
            raise undetectable.UndetectableTransportError("нет", not_sent=False)
        return {"data": {}}
    monkeypatch.setattr(undetectable, "_get", get)
    monkeypatch.setattr(undetectable, "stop_profile_verified", lambda pid: True)
    monkeypatch.setattr(undetectable, "release_lock", lambda pid: True)
    monkeypatch.setattr(cv, "LATE_START", 0)
    box = []

    def go():
        try:
            cv.check(_p("P", "1.1 Иван", "F"))
        except Exception as exc:
            box.append(exc)
    t = threading.Thread(target=go)
    t.start()
    t.join(10)
    assert box and isinstance(box[0], undetectable.UndetectableTransportError)


def test_antik_refusal_text_goes_to_the_file():
    exc = undetectable.UndetectableError(
        "Undetectable вернул ошибку на /profile/start/a1b2c3d4e5f6: {'code': 1, 'status': 'error', "
        "'data': {'error': 'Proxy http://usr:pwd@1.2.3.4:8000 failed, see C:\\\\Users\\\\x\\\\log.txt'}}")
    t = cv.antik_reason(exc)
    assert t.startswith("Proxy") and "pwd" not in t and "usr" not in t and "Users" not in t
    assert "[скрыто]" in t
    v, d, _, antik = cv._one(_p("1", "1.1 Иван", "F"), lambda p: (_ for _ in ()).throw(exc))
    assert v == cv.ERROR and d.startswith("антик: Proxy") and not antik
    assert cv.antik_reason(undetectable.UndetectableError("на /x: {'status': 'error'}"))


@pytest.mark.parametrize("parallel", [1, 3])
def test_run_stops_on_the_same_error_in_a_row(tmp_path, parallel):
    tried = []

    def refuse(p):
        tried.append(p["id"])
        raise undetectable.UndetectableError(
            f"Undetectable вернул ошибку на /profile/start/{p['id']}: "
            f"{{'status': 'error', 'data': {{'error': 'Profile {p['id']}abcdef12 is not synced'}}}}")
    out = tmp_path / "c.csv"
    cv.run([_p(f"9{i:07d}", str(i), f"F{i % 2}") for i in range(30)], {}, out, refuse,
           lambda s: None, parallel=parallel)
    assert cv.MAX_SAME_ERRORS <= len(tried) < cv.MAX_SAME_ERRORS + cv.MAX_PARALLEL
    assert "is not synced" in out.read_text(encoding="utf-8-sig")
    tried.clear()                                   # одна папка — терпим дольше: битая пачка
    cv.run([_p(f"8{i:07d}", str(i), "F") for i in range(40)], {}, tmp_path / "d.csv", refuse,
           lambda s: None)
    assert len(tried) == cv.MAX_SAME_IN_FOLDER


def test_page_errors_without_antik_text_do_not_stop(tmp_path):
    tried = []

    def boom(p):
        tried.append(p["id"])
        raise TimeoutError("slow")
    cv.run([_p(str(i), str(i), f"F{i % 3}") for i in range(20)], {}, tmp_path / "c.csv", boom,
           lambda s: None)
    assert len(tried) == 20


def test_antik_text_hides_proxy_paths_and_raw_answer():
    def r(err):
        return cv.antik_reason(undetectable.UndetectableError(
            "Undetectable вернул ошибку на /profile/start/x: " + repr({"status": "error", "data": err})))
    t = r({"error": "Proxy socks5://1.2.3.4:8000:usr:pwd failed"})
    assert "usr" not in t and "pwd" not in t
    assert "pass" not in r({"error": "bad http://usr:p@ss@1.2.3.4:80 and http://u:pa/ss@1.2.3.4"})
    t = r({"error": "cannot read C:\\Program Files\\Undetectable\\profiles\\abc"})
    assert "Files" not in t and "Undetectable" not in t and "[путь]" in t
    t = r({"proxy": "socks5://h:1080:login:secret"})            # сообщения нет — ответ не пишем
    assert "secret" not in t and "login" not in t and "без объяснения" in t
    t = cv.antik_reason(undetectable.UndetectableError("запущен, но нет порта: {'ws': 'x', 'p': 'q:1:a:b'}"))
    assert "q:1" not in t


def test_failed_profiles_go_last_on_rerun(tmp_path, monkeypatch, capsys):
    out = tmp_path / "c.csv"
    now = datetime.now().isoformat(timespec="seconds")
    for pid, verdict in (("1", cv.ERROR), ("2", cv.ALIVE)):
        cv.save(out, dict(zip(cv.FIELDS, [now, "F", pid, verdict, "", pid])))
    assert cv.failed_before(out, datetime.now() - timedelta(hours=1)) == {"1"}
    monkeypatch.setattr(cv, "OUT", out)
    monkeypatch.setattr(undetectable, "list_profiles",
                        lambda: [_p(i, f"1.{i} Иван", "F") for i in ("1", "2", "3")])
    got = []
    monkeypatch.setattr(cv, "run", lambda todo, res, **kw: got.extend(p["id"] for p in todo))
    monkeypatch.setattr(sys, "argv", ["check_vk.py", "F"])
    cv.main()
    assert got == ["3", "1"]                         # проверенный пропущен, с ошибкой — в конце
    assert "пойдут последними" in capsys.readouterr().out


def test_different_errors_do_not_stop_the_run(tmp_path):
    tried = []

    def mixed(p):
        tried.append(p["id"])
        if int(p["id"]) % 2:
            return cv.ALIVE, ""
        raise undetectable.UndetectableError("на /x: {'status': 'error', 'data': {'error': 'boom'}}")
    cv.run([_p(str(i), str(i), "F") for i in range(12)], {}, tmp_path / "c.csv", mixed, lambda s: None)
    assert len(tried) == 12
