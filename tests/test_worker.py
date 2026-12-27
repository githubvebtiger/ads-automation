"""Тесты фонового воркера — на :memory:-БД и инъекциях (без сети/Playwright)."""

import sqlite3

import pytest

from core import db
from service import worker


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    db.init(c)
    yield c
    c.close()


def _ready(conn, name, status="replaced", chat="555"):
    db.upsert_account(conn, {"name": name, "vk_login": "+1", "vk_password": "p",
                             "proxy": "", "action": "", "sheet": "s"}, now="T1")
    db.set_status(conn, name, status, now="T1")
    if chat:
        conn.execute("UPDATE accounts SET requested_chat=? WHERE name=?", (chat, name))


def test_login_batch_nothing_to_do(conn):
    assert worker.login_batch(conn, login_fn=lambda a: "logged_in") == []


def test_login_batch_success_sets_status(conn):
    _ready(conn, "vk-1", status="replaced", chat="555")
    res = worker.login_batch(conn, login_fn=lambda a: "logged_in", now="T2")
    assert res[0]["name"] == "vk-1" and res[0]["result"] == "logged_in"
    assert db.get_account(conn, "vk-1")["status"] == "logged_in"


def test_login_batch_failure_sets_status(conn):
    _ready(conn, "vk-1", status="created", chat="555")
    res = worker.login_batch(conn, login_fn=lambda a: "failed", now="T2")
    assert res[0]["result"] == "failed"
    assert db.get_account(conn, "vk-1")["status"] == "failed"


def test_login_batch_respects_concurrency_limit(conn):
    _ready(conn, "vk-1", status="created", chat="1")
    _ready(conn, "vk-2", status="created", chat="2")
    _ready(conn, "vk-3", status="created", chat="3")
    conn.execute("UPDATE accounts SET vk_login=name")
    res = worker.login_batch(conn, login_fn=lambda a: "logged_in", concurrency=2, now="T2")
    assert len(res) == 2                      # за волну — не больше concurrency


def test_login_batch_reports_seconds(conn):
    _ready(conn, "vk-1", status="replaced", chat="555")
    ticks = iter([0.0, 3.0])  # один аккаунт: старт=0, конец=3.0
    res = worker.login_batch(conn, login_fn=lambda a: "logged_in", now="T2",
                             clock=lambda: next(ticks))
    assert res[0]["seconds"] == 3.0


def test_login_batch_error_isolated(conn):
    _ready(conn, "vk-1", status="created", chat="1")

    def boom(a):
        raise RuntimeError("x")

    res = worker.login_batch(conn, login_fn=boom, now="T2")
    assert res[0]["result"].startswith("error: RuntimeError")
    assert db.get_account(conn, "vk-1")["status"].startswith("error")


def _ready_proxy(conn, name, proxy, status="created", chat="555"):
    db.upsert_account(conn, {"name": name, "vk_login": "+1", "vk_password": "p",
                             "proxy": proxy, "action": "", "sheet": "s"}, now="T1")
    db.set_status(conn, name, status, now="T1")
    conn.execute("UPDATE accounts SET requested_chat=? WHERE name=?", (chat, name))


def test_login_batch_flags_bad_proxy_on_failure(conn):
    _ready_proxy(conn, "vk-1", "1.2.3.4:8000:u:p")
    res = worker.login_batch(conn, login_fn=lambda a: "failed", now="T2",
                             proxy_alive=lambda p: False)        # прокси мёртвый
    assert res[0]["result"] == "bad_proxy"


def test_login_batch_keeps_failed_if_proxy_ok(conn):
    _ready_proxy(conn, "vk-1", "1.2.3.4:8000:u:p")
    res = worker.login_batch(conn, login_fn=lambda a: "failed", now="T2",
                             proxy_alive=lambda p: True)         # прокси живой
    assert res[0]["result"] == "failed"


def test_login_batch_no_proxy_check_on_success(conn):
    _ready_proxy(conn, "vk-1", "1.2.3.4:8000:u:p")
    calls = []
    res = worker.login_batch(conn, login_fn=lambda a: "logged_in", now="T2",
                             proxy_alive=lambda p: calls.append(p) or False)
    assert res[0]["result"] == "logged_in" and calls == []      # успех — прокси не пингуем


def test_login_batch_error_checks_proxy(conn):
    _ready_proxy(conn, "vk-1", "1.2.3.4:8000:u:p")

    def boom(a):
        raise RuntimeError("ERR_TUNNEL_CONNECTION_FAILED")

    res = worker.login_batch(conn, login_fn=boom, now="T2", proxy_alive=lambda p: False)
    assert res[0]["result"] == "bad_proxy"


def test_login_batch_tunnel_error_is_bad_proxy_even_if_ping_ok(conn):
    # ERR_TUNNEL — браузер не прошёл через прокси; помечаем bad_proxy даже если
    # health-пинг прокси говорит «жив» (частый ложный положительный результат)
    _ready_proxy(conn, "vk-1", "1.2.3.4:8000:u:p")

    def boom(a):
        raise RuntimeError("Page.goto: net::ERR_TUNNEL_CONNECTION_FAILED")

    res = worker.login_batch(conn, login_fn=boom, now="T2", proxy_alive=lambda p: True)
    assert res[0]["result"] == "bad_proxy"


def test_handoff_writes_creds_to_profile():
    saved = {}
    ok = worker._handoff_to_human(
        {"name": "vk-1", "vk_login": "L", "vk_password": "P"},
        resolve=lambda a: "pid-1",
        save=lambda pid, u, p: saved.update({"pid": pid, "u": u, "p": p}))
    assert ok is True and saved == {"pid": "pid-1", "u": "L", "p": "P"}


def test_handoff_skips_without_creds():
    assert worker._handoff_to_human({"name": "vk-1"},
                                    resolve=lambda a: "pid", save=lambda *a: None) is False


def test_login_batch_counts_attempts(conn):
    _ready(conn, "vk-1", status="created", chat="1")
    worker.login_batch(conn, login_fn=lambda a: "failed", now="T2")
    assert db.get_account(conn, "vk-1")["attempts"] == 1
    db.set_status(conn, "vk-1", "created", "T3")
    worker.login_batch(conn, login_fn=lambda a: "failed", now="T4")
    assert db.get_account(conn, "vk-1")["attempts"] == 2


def test_login_batch_resets_attempts_on_success(conn):
    _ready(conn, "vk-1", status="created", chat="1")
    db.increment_attempts(conn, "vk-1", "T1")
    worker.login_batch(conn, login_fn=lambda a: "logged_in", now="T2")
    assert db.get_account(conn, "vk-1")["attempts"] == 0


def test_requeue_due_returns_eligible(conn):
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    old = (now - timedelta(minutes=60)).isoformat(timespec="seconds")
    fresh = (now - timedelta(minutes=1)).isoformat(timespec="seconds")
    _ready(conn, "ready", status="failed")
    db.set_status(conn, "ready", "failed", old)              # отлежал кулдаун
    _ready(conn, "fresh", status="failed")
    db.set_status(conn, "fresh", "failed", fresh)            # ещё рано
    requeued = worker.requeue_due(conn, now_dt=now)
    assert requeued == ["ready"]
    assert db.get_account(conn, "ready")["status"] == "created"
    assert db.get_account(conn, "fresh")["status"] == "failed"


def test_requeue_due_respects_max_attempts(conn):
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    old = (now - timedelta(minutes=60)).isoformat(timespec="seconds")
    _ready(conn, "spent", status="failed")
    db.set_status(conn, "spent", "failed", old)
    conn.execute("UPDATE accounts SET attempts=9 WHERE name='spent'")
    assert worker.requeue_due(conn, now_dt=now, max_attempts=3) == []  # попытки исчерпаны


def test_requeue_due_retries_error_status(conn):
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    old = (now - timedelta(minutes=60)).isoformat(timespec="seconds")
    _ready(conn, "e", status="failed")
    db.set_status(conn, "e", "error: TimeoutError: boom", old)   # транзиентная ошибка
    assert worker.requeue_due(conn, now_dt=now) == ["e"]
    assert db.get_account(conn, "e")["status"] == "created"


def test_requeue_due_retries_bad_proxy(conn):
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    old = (now - timedelta(minutes=60)).isoformat(timespec="seconds")
    _ready(conn, "bp", status="bad_proxy")
    db.set_status(conn, "bp", "bad_proxy", old)              # кулдаун bad_proxy отлежал
    assert worker.requeue_due(conn, now_dt=now) == ["bp"]
    assert db.get_account(conn, "bp")["status"] == "created"


def test_requeue_due_skips_paused(conn):
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    old = (now - timedelta(minutes=60)).isoformat(timespec="seconds")
    _ready(conn, "p", status="failed")
    db.set_status(conn, "p", "failed", old)
    db.pause_account(conn, "p", old)                         # оператор нажал «Стоп»
    assert worker.requeue_due(conn, now_dt=now) == []        # авто-ретрай не трогает paused
    assert db.get_account(conn, "p")["status"] == "paused"


def test_paused_not_a_login_candidate(conn):
    _ready(conn, "p", status="replaced")
    db.pause_account(conn, "p")
    assert [a["name"] for a in db.accounts_needing_login(conn)] == []  # воркер не логинит paused


def test_login_batch_respects_pause_set_during_login(tmp_path):
    """Оператор нажал «Стоп», пока шёл вход → результат входа не перетирает паузу."""
    import sqlite3
    c = sqlite3.connect(str(tmp_path / "t.db"), check_same_thread=False)
    c.row_factory = sqlite3.Row
    db.init(c)
    _ready(c, "vk-1", status="created")

    def login_fn(acc):
        db.pause_account(c, acc["name"]); c.commit()   # «Стоп» во время входа
        return "logged_in"

    res = worker.login_batch(c, login_fn=login_fn, now="T2")
    assert db.get_account(c, "vk-1")["status"] == "paused"   # пауза сохранена
    assert res[0]["result"] == "paused"
    c.close()


def test_requeue_due_skips_rows_with_pending_action(conn):
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    old = (now - timedelta(minutes=60)).isoformat(timespec="seconds")
    _ready(conn, "x", status="failed")
    db.set_status(conn, "x", "failed", old)
    db._set_field(conn, "x", "action", "replace", old)       # уже в очереди на пересоздание
    assert worker.requeue_due(conn, now_dt=now) == []        # не трогаем
    assert db.get_account(conn, "x")["status"] == "failed"   # статус не перебит


def test_login_batch_skips_credless(conn):
    db.upsert_account(conn, {"name": "vk-1", "vk_login": "", "vk_password": "",
                             "proxy": "", "action": "", "sheet": "s"}, now="T1")
    db.set_status(conn, "vk-1", "created", "T1")
    assert worker.login_batch(conn, login_fn=lambda a: "logged_in") == []  # без кредов не логиним


def test_recreate_pending_runs_queue(conn):
    db.upsert_account(conn, {"name": "vk-new", "vk_login": "+1", "vk_password": "p",
                             "proxy": "1.2.3.4:1:u:pw", "action": "create", "sheet": "s"}, now="T1")
    res = worker.recreate_pending(
        conn,
        find_by_name=lambda name: [],
        create_profile=lambda cfg: "PID",
        to_cloud=lambda ids: None,
        get_profile=lambda pid: {"cloud_id": "CID"},
    )
    assert res[0]["result"] == "created"
    assert db.get_account(conn, "vk-new")["status"] == "created"


# --- заблокированный профиль (Profile is locked) -------------------------------

def test_locked_profile_classified_as_profile_locked(conn):
    """Отказ старта «Profile is locked» — отдельный статац, не error:*."""
    from core import undetectable
    _ready(conn, "lk", status="created", chat="1")

    def locked(a):
        raise undetectable.ProfileLockedError(
            "Undetectable вернул ошибку на /profile/start/abc: Profile is locked")

    res = worker.login_batch(conn, login_fn=locked, now="T2")
    assert res[0]["result"] == "profile_locked"
    assert db.get_account(conn, "lk")["status"] == "profile_locked"


def test_locked_by_message_even_without_the_class(conn):
    """Даже если пришло обычное исключение с текстом про locked — распознаём."""
    _ready(conn, "lk2", status="created", chat="1")
    res = worker.login_batch(conn, login_fn=lambda a: (_ for _ in ()).throw(
        RuntimeError("data: {'error': 'Profile is locked'}")), now="T2")
    assert res[0]["result"] == "profile_locked"


def test_locked_profile_not_notified_to_requester(conn):
    """Политика: сотруднику о проблемах не пишем — только «взято»/«готово».
    Блокировку чинит админ (пинг админам — в bot._job_login)."""
    from core import undetectable
    _ready(conn, "lk3", status="created", chat="555")
    worker.login_batch(conn, login_fn=lambda a: (_ for _ in ()).throw(
        undetectable.ProfileLockedError("Profile is locked")), now="T2")
    assert db.take_unsent(conn) == []


def test_locked_profile_not_auto_retried(conn):
    """Повтор бессмысленен, пока не сняли блокировку: авто-ретрай его НЕ поднимает,
    иначе профиль долбится каждые 10 минут (как в реальном логе неделями)."""
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    old = (now - timedelta(minutes=120)).isoformat(timespec="seconds")
    _ready(conn, "lk4", status="created")
    db.set_status(conn, "lk4", "profile_locked", old)
    assert "lk4" not in worker.requeue_due(conn, now_dt=now)


# --- исчерпанные попытки ------------------------------------------------------
# Без перевода в финальный статус такой аккаунт вечно висит в панели с подписью
# «лимит VK, ждёт», хотя ретраить его уже никто не будет.

def test_expire_exhausted_marks_spent_flood(conn):
    _ready(conn, "spent", status="flood_control")
    db.set_status(conn, "spent", "flood_control", "T1")
    conn.execute("UPDATE accounts SET attempts=4 WHERE name='spent'")
    assert worker.expire_exhausted(conn, max_attempts=4) == ["spent"]
    assert db.get_account(conn, "spent")["status"] == worker.EXHAUSTED_STATUS


def test_expire_exhausted_leaves_accounts_with_attempts_left(conn):
    _ready(conn, "young", status="flood_control")
    db.set_status(conn, "young", "flood_control", "T1")
    conn.execute("UPDATE accounts SET attempts=3 WHERE name='young'")
    assert worker.expire_exhausted(conn, max_attempts=4) == []
    assert db.get_account(conn, "young")["status"] == "flood_control"


def test_expire_exhausted_ignores_manual_statuses(conn):
    """captcha/2fa ждут человека, а не авто-ретрая — счётчик попыток им не приговор."""
    _ready(conn, "cap", status="captcha")
    db.set_status(conn, "cap", "captcha", "T1")
    conn.execute("UPDATE accounts SET attempts=9 WHERE name='cap'")
    assert worker.expire_exhausted(conn, max_attempts=4) == []
    assert db.get_account(conn, "cap")["status"] == "captcha"


def test_expire_exhausted_skips_rows_with_pending_action(conn):
    _ready(conn, "act", status="failed")
    db.set_status(conn, "act", "failed", "T1")
    conn.execute("UPDATE accounts SET attempts=9, action='replace' WHERE name='act'")
    assert worker.expire_exhausted(conn, max_attempts=4) == []
    assert db.get_account(conn, "act")["status"] == "failed"


# --- осколки: профиль удалён в антике, строка в БД осталась --------------------

def test_find_orphans_detects_missing_profile():
    accounts = [
        {"name": "A", "profile_id": "p1", "cloud_id": None},
        {"name": "B", "profile_id": "gone", "cloud_id": "also-gone"},
    ]
    profiles = [{"id": "p1", "name": "A"}]
    assert worker.find_orphans(accounts, profiles) == ["B"]


def test_find_orphans_matches_by_cloud_id_and_name():
    accounts = [
        {"name": "by-cloud", "profile_id": "stale", "cloud_id": "C1"},
        {"name": "ByName", "profile_id": "stale2", "cloud_id": None},
    ]
    profiles = [
        {"id": "x", "cloud_id": "C1", "name": "whatever"},
        {"id": "y", "name": "byname"},                       # регистр не важен (norm_name)
    ]
    assert worker.find_orphans(accounts, profiles) == []


def test_find_orphans_empty_profiles_marks_nothing():
    """Антик пуст/недоступен → не метим вслепую, иначе всё станет осколком."""
    accounts = [{"name": "A", "profile_id": "p1", "cloud_id": None}]
    assert worker.find_orphans(accounts, []) == []


def test_find_orphans_ignores_uncreated_and_pending():
    """Аккаунт без профиля (ещё не создан) и аккаунт в очереди на create/replace/delete
    — НЕ осколки: профиль либо не заводили, либо он сейчас в работе."""
    accounts = [
        {"name": "new", "profile_id": None, "cloud_id": None},            # не создавали
        {"name": "queued", "profile_id": "stale", "cloud_id": None, "action": "replace"},
        {"name": "real-orphan", "profile_id": "gone", "cloud_id": None, "action": ""},
    ]
    profiles = [{"id": "other", "name": "other"}]
    assert worker.find_orphans(accounts, profiles) == ["real-orphan"]


def test_find_orphans_ignores_deleted_accounts():
    """Снятый с учёта (status=deleted) — удалённый, а не осколок: иначе сверка вечно
    держала бы в списке строки, которые уже убрали."""
    accounts = [
        {"name": "removed", "profile_id": "gone", "cloud_id": None, "status": "deleted"},
        {"name": "real-orphan", "profile_id": "gone2", "cloud_id": None, "status": "logged_in"},
    ]
    profiles = [{"id": "other", "name": "other"}]
    assert worker.find_orphans(accounts, profiles) == ["real-orphan"]


def test_expired_account_is_not_requeued_afterwards(conn):
    """Связка как в джобе бота: сначала гасим, потом поднимаем — погашенный не всплывает."""
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    old = (now - timedelta(minutes=120)).isoformat(timespec="seconds")
    _ready(conn, "dead", status="flood_control")
    db.set_status(conn, "dead", "flood_control", old)
    conn.execute("UPDATE accounts SET attempts=4 WHERE name='dead'")
    worker.expire_exhausted(conn, max_attempts=4)
    assert worker.requeue_due(conn, now_dt=now, max_attempts=4) == []
    assert db.get_account(conn, "dead")["status"] == worker.EXHAUSTED_STATUS


def test_exhausted_account_is_not_a_login_candidate(conn):
    _ready(conn, "dead2", status=worker.EXHAUSTED_STATUS)
    db.set_status(conn, "dead2", worker.EXHAUSTED_STATUS, "T1")
    assert [a["name"] for a in db.accounts_needing_login(conn)] == []


def test_flood_cooldown_outlasts_vk_window():
    """Повтор должен приходить ПОСЛЕ окна лимита VK (~20-25 мин), а не внутри него:
    попытка внутри окна не проходит, а продлевает лимит."""
    assert worker.RETRY_COOLDOWN_MIN["flood_control"] >= 40


def test_password_locked_not_auto_retried(conn):
    """Лимит входов по паролю держится часами и лечится куками — авто-ретрай не
    должен его дёргать (иначе жжём попытки и продлеваем лимит)."""
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    old = (now - timedelta(minutes=600)).isoformat(timespec="seconds")
    _ready(conn, "pl", status="password_locked")
    db.set_status(conn, "pl", "password_locked", old)
    assert worker.requeue_due(conn, now_dt=now) == []
    assert worker.expire_exhausted(conn) == []
    assert db.get_account(conn, "pl")["status"] == "password_locked"


# --- осколки по живому /list для решений (выдача, куки, дубли) -----------------

def _acc_rows(n):
    return [{"name": f"a{i}", "profile_id": f"p{i}", "cloud_id": None, "action": None} for i in range(n)]


def test_snapshot_needs_confirmation_from_last_scan():
    """Для решений осколок = двух наблюдений: профиля нет в /list И его отметила прошлая
    сверка. Без подтверждения строка остаётся владельцем (один кривой /list не снимет
    защиту от дублей)."""
    profiles = [{"id": f"p{i}", "name": f"a{i}"} for i in range(7)]          # a7 пропал
    rows = _acc_rows(8)
    assert worker.AntikSnapshot(profiles, confirmed=[]).is_orphan(rows[7]) is False
    assert worker.AntikSnapshot(profiles, confirmed=["a7"]).is_orphan(rows[7]) is True
    assert worker.AntikSnapshot(profiles, confirmed=["a0"]).is_orphan(rows[0]) is False  # профиль есть


def test_snapshot_skips_rows_being_recreated():
    profiles = [{"id": "x", "name": "x"}]
    row = {"name": "a1", "profile_id": "gone", "cloud_id": None, "action": "replace"}
    assert worker.AntikSnapshot(profiles, confirmed=["a1"]).is_orphan(row) is False


def test_antik_snapshot_not_ok_when_antik_unreachable(monkeypatch, tmp_path):
    from core import undetectable
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    def boom(**k):
        raise undetectable.UndetectableError("down")
    monkeypatch.setattr(undetectable, "list_profiles", boom)
    snap = worker.antik_snapshot()
    assert snap.ok is False and snap.profiles is None
    assert snap.is_orphan({"name": "a", "profile_id": "p"}) is False

# --- мёртвые куки из базы снимаются после входа --------------------------------

def _with_cookies(conn, name, cookies='[{"name": "remixsid", "value": "x"}]'):
    db.set_cookies(conn, name, cookies, now="T1")


def _dead_login(result="logged_in"):
    def login(acc):
        acc["cookies_dead"] = True       # так помечает main.login_account
        return result
    return login


def test_login_batch_clears_dead_cookies(conn):
    _ready(conn, "vk-1")
    _with_cookies(conn, "vk-1")
    worker.login_batch(conn, login_fn=_dead_login(), now="T2")
    assert db.get_account(conn, "vk-1")["cookies"] is None
    kinds = [r["kind"] for r in conn.execute("SELECT kind FROM account_log WHERE name='vk-1'")]
    assert "cookies" in kinds


def test_login_batch_clears_dead_cookies_after_vk_id_login(conn):
    """После промаха по ленте вошли по живой сессии VK ID («уже залогинен») — мёртвые
    куки из базы тоже снимаем, иначе они снова затрут сессию при следующем входе."""
    _ready(conn, "vk-1")
    _with_cookies(conn, "vk-1")
    worker.login_batch(conn, login_fn=_dead_login("already_logged_in"), now="T2")
    assert db.get_account(conn, "vk-1")["cookies"] is None


def test_login_batch_keeps_dead_cookies_when_login_failed(conn):
    """Вход по паролю не прошёл (капча/лимит) — куки оставляем: свежей сессии нет."""
    _ready(conn, "vk-1")
    _with_cookies(conn, "vk-1")
    worker.login_batch(conn, login_fn=_dead_login("captcha"), now="T2")
    assert db.get_account(conn, "vk-1")["cookies"]


def test_login_batch_keeps_cookies_uploaded_during_login(conn):
    """Пока шёл вход, оператор загрузил новые куки — их не трогаем."""
    _ready(conn, "vk-1")
    _with_cookies(conn, "vk-1", '[{"name": "remixsid", "value": "fresh"}]')

    def login(acc):
        # вход шёл со старыми куками (снимок до загрузки), в базе уже новые
        acc["cookies"] = '[{"name": "remixsid", "value": "x"}]'
        return _dead_login()(acc)
    worker.login_batch(conn, login_fn=login, now="T2")
    assert "fresh" in db.get_account(conn, "vk-1")["cookies"]


def test_login_batch_keeps_working_cookies(conn):
    _ready(conn, "vk-1")
    _with_cookies(conn, "vk-1")
    worker.login_batch(conn, login_fn=lambda a: "already_logged_in", now="T2")
    assert db.get_account(conn, "vk-1")["cookies"]


def test_login_batch_paused_keeps_dead_cookies(conn):
    """Оператор нажал «Стоп» во время входа — результат входа не применяем, куки тоже."""
    _ready(conn, "vk-1")
    _with_cookies(conn, "vk-1")

    def login(acc):
        return _dead_login()(acc)
    orig = db.get_account

    def paused(c, name):
        row = orig(c, name)
        if row:
            row["status"] = "paused"
        return row
    import unittest.mock as um
    with um.patch.object(db, "get_account", paused):
        worker.login_batch(conn, login_fn=login, now="T2")
    assert orig(conn, "vk-1")["cookies"]



def test_login_batch_vk_blocked_hands_creds_to_profile(conn, monkeypatch):
    """Страница заблокирована VK — разморозка руками, креды кладём в профиль."""
    _ready(conn, "vk-1")
    calls = []
    monkeypatch.setattr(worker, "_handoff_to_human", lambda acc, **k: calls.append(acc["name"]) or True)
    worker.login_batch(conn, login_fn=lambda a: "vk_blocked", now="T2")
    assert calls == ["vk-1"]
    assert db.take_unsent(conn) == []        # сотруднику о проблеме не пишем
    assert db.get_account(conn, "vk-1")["status"] == "vk_blocked"



def test_login_batch_keeps_cookies_when_page_blocked(conn, monkeypatch):
    """Страница заблокирована — свежей сессии может и не быть (VK ID отказал после
    пароля), поэтому куки оставляем: с ними разбирается человек при разморозке."""
    _ready(conn, "vk-1")
    _with_cookies(conn, "vk-1")
    monkeypatch.setattr(worker, "_handoff_to_human", lambda acc, **k: True)
    worker.login_batch(conn, login_fn=_dead_login("vk_blocked"), now="T2")
    assert db.get_account(conn, "vk-1")["cookies"]



# --- сверка папок: в панели — где профиль реально лежит в антике --------------------

def _folder_row(conn, name, folder, pid, **extra):
    db.upsert_account(conn, {"name": name, "vk_login": "+1", "vk_password": "p",
                             "proxy": "", "action": extra.pop("action", ""), "sheet": "s"}, now="T1")
    db.set_folder(conn, name, folder, now="T1")
    conn.execute("UPDATE accounts SET profile_id=? WHERE name=?", (pid, name))
    for k, v in extra.items():
        conn.execute(f"UPDATE accounts SET {k}=? WHERE name=?", (v, name))


def test_sync_folders_takes_antik_folder(conn):
    """С прода: папку переименовали в антике («Гоблин 1 пачка» → «Гоблин-Эльвенто 1
    пачка»), а в панели осталось старое — сверка ставит папку из антика."""
    _folder_row(conn, "1.1.1 А", "Гоблин 1 пачка", "P1")
    _folder_row(conn, "1.1.2 Б", "Рилликс 1", "P2", status="deleted")      # снят с учёта
    _folder_row(conn, "1.1.3 В", "Рилликс 1", "P3", action="replace")      # пересоздают
    _folder_row(conn, "1.1.4 Г", "Рилликс 1", "P4")                       # профиль без папки
    profiles = [{"id": "P1", "name": "1.1.1 А", "cloud_group": "Гоблин-Эльвенто 1 пачка"},
                {"id": "P2", "name": "1.1.2 Б", "cloud_group": "Горилла 1 пачка"},
                {"id": "P3", "name": "1.1.3 В", "cloud_group": "Горилла 1 пачка"},
                {"id": "P4", "name": "1.1.4 Г"}]
    changed = worker.sync_folders(conn, db.list_accounts(conn), profiles,
                                  now="2026-10-12T15:00:00+00:00")
    assert changed == [("1.1.1 А", "Гоблин 1 пачка", "Гоблин-Эльвенто 1 пачка")]
    assert db.get_account(conn, "1.1.1 А")["folder"] == "Гоблин-Эльвенто 1 пачка"
    assert db.get_account(conn, "1.1.2 Б")["folder"] == "Рилликс 1"


def test_sync_folders_takes_the_folder_only_from_its_own_twin(conn):
    """Одноимённые профили в разных папках: первый попавшийся мог быть чужим, а по
    папке из панели замена решает, какой из них удалять."""
    _folder_row(conn, "4.6.3 Н", "Дарси 6", "B")
    _folder_row(conn, "4.6.4 Н", "Дарси 6", "")
    profiles = [{"id": "A", "name": "4.6.3 Н", "cloud_group": "Фред 6"},
                {"id": "B", "name": "4.6.3 Н", "cloud_group": "Дарси 6 пачка"},
                {"id": "C", "name": "4.6.4 Н", "cloud_group": "Фред 6"},
                {"id": "D", "name": "4.6.4 Н", "cloud_group": "Фред 7"}]
    changed = worker.sync_folders(conn, db.list_accounts(conn), profiles,
                                  now="2026-10-12T15:00:00+00:00")
    assert changed == [("4.6.3 Н", "Дарси 6", "Дарси 6 пачка")]     # у второго своего нет


def test_sync_folders_skips_freshly_assigned_folder(conn):
    """Папку только что назначили в панели — антик мог ещё не отдать её в /list."""
    _folder_row(conn, "3.2.1 А", "Гоблин-Демвос 2 пачка", "P1")
    db.log_event(conn, "3.2.1 А", "folder", "папка: Гоблин-Демвос 2 пачка",
                 "2026-10-12T14:55:00+00:00")
    profiles = [{"id": "P1", "name": "3.2.1 А", "cloud_group": "Рилликс 2 себе"}]
    assert worker.sync_folders(conn, db.list_accounts(conn), profiles,
                               now="2026-10-12T15:00:00+00:00") == []
    assert worker.sync_folders(conn, db.list_accounts(conn), profiles,
                               now="2026-10-12T15:30:00+00:00") != []    # позже — сверяем



def test_sync_folders_keeps_choice_whose_move_failed(conn):
    """Назначили папку, а перенос в антике не прошёл — выбор оператора не откатываем."""
    _folder_row(conn, "3.2.1 А", "Гоблин-Демвос 2 пачка", "P1")
    db.log_event(conn, "3.2.1 А", "folder", db.FOLDER_UNMOVED + ": Гоблин-Демвос 2 пачка",
                 "2026-10-01T10:00:00+00:00")
    profiles = [{"id": "P1", "name": "3.2.1 А", "cloud_group": "Рилликс 2 себе"}]
    assert worker.sync_folders(conn, db.list_accounts(conn), profiles,
                               now="2026-10-12T15:00:00+00:00") == []
    assert db.get_account(conn, "3.2.1 А")["folder"] == "Гоблин-Демвос 2 пачка"


def test_sync_folders_does_not_take_a_similar_names_folder(conn):
    """У 12.3.5 своего профиля нет — папку 12.3.1 ему не подставляем."""
    _folder_row(conn, "12.3.5", "Рилликс 4", "GONE")
    profiles = [{"id": "P1", "name": "12.3.1", "cloud_group": "Иван 2"}]
    assert worker.sync_folders(conn, db.list_accounts(conn), profiles,
                               now="2026-10-12T15:00:00+00:00") == []


def test_login_wave_skips_same_proxy_and_same_login(conn):
    """Два входа сразу — только с разных прокси и в разные аккаунты; пропущенный
    остаётся в очереди."""
    _ready_proxy(conn, "vk-1", "1.2.3.4:8000:u:p")
    _ready_proxy(conn, "vk-2", "http://1.2.3.4:8000:x:y")
    _ready_proxy(conn, "vk-3", "5.6.7.8:8000:u:p")
    _ready_proxy(conn, "vk-4", "9.9.9.9:8000:u:p")
    for i in (1, 2, 4):
        conn.execute("UPDATE accounts SET vk_login=? WHERE name=?", (f"+{i}", f"vk-{i}"))
    q = db.accounts_needing_login(conn)
    q.sort(key=lambda a: a["name"])
    assert [a["name"] for a in worker._wave(q, 2)] == ["vk-1", "vk-4"]     # vk-3: логин как у vk-1
    assert [a["name"] for a in worker._wave(q, 1)] == ["vk-1"]
