"""Создание сессии Telegram входом по номеру: скрипт ops/tg_create.py, модуль tg_login,
который ведёт его между запросами страницы, и сами запросы сайта.

Проверяется главное: секреты идут только по проводу, JSON появляется раньше сессии,
в хранилище аккаунтов ничего не попадает до успешного входа, а вошедшая сессия не
пропадает, что бы ни случилось после. Telegram не участвует.
"""

import asyncio
import importlib.util
import json
import random
import sqlite3
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from service import bot
from core import db
from tg import tg_code, tg_config, tg_login, tg_store
from panel import webapp, webauth

TOKEN = "123456:TEST_TOKEN_abcDEF"
NAME = "1.2.1 Иван"
PROXY = "10.0.0.1:8000:login:secret"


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


def _session(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE IF NOT EXISTS sessions (dc_id INTEGER, auth_key BLOB)")
    conn.execute("INSERT INTO sessions VALUES (2, ?)", (b"KEY",))
    conn.commit()
    conn.close()


# --- скрипт: подставной аккаунт ------------------------------------------------------

class _Me:
    id, username, first_name, last_name, premium, phone = 7, "ivan", "Иван", None, False, "7900"


class Acc:
    """Telegram глазами скрипта. `code` — верный код, `password` — пароль 2FA аккаунта
    (None — его нет), `fail` — что бросить из какого вызова."""

    def __init__(self, path: Path, code="12345", password=None, via="SentCodeTypeSms", fail=None):
        self.path, self.code, self.password, self.via = path, code, password, via
        self.fail = dict(fail or {})
        self.log = []
        self.signed = False

    def hit(self, name, *args):
        self.log.append((name, *args))
        exc = self.fail.get(name)
        if isinstance(exc, list):
            exc = exc.pop(0) if exc else None
        if exc:
            raise exc

    def names(self):
        return [c[0] for c in self.log]

    async def connect(self):
        self.hit("connect")
        _session(self.path)

    async def send_code(self, phone):
        self.hit("send_code", phone)
        return self.via

    async def sign_in(self, phone, code):
        self.hit("sign_in", phone, code)
        if code != self.code:
            raise _err("PhoneCodeInvalidError")()
        if self.password is not None:
            raise _err("SessionPasswordNeededError")()
        self.signed = True

    async def sign_in_password(self, password):
        self.hit("sign_in_password", password)
        if password != self.password:
            raise _err("PasswordHashInvalidError")()
        self.signed = True

    async def me(self):
        self.hit("me")
        return _Me()

    async def log_out(self):
        self.log.append(("log_out",))
        return True

    async def close(self): self.log.append(("close",))


@pytest.fixture
def mod(monkeypatch):
    return _ops("tg_create")


def run(mod, monkeypatch, tmp_path, replies, password="", pool=None, **kw):
    """Прогон create(): replies — что «человек» отвечает на запросы скрипта по очереди
    (None — молчит). Вернёт (ответ, аккаунт, запросы скрипта, папка)."""
    folder = tmp_path / "work"
    task = {"phone": "79001234567", "proxy": PROXY, "name": NAME, "dir": folder,
            "password": password, "pool": pool}
    acc = Acc(folder / (NAME + ".session"), **kw)
    monkeypatch.setattr(mod, "open_account", lambda session, cfg, timeout: acc)
    acc.cfg_at_code = None
    prompts, queue = [], list(replies)

    async def ask(prompt):
        prompts.append(prompt)
        if acc.cfg_at_code is None:
            acc.cfg_at_code = json.loads((folder / (NAME + ".json")).read_text("utf-8"))
        return queue.pop(0) if queue else None

    async def sleep(_seconds):
        return None

    answer = asyncio.run(mod.create(task, ask, 5, sleep=sleep, rng=random.Random(2)))
    return answer, acc, prompts, folder


def _json(folder):
    return json.loads((folder / (NAME + ".json")).read_text("utf-8"))


def _empty(folder):
    return not any(folder.iterdir())


def test_login_by_code_produces_a_session_and_its_json(mod, monkeypatch, tmp_path):
    answer, acc, prompts, folder = run(mod, monkeypatch, tmp_path, [{"code": "12345"}])
    assert answer["status"] == "ok" and answer["user_id"] == 7 and answer["has_password"] is False
    assert "phone" not in answer
    assert prompts == [{"status": "need_code", "via": "по SMS", "attempts": 3}]
    raw = _json(folder)
    assert tg_config.problems(raw) == []
    assert raw["phone"] == "79001234567" and raw["proxy_attach"] == PROXY and raw["twoFA"] == ""
    assert raw["app_id"] == 2040 and raw["system_lang_pack"].lower().startswith(raw["lang_pack"])
    assert tg_store.session_key_ok(folder / (NAME + ".session"))
    assert (folder / mod.MARK).exists()
    assert ("sign_in", "+79001234567", "12345") in acc.log
    assert acc.names().count("me") == 2 and acc.names()[-1] == "close"


def test_json_is_on_disk_before_the_code_is_even_requested(mod, monkeypatch, tmp_path):
    """Исходный модуль писал JSON после входа и паузы: остановка оставляла сессию без него."""
    answer, acc, prompts, folder = run(mod, monkeypatch, tmp_path, [{"code": "12345"}])
    assert acc.cfg_at_code["device"] == _json(folder)["device"]
    assert acc.cfg_at_code["proxy_attach"] == PROXY


def test_code_typed_with_spaces_or_a_dash_is_still_the_code(mod, monkeypatch, tmp_path):
    answer, acc, prompts, folder = run(mod, monkeypatch, tmp_path, [{"code": " 12-345 "}])
    assert answer["status"] == "ok"


def test_wrong_code_can_be_retyped(mod, monkeypatch, tmp_path):
    answer, acc, prompts, folder = run(
        mod, monkeypatch, tmp_path, [{"code": "00000"}, {"code": "abc"}, {"code": "12345"}])
    assert answer["status"] == "ok"
    assert [(p.get("attempts"), p.get("error", "")[:8]) for p in prompts] == [
        (3, ""), (2, "неверный"), (2, "код — эт")]        # мусор попытку не тратит
    assert acc.names().count("sign_in") == 2


def test_three_wrong_codes_end_the_login_and_leave_nothing(mod, monkeypatch, tmp_path):
    answer, acc, prompts, folder = run(
        mod, monkeypatch, tmp_path, [{"code": "00000"}, {"code": "11111"}, {"code": "22222"}])
    assert answer["status"] == "error" and "неверно" in answer["message"]
    assert _empty(folder) and "kept" not in answer


def test_expired_code_ends_the_login(mod, monkeypatch, tmp_path):
    answer, acc, prompts, folder = run(mod, monkeypatch, tmp_path, [{"code": "12345"}],
                                       fail={"sign_in": _err("PhoneCodeExpiredError")()})
    assert answer["status"] == "error" and "устарел" in answer["message"] and _empty(folder)


def test_password_given_for_an_account_without_2fa_is_not_written_down(mod, monkeypatch, tmp_path):
    answer, acc, prompts, folder = run(mod, monkeypatch, tmp_path, [{"code": "12345"}],
                                       password="-starts-with-dash")
    assert answer["status"] == "ok" and _json(folder)["twoFA"] == ""
    assert "sign_in_password" not in acc.names()


def test_2fa_account_signs_in_with_the_password_from_the_form(mod, monkeypatch, tmp_path):
    folder = tmp_path / "work"
    task = {"phone": "79001234567", "proxy": PROXY, "name": NAME, "dir": folder,
            "password": "-starts-with-dash"}
    acc = Acc(folder / (NAME + ".session"), password="-starts-with-dash")
    monkeypatch.setattr(mod, "open_account", lambda *a: acc)
    prompts = []

    async def ask(prompt):
        prompts.append(prompt)
        return {"code": "12345"}

    async def sleep(_s):
        return None

    answer = asyncio.run(mod.create(task, ask, 5, sleep=sleep, rng=random.Random(2)))
    assert answer["status"] == "ok" and answer["has_password"] is True
    assert [p["status"] for p in prompts] == ["need_code"]      # пароль не переспрашивали
    assert _json(folder)["twoFA"] == "-starts-with-dash"


def _with_2fa(mod, monkeypatch, tmp_path, replies, given=""):
    folder = tmp_path / "work"
    task = {"phone": "79001234567", "proxy": PROXY, "name": NAME, "dir": folder, "password": given}
    acc = Acc(folder / (NAME + ".session"), password="real-pass")
    monkeypatch.setattr(mod, "open_account", lambda *a: acc)
    prompts, queue = [], list(replies)

    async def ask(prompt):
        prompts.append(prompt)
        return queue.pop(0) if queue else None

    async def sleep(_s):
        return None

    answer = asyncio.run(mod.create(task, ask, 5, sleep=sleep, rng=random.Random(2)))
    return answer, acc, prompts, folder


def test_2fa_password_is_asked_when_it_was_not_given(mod, monkeypatch, tmp_path):
    answer, acc, prompts, folder = _with_2fa(
        mod, monkeypatch, tmp_path, [{"code": "12345"}, {"password": "real-pass"}])
    assert answer["status"] == "ok" and [p["status"] for p in prompts] == ["need_code", "need_password"]
    assert _json(folder)["twoFA"] == "real-pass"
    assert acc.names().count("sign_in") == 1          # второй код не тратился


def test_wrong_2fa_password_is_asked_again_and_the_right_one_is_saved(mod, monkeypatch, tmp_path):
    answer, acc, prompts, folder = _with_2fa(
        mod, monkeypatch, tmp_path,
        [{"code": "12345"}, {"password": ""}, {"password": "real-pass"}], given="wrong-pass")
    assert answer["status"] == "ok" and _json(folder)["twoFA"] == "real-pass"
    assert [(p["status"], p.get("attempts")) for p in prompts] == [
        ("need_code", 3), ("need_password", 2), ("need_password", 2)]
    assert "не подошёл" in prompts[1]["error"]


def test_three_wrong_2fa_passwords_end_the_login(mod, monkeypatch, tmp_path):
    answer, acc, prompts, folder = _with_2fa(
        mod, monkeypatch, tmp_path,
        [{"code": "12345"}, {"password": "a"}, {"password": "b"}, {"password": "c"}])
    assert answer["status"] == "error" and "не подошёл" in answer["message"] and _empty(folder)


@pytest.mark.parametrize("replies", [[{"cancel": True}], []])
def test_cancel_or_silence_ends_the_login_and_leaves_nothing(mod, monkeypatch, tmp_path, replies):
    answer, acc, prompts, folder = run(mod, monkeypatch, tmp_path, replies)
    assert answer["status"] == "error" and answer["state"] == "cancelled"
    assert "sign_in" not in acc.names() and _empty(folder)


def test_flood_on_the_code_request_is_reported_and_nothing_is_left(mod, monkeypatch, tmp_path):
    answer, acc, prompts, folder = run(mod, monkeypatch, tmp_path, [],
                                       fail={"send_code": _err("FloodWaitError", seconds=600)()})
    assert answer["state"] == "flood" and answer["wait"] == 600 and not prompts and _empty(folder)


def test_telegram_demanding_an_email_is_explained(mod, monkeypatch, tmp_path):
    answer, acc, prompts, folder = run(mod, monkeypatch, tmp_path, [],
                                       via="SentCodeTypeSetUpEmailRequired")
    assert answer["status"] == "error" and "почту" in answer["message"] and not prompts


def test_session_dropped_right_after_login_is_not_handed_over(mod, monkeypatch, tmp_path):
    answer, acc, prompts, folder = run(mod, monkeypatch, tmp_path, [{"code": "12345"}],
                                       fail={"me": [None, _err("AuthKeyUnregisteredError")()]})
    assert answer["status"] == "error" and "сбросил" in answer["message"] and _empty(folder)


def test_connection_lost_after_login_keeps_the_files(mod, monkeypatch, tmp_path):
    """Сессия вошла в аккаунт — удалить её файл значило бы оставить вход без файла."""
    answer, acc, prompts, folder = run(mod, monkeypatch, tmp_path, [{"code": "12345"}],
                                       fail={"me": [None, ConnectionError("reset")]})
    assert answer["status"] == "error" and answer["state"] == "network" and answer["kept"] is True
    assert (folder / mod.MARK).exists() and tg_store.session_key_ok(folder / (NAME + ".session"))
    assert _json(folder)["phone"] == "79001234567"


def test_no_answer_to_the_sign_in_is_not_taken_for_a_failure(mod, monkeypatch, tmp_path):
    answer, acc, prompts, folder = run(mod, monkeypatch, tmp_path, [{"code": "12345"}],
                                       fail={"sign_in": asyncio.TimeoutError()})
    assert answer["kept"] is True and "неизвестно" in answer["message"]
    assert (folder / mod.MARK).exists() and (folder / (NAME + ".session")).exists()


def test_other_failure_after_login_logs_the_new_session_out(mod, monkeypatch, tmp_path):
    answer, acc, prompts, folder = run(mod, monkeypatch, tmp_path, [{"code": "12345"}],
                                       fail={"me": RuntimeError("что-то сломалось")})
    assert answer["status"] == "error" and "log_out" in acc.names() and "kept" not in answer


@pytest.mark.parametrize("change, said", [
    ({"phone": "12345"}, "номер телефона"),
    ({"proxy": ""}, "прокси"),
    ({"proxy": "10.0.0.1:99999"}, "прокси"),
    ({"name": "1.2.1 Иван/../x"}, "недопустимые"),
    ({"dir": ""}, "рабочей папки"),
    ({"password": 123}, "строкой"),
])
def test_bad_task_is_refused_before_telegram_is_touched(mod, change, said):
    task = {"phone": "+79001234567", "proxy": PROXY, "name": NAME, "dir": "C:/x", **change}
    with pytest.raises(mod.ScriptError, match=said):
        mod.read_task(json.dumps(task))


def test_task_keeps_a_password_that_starts_with_a_dash(mod):
    """Исходный модуль получал пароль аргументом и принимал «-пароль» за ключ запуска."""
    task = mod.read_task(json.dumps({"phone": "+7 900 123-45-67", "proxy": PROXY, "name": NAME,
                                     "dir": "C:/x", "password": "-p /? --help"}))
    assert task["password"] == "-p /? --help" and task["phone"] == "79001234567"


def test_task_carries_the_timeout_and_the_device_list_set_on_the_site(mod):
    base = {"phone": "+7 900 123-45-67", "proxy": PROXY, "name": NAME, "dir": "C:/x"}
    task = mod.read_task(json.dumps(base))
    assert task["timeout"] == mod.tg_common.CONNECT_TIMEOUT and task["pool"] is None
    task = mod.read_task(json.dumps({**base, "timeout": 90, "pool": "C:/data/tg-devices.json"}))
    assert task["timeout"] == 90.0 and task["pool"] == "C:/data/tg-devices.json"
    for bad in (0, 100000, "45", True):
        with pytest.raises(mod.ScriptError, match="таймаут"):
            mod.read_task(json.dumps({**base, "timeout": bad}))
    with pytest.raises(mod.ScriptError, match="списку устройств"):
        mod.read_task(json.dumps({**base, "pool": 5}))


def _pool(tmp_path, **change):
    path = tmp_path / "pool.json"
    path.write_text(json.dumps({"device": ["MY-PC"], "app_version": ["9.9 x64"],
                                "sdk": ["Windows 11 x64"], "lang_pack": ["en"],
                                "system_lang_pack": ["en-US"], **change}), encoding="utf-8")
    return path


def test_device_of_a_new_session_comes_from_the_list_given_in_the_task(mod, monkeypatch, tmp_path):
    answer, acc, prompts, folder = run(mod, monkeypatch, tmp_path, [{"code": "12345"}],
                                       pool=str(_pool(tmp_path)))
    raw = _json(folder)
    assert answer["status"] == "ok"
    assert raw["device"] == "MY-PC" and raw["app_version"] == "9.9 x64"


def test_broken_device_list_stops_the_login_before_telegram(mod, monkeypatch, tmp_path):
    bad = tmp_path / "pool.json"
    bad.write_text("{", encoding="utf-8")
    with pytest.raises(Exception) as caught:
        run(mod, monkeypatch, tmp_path, [{"code": "12345"}], pool=str(bad))
    assert "устройств" in str(caught.value)
    assert not (tmp_path / "work" / (NAME + ".session")).exists()


def test_script_answers_one_json_line_even_when_it_fails_at_once():
    script = Path(__file__).resolve().parent.parent / "ops" / "tg_create.py"
    p = subprocess.run([sys.executable, str(script)], input=b'{"phone": "abc"}\n',
                       capture_output=True, timeout=60)
    out = json.loads(p.stdout.decode().strip().splitlines()[-1])
    assert p.returncode == 1 and out["status"] == "error" and out["state"] == "config"


def test_real_telethon_has_everything_the_script_calls():
    telethon = pytest.importorskip("telethon")
    module = _ops("tg_create")
    from telethon.tl.types import auth
    assert all(hasattr(auth, name) for name in [*module.VIA, "SentCodeTypeSetUpEmailRequired"])
    from telethon import errors
    for name in ("SessionPasswordNeededError", "PhoneCodeInvalidError", "PhoneCodeExpiredError",
                 "PasswordHashInvalidError"):
        assert hasattr(errors, name)
    assert callable(telethon.TelegramClient.send_code_request)


# --- tg_login и сайт: настоящий процесс, подставной скрипт ---------------------------

STUB = textwrap.dedent('''
    import json, pathlib, sqlite3, sys, time
    task = json.loads(sys.stdin.buffer.readline())
    folder, name = pathlib.Path(task["dir"]), task["name"]
    def out(d):
        print(json.dumps(d), flush=True)
    def files(password=""):
        conn = sqlite3.connect(folder / (name + ".session"))
        conn.execute("CREATE TABLE sessions (dc_id INTEGER, auth_key BLOB)")
        conn.execute("INSERT INTO sessions VALUES (2, ?)", (b"KEY",))
        conn.commit(); conn.close()
        cfg = {"app_id": 2040, "app_hash": "h", "device": "PC", "app_version": "7.0 x64",
               "sdk": "Windows 10 x64", "lang_pack": "ru", "system_lang_pack": "ru-RU",
               "phone": task["phone"], "twoFA": password, "proxy_attach": task["proxy"]}
        (folder / (name + ".json")).write_text(json.dumps(cfg), encoding="utf-8")
        (folder / "authorized").write_text("")
    (folder / "task.seen").write_text(json.dumps(sorted(task)), encoding="utf-8")
    if task["phone"].endswith("000"):
        out({"status": "error", "state": "flood", "wait": 60, "message": "Telegram просит подождать 60 с"})
        sys.exit(1)
    out({"status": "need_code", "via": "по SMS", "attempts": 3})
    tries, password = 3, ""
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            sys.exit(1)
        msg = json.loads(line)
        if msg.get("cancel"):
            out({"status": "error", "state": "cancelled", "message": "вход отменён"})
            sys.exit(1)
        if "password" in msg:
            if msg["password"] == "good-pass":
                password = msg["password"]
                break
            out({"status": "need_password", "attempts": 2, "error": "пароль 2FA не подошёл"})
            continue
        code = msg.get("code")
        if code == "22222":
            out({"status": "need_password", "attempts": 3})
        elif code == "33333":
            files()
            out({"status": "error", "state": "network", "kept": True, "message": "нет связи с Telegram через прокси"})
            sys.exit(1)
        elif code == "44444":
            files()
            time.sleep(60)
        elif code == "12345":
            break
        else:
            tries -= 1
            out({"status": "need_code", "via": "по SMS", "attempts": tries, "error": "неверный код"})
    files(password)
    out({"status": "ok", "state": "alive", "user_id": 7, "username": "ivan", "first_name": "Иван",
         "last_name": "", "premium": False, "has_password": bool(password)})
''')


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(tg_store, "STORAGE", tmp_path / "storage_tg")
    monkeypatch.setattr(tg_code, "_locks", {})
    stub = tmp_path / "stub_create.py"
    stub.write_text(STUB, encoding="utf-8")
    monkeypatch.setattr(tg_login, "SCRIPT", stub)
    monkeypatch.setattr(tg_login, "_logins", {})
    for name in ("TELEGRAM_ADMINS", "TELEGRAM_ISSUERS", "TELEGRAM_USERS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(bot, "ADMINS_FILE", tmp_path / "noadm.txt")
    monkeypatch.setattr(bot, "ISSUERS_FILE", tmp_path / "noiss.txt")
    monkeypatch.setattr(bot, "USERS_FILE", tmp_path / "nousr.txt")
    monkeypatch.setattr(webapp, "_bot_token", lambda: TOKEN)
    with db.connect() as conn:
        db.set_role(conn, "999", "admin")
        db.set_role(conn, "777", "issuer")
        db.set_role(conn, "55", "user")
        gid = db.tg_add_group(conn, 2, "рилликс")
    yield gid
    for login in list(tg_login._logins.values()):
        tg_login._forget(login)


@pytest.fixture
def site(env):
    return TestClient(webapp.app, base_url="https://testserver")


def _hdr(chat="999"):
    return {"X-Telegram-Init-Data": webauth.build_init_data(TOKEN, {"id": chat})}


def _start(site, gid, chat="999", **change):
    body = {"group_id": gid, "name": NAME, "phone": "+7 900 123-45-67", "proxy": PROXY, **change}
    return site.post("/api/tg/create", json=body, headers=_hdr(chat))


def _reply(site, token, chat="999", **body):
    return site.post("/api/tg/create/" + token, json=body, headers=_hdr(chat))


def _work(tmp_path):
    base = tmp_path / "tg-create"
    return sorted(base.iterdir()) if base.is_dir() else []


def _clients(gid):
    with db.connect() as conn:
        return db.tg_clients(conn, gid)


def test_created_session_lands_in_the_group_only_after_the_login(site, env, tmp_path):
    r = _start(site, env, password="-secret /?")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["step"] == "code" and d["via"] == "по SMS" and d["attempts"] == 3
    target = tg_store.client_dir("рилликс", 2, NAME)
    assert not target.exists() and _clients(env) == []          # до входа в хранилище пусто
    # секреты ушли скрипту по проводу: в командной строке их нет, в задании они есть
    seen = json.loads((_work(tmp_path)[0] / "task.seen").read_text("utf-8"))
    assert seen == ["dir", "name", "password", "phone", "proxy", "timeout"]

    r = _reply(site, d["token"], code="12345")
    assert r.status_code == 200, r.text
    done = r.json()
    assert done["step"] == "done" and done["name"] == NAME and done["info"]["username"] == "ivan"
    assert tg_store.session_key_ok(tg_store.file_path(target, "session"))
    raw = tg_config.read(tg_store.file_path(target, "json"))
    assert raw["phone"] == "79001234567" and raw["proxy_attach"] == PROXY
    c = _clients(env)[0]
    assert c["name"] == NAME and c["status"] == "ready" and c["check_state"] == "alive"
    assert _work(tmp_path) == [] and tg_login._logins == {}     # рабочая папка убрана
    # ни телефона, ни пароля в базе
    blob = (tmp_path / "t.db").read_bytes()
    assert b"79001234567" not in blob and b"-secret" not in blob


def test_wrong_code_then_2fa_password_in_one_login(site, env, tmp_path):
    token = _start(site, env).json()["token"]
    r = _reply(site, token, code="00000")
    assert r.json()["step"] == "code" and r.json()["attempts"] == 2 and r.json()["error"] == "неверный код"
    r = _reply(site, token, code="22222")
    assert r.json()["step"] == "password"
    r = _reply(site, token, password="bad")
    assert r.json()["step"] == "password" and "не подошёл" in r.json()["error"]
    r = _reply(site, token, password="good-pass")
    assert r.json()["step"] == "done" and r.json()["has_password"] is True
    raw = tg_config.read(tg_store.file_path(tg_store.client_dir("рилликс", 2, NAME), "json"))
    assert raw["twoFA"] == "good-pass"


@pytest.mark.parametrize("change, code, said", [
    ({"name": "Иван"}, 400, "формат"),
    ({"name": "1.3.1 Иван"}, 400, "группа 3"),
    ({"phone": "12345"}, 400, "международном"),
    ({"proxy": ""}, 400, "Прокси"),
    ({"proxy": "host:notaport"}, 400, "Прокси"),
    ({"group_id": 9999}, 404, "не найдена"),
])
def test_bad_request_is_refused_before_any_code_is_spent(site, env, tmp_path, change, code, said):
    r = _start(site, env, **change)
    assert r.status_code == code and said in r.json()["detail"]
    assert _work(tmp_path) == [] and tg_login._logins == {}


def test_session_is_not_created_over_an_existing_account(site, env, tmp_path):
    tg_store.save_client_files("рилликс", 2, "1.2.1 ИВАН", {"session": b"S", "json": b"{}"})
    r = _start(site, env)                      # файлы лежат в папке, хотя в базе их нет
    assert r.status_code == 400 and "уже есть" in r.json()["detail"]
    with db.connect() as conn:
        db.tg_upsert_client(conn, env, "1.2.2 Пётр")
    r = _start(site, env, name="1.2.2 пётр")
    assert r.status_code == 400 and _work(tmp_path) == []


def test_group_without_an_employee_cannot_get_a_session(site, env):
    with db.connect() as conn:
        gid = db.tg_add_group(conn, 5)
    r = _start(site, gid, name="1.5.1 Иван")
    assert r.status_code == 400 and "сотрудника" in r.json()["detail"]


def test_error_from_the_script_reaches_the_page_and_nothing_is_left(site, env, tmp_path):
    r = _start(site, env, phone="+79001230000")
    assert r.status_code == 400 and "подождать" in r.json()["detail"]
    assert _work(tmp_path) == [] and tg_login._logins == {}


def test_same_phone_or_name_cannot_be_started_twice(site, env):
    assert _start(site, env).status_code == 200
    again = _start(site, env, name="1.2.9 Другой")
    assert again.status_code == 409 and "уже идёт" in again.json()["detail"]
    same = _start(site, env, phone="+79001112233")
    assert same.status_code == 409 and "уже создаётся" in same.json()["detail"]


def test_cancel_stops_the_script_and_removes_its_folder(site, env, tmp_path):
    token = _start(site, env).json()["token"]
    r = site.delete("/api/tg/create/" + token, headers=_hdr())
    assert r.status_code == 200 and _work(tmp_path) == [] and tg_login._logins == {}
    assert _reply(site, token, code="12345").status_code == 409


def test_login_belongs_to_the_one_who_started_it(site, env):
    token = _start(site, env).json()["token"]
    assert _reply(site, token, chat="777", code="12345").status_code == 409
    assert site.delete("/api/tg/create/" + token, headers=_hdr("777")).status_code == 409
    assert _reply(site, token, code="12345").json()["step"] == "done"


def test_employee_cannot_create_a_session(site, env, tmp_path):
    assert _start(site, env, chat="55").status_code == 403
    assert _reply(site, "x" * 32, chat="55", code="12345").status_code == 403
    assert _work(tmp_path) == []


def test_reply_needs_exactly_a_code_or_a_password(site, env):
    token = _start(site, env).json()["token"]
    assert _reply(site, token).status_code == 400
    assert _reply(site, token, code="12345", password="x").status_code == 400


def test_session_that_logged_in_but_lost_the_connection_is_kept_for_the_admin(site, env, tmp_path):
    token = _start(site, env).json()["token"]
    r = _reply(site, token, code="33333")
    assert r.status_code == 400 and "нет связи" in r.json()["detail"]
    kept = _work(tmp_path)
    assert len(kept) == 1 and str(kept[0]) in r.json()["detail"]
    assert tg_store.session_key_ok(kept[0] / (NAME + ".session"))
    assert _clients(env) == [] and tg_login._logins == {}
    tg_login.reap(now=time.monotonic() + 10 * tg_login.IDLE)
    assert _work(tmp_path) == kept                # уборка такую папку не трогает


def test_files_that_could_not_be_put_in_the_group_are_kept(site, env, tmp_path, monkeypatch):
    token = _start(site, env).json()["token"]

    def boom(*a, **k):
        raise OSError("диск полон")

    monkeypatch.setattr(tg_store, "save_client_files", boom)
    r = _reply(site, token, code="12345")
    assert r.status_code == 500 and "диск полон" in r.json()["detail"]
    kept = _work(tmp_path)
    assert len(kept) == 1 and (kept[0] / "authorized").exists() and _clients(env) == []


def test_name_ending_with_a_dot_is_installed_like_any_other(site, env, tmp_path):
    """Windows не держит точку в конце имени, и скрипт пишет файлы без неё. Сайт
    раньше искал их с точкой — и терял сессию уже после успешного входа."""
    name = "1.2.3 Иванов И."
    token = _start(site, env, name=name).json()["token"]
    r = _reply(site, token, code="12345")
    assert r.status_code == 200 and r.json()["step"] == "done", r.text
    target = tg_store.client_dir("рилликс", 2, name)
    assert tg_store.session_key_ok(tg_store.file_path(target, "session"))
    assert _clients(env)[0]["name"] == name and _clients(env)[0]["status"] == "ready"
    assert _work(tmp_path) == []


def test_database_failure_after_the_login_keeps_the_session_and_says_where(
        site, env, tmp_path, monkeypatch):
    token = _start(site, env).json()["token"]

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "tg_upsert_client", locked)
    r = _reply(site, token, code="12345")
    assert r.status_code == 500 and "database is locked" in r.json()["detail"]
    kept = _work(tmp_path)
    assert len(kept) == 1 and str(kept[0]) in r.json()["detail"]
    assert tg_store.session_key_ok(kept[0] / (NAME + ".session"))
    # в группе не осталось файлов без записи об аккаунте — имя снова свободно
    target = tg_store.client_dir("рилликс", 2, NAME)
    assert not any(tg_store.client_files(target).values()) and tg_login._logins == {}


def test_script_stopped_for_silence_after_it_logged_in_leaves_the_files_and_says_so(
        site, env, tmp_path, monkeypatch):
    token = _start(site, env).json()["token"]
    monkeypatch.setattr(tg_login, "ANSWER_WAIT", 3.0)
    r = _reply(site, token, code="44444")
    assert r.status_code == 400 and "уже вошла" in r.json()["detail"]
    kept = _work(tmp_path)
    assert len(kept) == 1 and str(kept[0]) in r.json()["detail"]
    assert tg_store.session_key_ok(kept[0] / (NAME + ".session"))


def test_login_whose_script_has_exited_does_not_block_a_new_one(site, env, tmp_path):
    """Вкладку закрыли, скрипт устал ждать код и вышел. Номер не должен оставаться
    «занятым», пока не истечёт срок брошенного входа."""
    token = _start(site, env).json()["token"]
    proc = tg_login._logins[token].proc
    proc.kill()
    proc.wait(timeout=10)
    again = _start(site, env)
    assert again.status_code == 200 and again.json()["token"] != token
    assert list(tg_login._logins) == [again.json()["token"]] and len(_work(tmp_path)) == 1


def test_abandoned_login_is_killed_and_cleaned_up(site, env, tmp_path, monkeypatch):
    token = _start(site, env).json()["token"]
    login = tg_login._logins[token]
    tg_login.reap(now=time.monotonic() + tg_login.IDLE + 1)
    assert tg_login._logins == {} and login.proc.poll() is not None
    assert _work(tmp_path) == []


def test_stale_folder_without_a_process_is_removed_but_not_one_with_a_session(env, tmp_path, monkeypatch):
    base = tg_login.root()
    (base / "junk").mkdir(parents=True)
    (base / "kept").mkdir()
    (base / "kept" / tg_login.MARK).write_text("")
    monkeypatch.setattr(tg_login, "STALE", -1.0)
    tg_login.reap()
    assert [p.name for p in base.iterdir()] == ["kept"]


def test_script_that_dies_silently_is_reported(site, env, tmp_path, monkeypatch):
    stub = tmp_path / "dead.py"
    stub.write_text("import sys; sys.exit(3)", encoding="utf-8")
    monkeypatch.setattr(tg_login, "SCRIPT", stub)
    r = _start(site, env)
    assert r.status_code == 400 and "без ответа" in r.json()["detail"]
    assert _work(tmp_path) == []
