"""Спамблок в проверке сессий и вход в Telegram Web в профиле антика.

Telegram, антик и браузер здесь не участвуют: клиент Telegram — подставной,
скрипт задачи — функция, отвечающая как скрипт.
"""

import asyncio
import json
import sys
from pathlib import Path

import pytest

from core import db
from tg import tg_jobs
from panel import webapp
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


def test_antik_outcome_is_visible_without_opening_the_job(env):
    """С прода: «непонятно, был ли вход» — неудача видна у аккаунта, итог задачи на
    один аккаунт — в полосе."""
    cid = _account(env, "1.2.1 Иван")
    with db.connect() as conn:
        db.tg_set_check(conn, cid, "alive", "", {"user_id": 7, "first_name": "Иван"})
    job = _antik_job([cid])
    runner, _ = _runner({"status": "error", "state": "error", "stage": "steps",
                         "message": "QR подтверждён, но Telegram Web не открыл чаты"})
    runner.run_next()
    c = _c(cid)
    info = json.loads(c["tg_info"])
    assert c["check_state"] == "alive" and info["first_name"] == "Иван"     # сессию не трогали
    assert "не открыл чаты" in info["antik_fail"]["message"] and not info["antik_fail"]["untouched"]
    with db.connect() as conn:
        one = db.tg_job_get(conn, job)["single"]
    assert one["name"] == "1.2.1 Иван" and one["status"] == "failed"
    assert one["result"]["stage"] == "steps" and "чаты" in one["result"]["message"]
    from fastapi.testclient import TestClient
    r = TestClient(webapp.app).get("/api/tg/jobs", headers=_hdr(999))
    assert r.json()["items"][0]["single"]["name"] == "1.2.1 Иван"
    # удачный вход стирает запись о неудаче
    _antik_job([cid])
    runner, _ = _runner({"status": "ok", "state": "alive", "profile": "1.2.1 Иван"})
    runner.run_next()
    info = json.loads(_c(cid)["tg_info"])
    assert info.get("antik_fail") is None and info["antik_at"]     # одной записью с успехом
    with db.connect() as conn:
        two = _antik_job([cid, _account(env, "1.2.2 Пётр")])
        assert "single" not in db.tg_job_get(conn, two)


def test_any_failed_antik_attempt_replaces_the_old_success(env, monkeypatch):
    """Неудача мимо скрипта (аккаунт занят, сбой, обрыв) тоже видна у аккаунта —
    иначе в списке висело бы старое «вошёл»."""
    cid = _account(env, "1.2.1 Иван")
    _antik_job([cid])
    runner, _ = _runner({"status": "ok", "state": "alive", "profile": "1.2.1 Иван"})
    runner.run_next()
    with db.connect() as conn:
        db.tg_set_check(conn, cid, "alive", "", {"username": None, "first_name": "Иван"})
    assert json.loads(_c(cid)["tg_info"])["antik_at"]
    # замок сессии занят — до Telegram не дошли
    job = _antik_job([cid])
    runner, _ = _runner({"status": "ok", "state": "alive"})
    monkeypatch.setattr(runner, "_run_item", lambda *a, **k: (
        "failed", {"state": "busy", "message": "аккаунт занят другим запросом"}, False))
    runner.run_next()
    info = json.loads(_c(cid)["tg_info"])
    assert info["antik_fail"]["untouched"] and "занят" in info["antik_fail"]["message"]
    assert "username" in info and info["username"] is None     # чужие None не стираем
    assert _items(job)["1.2.1 Иван"]["result"]["stage"] == "preflight"
    # обрыв посреди входа — исход неизвестен
    job = _antik_job([cid])
    with db.connect() as conn:
        db.tg_job_start(conn, job)
        db.tg_job_item_start(conn, db.tg_job_items(conn, job)[0]["id"])
        db.tg_jobs_recover(conn)
    f = json.loads(_c(cid)["tg_info"])["antik_fail"]
    assert not f["untouched"] and "оборвался" in f["message"]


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


# Матрицы QR с тестовыми токенами (1 — тёмный модуль), снятые эталонным кодировщиком.
# Картинку рисуем сами: без OpenCV и NumPy, как и само чтение (ops/tg_qr.py).
_QR_LIGHT_TEXT = "tg://login?token=AQTESTtokenTESTtokenTESTtokenTESTtokenTESTtokenX"
_QR_LIGHT = (
    "111111101001110000100010001111111",
    "100000100110010001110110001000001",
    "101110100010110100001110001011101",
    "101110100000110001011000101011101",
    "101110100101011111110110001011101",
    "100000100010111001000001001000001",
    "111111101010101010101010101111111",
    "000000001011010100010001100000000",
    "110110100111001101011101101000001",
    "000001010100111001110011000111000",
    "011111110011011110001111010000001",
    "110100001111101001101000001110111",
    "010000100101100111010100111101000",
    "010010011100011010010011000101010",
    "010000100001111110011010101000110",
    "101010011111000000111000011001100",
    "111001110010010111000111011111000",
    "000010000111110001101000000110011",
    "110010100111000111010101111000011",
    "010000001100111110010000001111100",
    "100110111010111010010000000100000",
    "110010010100010100000000011111100",
    "101000101110101110101111001100011",
    "101110001100000001001010110110100",
    "110011110000011111010001111111001",
    "000000001100101110010101100010000",
    "111111100010001100010000101011100",
    "100000100110111110110001100011111",
    "101110101001100000011011111111001",
    "101110101011000101011110110100000",
    "101110100110111101010010101011001",
    "100000101101010110110010101110111",
    "111111101001010011010001110001000",
)
_QR_DARK_TEXT = "tg://login?token=AQdark"
_QR_DARK = (
    "1111111010101001101111111",
    "1000001001111010101000001",
    "1011101011100110001011101",
    "1011101011101010101011101",
    "1011101010011001001011101",
    "1000001000110100101000001",
    "1111111010101010101111111",
    "0000000000101001100000000",
    "1111001010111011110011101",
    "0100100010101000100101110",
    "1100011101111000101110110",
    "1011110011100100001110111",
    "1100111001101111001011111",
    "0000110111011011101111111",
    "0101111110110100011011010",
    "1010010000110010010101001",
    "1100111011101101111110100",
    "0000000010100110100011011",
    "1111111001100100101010111",
    "1000001001010011100011001",
    "1011101001000010111110010",
    "1011101010000100111010111",
    "1011101011000111101110010",
    "1000001010011110010011100",
    "1111111010111000001111111",
)


def _png(rows: list[list[int]]) -> bytes:
    """Серое 8-битное PNG из строк яркостей 0..255."""
    import struct, zlib
    h, w = len(rows), len(rows[0])
    raw = b"".join(b"\x00" + bytes(r) for r in rows)

    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _qr_picture(matrix, cell=7, pad=6, dots=True, logo=0.0, invert=False) -> bytes:
    """QR как у Telegram Web: круглые точки, дырка под логотип в центре."""
    n = len(matrix)
    size = n * cell + 2 * pad
    mid, hole = size / 2, n * cell * logo
    img = []
    for y in range(size):
        row = []
        for x in range(size):
            c, r = (x - pad) // cell, (y - pad) // cell
            on = 0 <= r < n and 0 <= c < n and matrix[r][c] == "1"
            if on and dots:
                cx, cy = pad + c * cell + cell / 2, pad + r * cell + cell / 2
                on = (x + .5 - cx) ** 2 + (y + .5 - cy) ** 2 <= (cell / 2) ** 2
            if hole and (x - mid) ** 2 + (y - mid) ** 2 <= hole ** 2:
                on = False
            v = 0 if on else 255
            row.append(255 - v if invert else v)
        img.append(row)
    return _png(img)


def test_telegram_styled_qr_is_decoded():
    """QR Telegram Web: круглые точки и дырка под логотип в центре."""
    qr = _ops("tg_qr")
    assert qr.decode(_qr_picture(_QR_LIGHT, logo=0.12)) == _QR_LIGHT_TEXT
    assert qr.decode(_png([[255] * 50 for _ in range(50)])) is None
    assert qr.decode(b"not a png") is None


def _png_rgba(gray: list[list[int]]) -> bytes:
    """Цветное PNG с прозрачностью, строки сжаты всеми фильтрами по кругу (0–4) —
    так снимки отдаёт Chromium."""
    import struct, zlib
    h, w = len(gray), len(gray[0])
    out, prev = bytearray(), bytearray(w * 4)
    for y, row in enumerate(gray):
        line = bytearray()
        for v in row:
            line += bytes((v, max(v - 10, 0), min(v + 5, 255), 255))
        f = y % 5
        enc = bytearray()
        for x, b in enumerate(line):
            a = line[x - 4] if x >= 4 else 0
            up, c = prev[x], (prev[x - 4] if x >= 4 else 0)
            if f == 1:
                b -= a
            elif f == 2:
                b -= up
            elif f == 3:
                b -= (a + up) >> 1
            elif f == 4:
                p = a + up - c
                pa, pb, pc = abs(p - a), abs(p - up), abs(p - c)
                b -= a if pa <= pb and pa <= pc else (up if pb <= pc else c)
            enc.append(b & 255)
        out += bytes((f,)) + enc
        prev = line

    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(out))) + chunk(b"IEND", b""))


def test_color_screenshot_with_every_row_filter_is_read():
    import struct, zlib
    qr = _ops("tg_qr")
    png = _qr_picture(_QR_LIGHT, cell=5, logo=0.1)
    raw = zlib.decompress(png[png.index(b"IDAT") + 4:png.index(b"IEND") - 8])
    w = struct.unpack(">I", png[16:20])[0]
    gray = [list(raw[i + 1:i + 1 + w]) for i in range(0, len(raw), w + 1)]
    assert qr.decode(_png_rgba(gray)) == _QR_LIGHT_TEXT
    assert qr.png_gray(_png_rgba(gray))[2][: w] == [min(max((v * 299 + max(v - 10, 0) * 587
                                                             + min(v + 5, 255) * 114) // 1000, 0), 255)
                                                     for v in gray[0]]


def test_qr_text_with_a_long_eci_header():
    qr = _ops("tg_qr")
    # ECI 900 (16-битная форма 10xxxxxx xxxxxxxx), затем байты «ok», конец
    bits = "0111" + "10" + f"{900:014b}" + "0100" + f"{2:08b}" + f"{ord('o'):08b}" + f"{ord('k'):08b}" + "0000"
    bits += "0" * (-len(bits) % 8)
    data = [int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)]
    assert qr._text(data, 4) == "ok"


def test_qr_reader_needs_no_numpy():
    """С прода: NumPy на VPS не грузится («built with baseline optimizations») —
    чтение QR не должно от него зависеть."""
    import ast
    src = (Path(__file__).resolve().parent.parent / "ops" / "tg_qr.py").read_text(encoding="utf-8")
    names = {a.name.split(".")[0] for n in ast.walk(ast.parse(src))
             if isinstance(n, (ast.Import, ast.ImportFrom)) for a in getattr(n, "names", [])}
    mods = {n.module.split(".")[0] for n in ast.walk(ast.parse(src))
            if isinstance(n, ast.ImportFrom) and n.module}
    assert not ({"cv2", "numpy", "PIL"} & (names | mods))


def test_reed_solomon_fixes_up_to_half_of_its_spare_bytes():
    import random
    qr = _ops("tg_qr")
    rnd = random.Random(7)
    for _ in range(200):
        nsym, k = rnd.choice([7, 10, 16, 22, 26, 28]), rnd.randint(5, 60)
        data = [rnd.randrange(256) for _ in range(k)]
        cw = qr.rs_encode(data, nsym)
        for p in rnd.sample(range(len(cw)), rnd.randint(0, nsym // 2)):
            cw[p] ^= rnd.randint(1, 255)
        assert qr.rs_correct(cw, nsym)[:k] == data
    cw = qr.rs_encode([1, 2, 3, 4, 5], 4)
    for p in range(3):
        cw[p] ^= 0x55
    assert qr.rs_correct(cw, 4) != qr.rs_encode([1, 2, 3, 4, 5], 4)    # больше, чем можно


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
    remember_browser = staticmethod(lambda *a: None)
    lost_browser = staticmethod(lambda pid: False)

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

    def release_lock(self, pid):
        self.calls.append(("release", pid))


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
    assert "закройте" in antik._close_profile(u, "p1") and ("release", "p1") in u.calls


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


class _Web:
    """Telegram Web по сценарию: какие экраны видны, что ввели."""

    def __init__(self, shown, user="7"):
        self.shown, self.user, self.typed = set(shown), user, []
        self.on_enter = None
        page = self

        class Loc:
            def __init__(self, sel):
                self.sel, self.first = sel, self

            async def is_visible(self):
                if ".error" in self.sel:
                    return ".error" in page.shown
                return any(k in self.sel for k in page.shown)

            async def fill(self, text):
                page.typed.append(text)

            async def screenshot(self, timeout=None):
                return b"png"
        self.Loc = Loc

        class Keys:
            async def press(self, key):
                if page.on_enter:
                    page.on_enter(page)
        self.keyboard = Keys()

    def locator(self, sel):
        return self.Loc(sel)

    async def goto(self, *a, **k):
        return None

    async def evaluate(self, js):
        return self.user


class _Me:
    id = 7


def _fast(monkeypatch, antik):
    monkeypatch.setattr(antik, "DONE_WAIT", 0.3)
    real = asyncio.sleep

    async def short(t):
        await real(min(t, 0.01))
    monkeypatch.setattr(antik.asyncio, "sleep", short)


def test_old_qr_on_the_page_is_not_taken_for_the_answer(monkeypatch):
    """С прода: сразу после подтверждения старый QR ещё виден — это не «чаты не
    открылись», ждём следующий экран."""
    antik = _ops("tg_antik")
    _fast(monkeypatch, antik)
    page = _Web({"qrCanvas"})

    async def later():
        await asyncio.sleep(0)
        page.shown = {"chatlist"}

    async def go():
        t = asyncio.ensure_future(later())
        r = await antik._after_accept(page, _Me(), "")
        await t
        return r
    assert asyncio.run(go()) is False


def test_two_fa_password_is_entered_and_old_field_is_not_an_answer(monkeypatch):
    antik = _ops("tg_antik")
    _fast(monkeypatch, antik)
    page = _Web({"password"})

    def accepted(p):
        p.shown = {"chatlist"}
    page.on_enter = accepted
    assert asyncio.run(antik._after_accept(page, _Me(), "pw")) is False
    assert page.typed == ["pw"]
    # неверный пароль — поле так и осталось
    page = _Web({"password"})
    with pytest.raises(antik.ScriptError) as e:
        asyncio.run(antik._after_accept(page, _Me(), "bad"))
    assert e.value.state == "need_2fa"
    # tweb пометил поле ошибкой — не ждём минуту
    monkeypatch.setattr(antik, "DONE_WAIT", 30)
    page = _Web({"password"})

    def wrong(p):
        p.shown = {"password", ".error"}
    page.on_enter = wrong
    with pytest.raises(antik.ScriptError) as e:
        asyncio.run(asyncio.wait_for(antik._after_accept(page, _Me(), "bad"), 5))
    assert e.value.state == "need_2fa"
    # пароля в JSON нет
    with pytest.raises(antik.ScriptError) as e:
        asyncio.run(antik._after_accept(_Web({"password"}), _Me(), ""))
    assert e.value.state == "need_2fa" and e.value.extra["stage"] == "steps"


def test_login_left_at_the_password_step_is_finished(monkeypatch):
    """С прода: прошлый запуск подтвердил QR, Telegram Web ждёт пароль 2FA —
    следующий запуск вводит его, а не пишет «не показал QR»."""
    antik = _ops("tg_antik")
    _fast(monkeypatch, antik)
    monkeypatch.setattr(antik, "PAGE_WAIT", 0.3)
    page = _Web({"password"})

    def accepted(p):
        p.shown = {"chatlist"}
    page.on_enter = accepted
    progress = {}
    assert asyncio.run(antik._web(page, None, _Me(), "pw", 5, progress)) is False
    assert page.typed == ["pw"] and progress["resumed"] and not progress.get("sent")
    # чей это вход — Telegram Web не назвал: не засчитываем
    page = _Web({"password"}, user=None)
    page.on_enter = accepted
    with pytest.raises(antik.ScriptError) as e:
        asyncio.run(antik._web(page, None, _Me(), "pw", 5, {}))
    assert e.value.extra["stage"] == "steps"
    # сбой браузера при доводке — не «QR отправлен»
    err = antik._browser_error(RuntimeError("boom"), {"resumed": True}, "")
    assert "прошлого входа" in str(err) and err.extra["stage"] == "steps"


def test_someone_else_in_web_after_login_is_an_error(monkeypatch):
    antik = _ops("tg_antik")
    _fast(monkeypatch, antik)
    with pytest.raises(antik.ScriptError) as e:
        asyncio.run(antik._after_accept(_Web({"chatlist"}, user="99"), _Me(), ""))
    assert e.value.extra["stage"] == "steps"


def test_browser_timeout_still_closes_the_profile(monkeypatch, tmp_path):
    antik = _ops("tg_antik")
    session = tmp_path / "1.2.1 Иван.session"
    session.write_bytes(b"S")
    (tmp_path / "1.2.1 Иван.json").write_text(json.dumps(GOOD), encoding="utf-8")
    u = _Antik([{"id": "p1", "name": "1.2.1 Иван"}])
    monkeypatch.setattr("core.undetectable", u)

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
    assert ("stop", "p1") in u.calls and ("release", "p1") in u.calls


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
    qr = _ops("tg_qr")
    assert qr.decode(_qr_picture(_QR_DARK, cell=6, dots=False, invert=True)) == _QR_DARK_TEXT
    assert qr.decode(_qr_picture(_QR_LIGHT, logo=0.12, invert=True)) == _QR_LIGHT_TEXT
