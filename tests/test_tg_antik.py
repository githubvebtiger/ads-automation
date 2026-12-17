"""Спамблок в проверке сессий и вход в Telegram Web в профиле антика.

Telegram, антик и браузер здесь не участвуют: клиент Telegram — подставной,
скрипт задачи — функция, отвечающая как скрипт.
"""

import asyncio
import json
import sys

import pytest

import db
import tg_jobs
import webapp
from test_tg_jobs import GOOD, _account, _err, _hdr, _items, _ops, _runner, env  # noqa: F401
from test_tg_jobs import _client as _c


def _antik_job(ids):
    with db.connect() as conn:
        rows = [(i, db.tg_get_client(conn, i)["name"]) for i in ids]
        return db.tg_job_create(conn, "antik", rows, by="999")


def _check_job(ids):
    with db.connect() as conn:
        rows = [(i, db.tg_get_client(conn, i)["name"]) for i in ids]
        return db.tg_job_create(conn, "check", rows, by="999")


# --- @SpamBot ------------------------------------------------------------------------

@pytest.mark.parametrize("text, spam, until", [
    ("Good news, no limits are currently applied to your account. You're free as a bird!", "free", ""),
    ("Ваш аккаунт свободен от каких-либо ограничений.", "free", ""),
    ("Unfortunately, ... Your account is now limited until 12 Jan 2027, 13:45 UTC.", "limited", "12 Jan 2027"),
    ("К сожалению, ваш аккаунт ограничен. Ограничения будут автоматически сняты 12 янв. 2027 г., 13:45 UTC.",
     "limited", "12 янв. 2027"),
    ("I'm afraid some Telegram users found your messages annoying and your account is now limited.",
     "limited", ""),
    ("Hello!", "unknown", ""),
])
def test_spambot_answers_are_understood_in_both_languages(text, spam, until):
    common = _ops("tg_common")
    got = common.parse_spam(text)
    assert (got["spam"], got["spam_until"]) == (spam, until)


class _Msg:
    def __init__(self, mid, text, out=False):
        self.id, self.message, self.out = mid, text, out


class _Bot:
    def __init__(self, replies, boom=None):
        self.replies, self.boom, self.sent = list(replies), boom, []

    async def get_input_entity(self, who):
        if self.boom:
            raise self.boom
        return "spambot"

    async def send_message(self, who, text):
        self.sent.append((who, text))
        return _Msg(10, text, out=True)

    async def get_messages(self, who, limit):
        return self.replies.pop(0) if self.replies else []


async def _nosleep(_):
    return None


def test_spam_status_waits_for_the_bots_reply_not_our_own_message():
    common = _ops("tg_common")
    bot = _Bot([[_Msg(10, "/start", out=True)],
                [_Msg(11, "Good news, no limits are currently applied"), _Msg(10, "/start", out=True)]])
    got = asyncio.run(common.spam_status(bot, 5, sleep=_nosleep))
    assert got["spam"] == "free" and bot.sent == [("spambot", "/start")]


def test_spam_status_never_fails_the_check():
    """Бот молчит или Telegram отказал — проверка сессии всё равно удалась."""
    common = _ops("tg_common")
    got = asyncio.run(common.spam_status(_Bot([]), 5, sleep=_nosleep))
    assert got["spam"] == "unknown" and "не ответил" in got["spam_text"]
    flood = _err("FloodWaitError", seconds=30)()
    got = asyncio.run(common.spam_status(_Bot([], boom=flood), 5, sleep=_nosleep))
    assert got["spam"] == "unknown" and "30 с" in got["spam_text"]


def test_spamblock_is_kept_on_the_account_and_counts_as_a_problem(env):
    cid = _account(env, "1.2.1 Иван")
    _check_job([cid])
    runner, _ = _runner({"status": "ok", "state": "alive", "user_id": 7, "username": "ivan",
                         "spam": "limited", "spam_until": "12 Jan 2027", "spam_text": "limited"})
    runner.run_next()
    info = json.loads(_c(cid)["tg_info"])
    assert (info["spam"], info["spam_until"]) == ("limited", "12 Jan 2027") and info["spam_at"]
    assert _items(1)["1.2.1 Иван"]["result"]["spam"] == "limited"
    with db.connect() as conn:
        assert db.tg_groups(conn)[0]["problems"] == 1
        job = db.tg_job_get(conn, 1)
        assert job["counts"] == {"ok": 1} and job["spam"] == 1    # в полосе — «спамблок 1»
        # настройка и пересоздание про спамблок не знают — прежний ответ остаётся
        db.tg_set_check(conn, cid, "alive", "", {"user_id": 7, "username": "new"})
    info = json.loads(_c(cid)["tg_info"])
    assert info["username"] == "new" and info["spam"] == "limited"


# --- вход в антике: задача -------------------------------------------------------------

def test_antik_login_is_remembered_on_the_account(env):
    cid = _account(env, "1.2.1 Иван")
    job = _antik_job([cid])
    runner, script = _runner({"status": "ok", "state": "alive", "user_id": 7, "username": "ivan",
                              "profile": "1.2.1 Иван", "created": True, "already": False})
    runner.run_next()
    assert script.calls[0]["cmd"][1].endswith("tg_antik.py")
    item = _items(job)["1.2.1 Иван"]
    assert item["status"] == "ok" and item["result"]["created"] is True
    info = json.loads(_c(cid)["tg_info"])
    assert info["antik_profile"] == "1.2.1 Иван" and info["antik_at"]
    # следующий вход без части полей не стирает то, что уже известно
    with db.connect() as conn:
        db.tg_set_check(conn, cid, "alive", "", {"first_name": "Иван", "username": "ivan"})
    _antik_job([cid])
    runner, _ = _runner({"status": "ok", "state": "alive", "profile": "1.2.1 Иван"})
    runner.run_next()
    assert json.loads(_c(cid)["tg_info"])["first_name"] == "Иван"


def test_antik_login_failure_before_the_qr_leaves_the_account_as_it_was(env):
    cid = _account(env, "1.2.1 Иван")
    job = _antik_job([cid])
    runner, _ = _runner({"status": "error", "state": "busy", "stage": "preflight",
                         "message": "профиль в антике сейчас открыт — закройте его и повторите"})
    runner.run_next()
    item = _items(job)["1.2.1 Иван"]
    assert item["status"] == "failed" and "открыт" in item["result"]["message"]
    assert _c(cid)["check_state"] is None               # про сессию ничего нового


def test_dead_session_stops_the_antik_job(env):
    a, b = _account(env, "1.2.1 Иван"), _account(env, "1.2.2 Пётр")
    job = _antik_job([a, b])
    runner, script = _runner({"status": "error", "state": "dead", "stage": "preflight",
                              "message": "сессия отозвана"})
    runner.run_next()
    assert len(script.calls) == 1                       # второй аккаунт не трогали
    with db.connect() as conn:
        assert db.tg_job_get(conn, job)["status"] == "halted"
    assert _c(a)["check_state"] == "dead"


# --- вход в антике: скрипт ------------------------------------------------------------

def test_proxy_for_the_new_profile_is_taken_from_the_json():
    antik = _ops("tg_antik")
    assert antik.antik_proxy(GOOD) == "socks5://10.0.0.1:8000:login:secret"
    assert antik.antik_proxy({**GOOD, "proxy_attach": "http://1.2.3.4:80"}) == "http://1.2.3.4:80"


def test_login_token_is_read_from_the_qr_link():
    antik = _ops("tg_antik")
    assert antik.login_token("tg://login?token=AQID") == b"\x01\x02\x03"
    with pytest.raises(antik.ScriptError):
        antik.login_token(None)


def test_several_profiles_with_one_name_are_not_guessed():
    antik = _ops("tg_antik")

    class U:
        norm_name = staticmethod(lambda s: " ".join(s.split()).lower())

        @staticmethod
        def list_profiles(timeout=None):
            return [{"id": "a", "name": "1.2.1 Иван"}, {"id": "b", "name": "1.2.1  иван"},
                    {"id": "c", "name": "1.2.2 Пётр"}]
    with pytest.raises(antik.ScriptError) as e:
        antik.pick_profile(U, "1.2.1 Иван")
    assert e.value.extra["stage"] == "preflight"
    assert antik.pick_profile(U, "1.2.2 Пётр")["id"] == "c"
    assert antik.pick_profile(U, "1.2.3 Нет") is None


def test_script_marks_errors_before_the_qr_as_preflight(monkeypatch, capsys, tmp_path):
    antik = _ops("tg_antik")
    session = tmp_path / "1.2.1 Иван.session"
    session.write_bytes(b"S")

    async def boom(*a):
        raise _err("UndetectableError")("antik is down")
    monkeypatch.setattr(antik, "run", boom)
    monkeypatch.setattr(sys, "argv", ["tg_antik.py", "--session", str(session)])
    assert antik.main() == 1
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["stage"] == "preflight" and out["status"] == "error"


def test_telegram_styled_qr_is_decoded():
    """QR Telegram Web: круглые точки и дырка под логотип в центре."""
    cv2 = pytest.importorskip("cv2")
    import numpy as np
    qr = _ops("tg_qr")
    text = "tg://login?token=AQTESTtokenTESTtokenTESTtokenTESTtokenTESTtokenX"
    q = (cv2.QRCodeEncoder.create().encode(text) > 127).astype(np.uint8)
    ys, xs = np.where(q == 0)
    g = q[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    n, s = g.shape[0], 7
    img = np.full((n * s + 6, n * s + 6), 255, np.uint8)
    for r in range(n):
        for c in range(n):
            if g[r, c] == 0:
                cv2.circle(img, (3 + c * s + s // 2, 3 + r * s + s // 2), s // 2, 0, -1, cv2.LINE_AA)
    cv2.circle(img, (img.shape[1] // 2, img.shape[0] // 2), int(n * s * 0.12), 255, -1)
    assert qr.decode(cv2.imencode(".png", img)[1].tobytes()) == text
    assert qr.decode(cv2.imencode(".png", np.full((50, 50), 255, np.uint8))[1].tobytes()) is None


def test_site_accepts_the_antik_job(env):
    from fastapi.testclient import TestClient
    cid = _account(env, "1.2.1 Иван")
    r = TestClient(webapp.app).post("/api/tg/jobs", headers=_hdr(999),
                                    json={"kind": "antik", "client_ids": [cid]})
    assert r.status_code == 200, r.text
    assert tg_jobs.KINDS["antik"].changing


# --- вход в антике: ошибки, чужой профиль, уборка ----------------------------------------

class _Antik:
    """Подставной антик: помнит, что с профилем делали."""
    ProfileStartedError = type("ProfileStartedError", (Exception,), {})
    ProfileLockedError = type("ProfileLockedError", (Exception,), {})
    norm_name = staticmethod(lambda s: " ".join(s.split()).lower())

    def __init__(self, profiles=(), start_error=None, stop=True):
        self.profiles, self.start_error, self.stop = list(profiles), start_error, stop
        self.calls = []

    def list_profiles(self, timeout=None):
        return self.profiles

    def create_profile(self, config):
        self.calls.append(("create", config))
        return "new"

    def start_profile(self, pid, start_pages=None, reuse_started=True):
        self.calls.append(("start", pid, reuse_started))
        if self.start_error:
            raise self.start_error
        return {"debug_port": 9222}

    def cdp_endpoint(self, start):
        return "http://127.0.0.1:%s" % start["debug_port"]

    def stop_profile_verified(self, pid):
        self.calls.append(("stop", pid))
        if isinstance(self.stop, Exception):
            raise self.stop
        return self.stop

    def unlock_profile(self, pid):
        self.calls.append(("unlock", pid))


def test_open_profile_never_takes_a_browser_someone_has_open():
    antik = _ops("tg_antik")
    u = _Antik([{"id": "p1", "name": "1.2.1 Иван", "status": "Started"}])
    with pytest.raises(antik.ScriptError) as e:
        antik._open_profile(u, "1.2.1 Иван", GOOD)
    assert e.value.state == "busy" and u.calls == []           # даже не запускали
    # открыли между проверкой и запуском — антик ответил «already started»
    u = _Antik([{"id": "p1", "name": "1.2.1 Иван", "status": "Available"}])
    u.start_error = u.ProfileStartedError("already started")
    with pytest.raises(antik.ScriptError) as e:
        antik._open_profile(u, "1.2.1 Иван", GOOD)
    assert e.value.state == "busy" and u.calls == [("start", "p1", False)]


def test_open_profile_creates_a_missing_one_with_the_accounts_proxy():
    antik = _ops("tg_antik")
    u = _Antik([{"id": "p9", "name": "1.2.2 Пётр"}])
    pid, created, start = antik._open_profile(u, "1.2.1 Иван", GOOD)
    assert (pid, created, start) == ("new", True, {"debug_port": 9222})
    assert u.calls[0] == ("create", {"name": "1.2.1 Иван", "os": "Windows", "browser": "Chrome",
                                     "proxy": "socks5://10.0.0.1:8000:login:secret"})


def test_closing_the_profile_never_spoils_the_result():
    antik = _ops("tg_antik")
    assert antik._close_profile(_Antik(), "p1") == ""
    assert "закройте" in antik._close_profile(_Antik(stop=False), "p1")
    u = _Antik(stop=RuntimeError("antik is down"))
    assert "закройте" in antik._close_profile(u, "p1") and ("unlock", "p1") in u.calls


def test_browser_failures_before_the_qr_do_not_touch_the_session_state():
    """Таймаут страницы — не «нет связи с Telegram»: живой аккаунт в проблемы не уходит."""
    antik = _ops("tg_antik")
    timeout = type("TimeoutError", (Exception,), {})("page.goto: Timeout 60000ms exceeded")
    err = antik._browser_error(timeout, {"sent": False}, "secret")
    assert (err.state, err.extra["stage"]) == ("error", "preflight")
    leak = RuntimeError("Профиль создан, но в ответе нет ID: {'proxy': 'socks5://h:1:login:secret'}")
    assert "secret" not in str(antik._browser_error(leak, {"sent": False}, "secret"))
    # после отправки QR исход неизвестен — «аккаунт не тронут» писать нельзя
    err = antik._browser_error(timeout, {"sent": True}, "")
    assert (err.state, err.extra["stage"]) == ("error", "steps")


class _Page:
    class _Loc:
        first = None

        async def screenshot(self, timeout=None):
            return b"png"

    def __init__(self):
        self._Loc.first = self._Loc()

    def locator(self, sel):
        return self._Loc()


def test_telegrams_answer_to_the_qr_is_reported_as_after_the_change(monkeypatch):
    antik = _ops("tg_antik")
    monkeypatch.setattr(antik.tg_qr, "decode", lambda png: "tg://login?token=AQID")
    monkeypatch.setitem(sys.modules, "telethon", type(sys)("telethon"))
    fns = type(sys)("functions")
    fns.auth = type("auth", (), {"AcceptLoginTokenRequest": staticmethod(lambda token: token)})
    sys.modules["telethon"].functions = fns

    async def nosleep(_):
        return None
    monkeypatch.setattr(antik.asyncio, "sleep", nosleep)

    def client_raising(exc):
        async def call(request):
            raise exc
        return call
    flood = _err("FloodWaitError", seconds=30)()
    progress = {}
    with pytest.raises(antik.ScriptError) as e:
        asyncio.run(antik._accept(client_raising(flood), _Page(), 5, progress))
    assert (e.value.state, e.value.extra["stage"]) == ("flood", "steps") and progress["sent"]
    # просроченный код Telegram не принял: после всех попыток — «аккаунт не тронут»
    progress = {}
    with pytest.raises(antik.ScriptError) as e:
        asyncio.run(antik._accept(client_raising(_err("AuthTokenExpiredError")()), _Page(), 5,
                                  progress))
    assert e.value.extra["stage"] == "preflight" and progress["sent"] is False


def test_browser_timeout_still_closes_the_profile(monkeypatch, tmp_path):
    antik = _ops("tg_antik")
    session = tmp_path / "1.2.1 Иван.session"
    session.write_bytes(b"S")
    (tmp_path / "1.2.1 Иван.json").write_text(json.dumps(GOOD), encoding="utf-8")
    u = _Antik([{"id": "p1", "name": "1.2.1 Иван"}])
    monkeypatch.setitem(sys.modules, "undetectable", u)

    class Me:
        id, username, first_name, last_name, premium = 7, "ivan", "Иван", None, False

    async def nothing(*a, **k):
        return Me()

    async def slow(*a, **k):
        await asyncio.sleep(5)
    monkeypatch.setattr(antik.tg_common, "make_client", lambda *a, **k: object())
    monkeypatch.setattr(antik.tg_common, "connect", nothing)
    monkeypatch.setattr(antik.tg_common, "authorized_me", nothing)
    monkeypatch.setattr(antik.tg_common, "disconnect", nothing)
    monkeypatch.setattr(antik, "_browse", slow)
    monkeypatch.setattr(antik, "BROWSER_BUDGET", 0.05)
    with pytest.raises(antik.ScriptError) as e:
        asyncio.run(antik.run(session, None, 5))
    assert (e.value.state, e.value.extra["stage"]) == ("error", "preflight")
    assert ("stop", "p1") in u.calls and ("unlock", "p1") in u.calls


def test_unanswered_spambot_keeps_the_known_spamblock(env):
    cid = _account(env, "1.2.1 Иван")
    with db.connect() as conn:
        db.tg_set_check(conn, cid, "alive", "", {"spam": "limited", "spam_until": "12 Jan 2027"})
    _check_job([cid])
    runner, _ = _runner({"status": "ok", "state": "alive", "user_id": 7, "spam": "unknown",
                         "spam_text": "SpamBot: не ответил"})
    runner.run_next()
    assert json.loads(_c(cid)["tg_info"])["spam"] == "limited"
    with db.connect() as conn:
        assert db.tg_job_items(conn, 1)[0]["result"]["spam"] == "unknown"


def test_dark_theme_qr_is_decoded_too():
    cv2 = pytest.importorskip("cv2")
    import numpy as np
    qr = _ops("tg_qr")
    text = "tg://login?token=AQdark"
    q = cv2.QRCodeEncoder.create().encode(text)
    big = cv2.resize(q, None, fx=6, fy=6, interpolation=cv2.INTER_NEAREST)
    assert qr.decode(cv2.imencode(".png", 255 - big)[1].tobytes()) == text
