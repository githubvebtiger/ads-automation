"""Настройка Telegram-аккаунтов: скрипт ops/tg_setup.py, его задача в очереди и приём
плана сайтом.

Главное, что здесь проверяется, — аккаунт нельзя потерять: пароль 2FA не снимается
и не пропадает при обрыве, до первого изменения есть копия файлов, флуд и бан
останавливают всю задачу. Telegram не участвует: вместо него подставной аккаунт.
"""

import asyncio
import importlib.util
import io
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from service import bot
from core import db
from tg import tg_code, tg_config, tg_jobs, tg_store
from panel import webapp, webauth

TOKEN = "123456:TEST_TOKEN_abcDEF"
GOOD = {"app_id": 2040, "app_hash": "0123456789abcdef", "device": "PC",
        "app_version": "5.0 x64", "sdk": "Windows 10", "lang_pack": "en",
        "system_lang_pack": "en-US", "proxy_attach": "10.0.0.1:8000:login:secret",
        "twoFA": "old-pass", "first_name": "Старое", "spamblock": "free"}
NAME = "1.2.1 Иван"
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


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


# --- общие правила (tg_config) -----------------------------------------------------

@pytest.mark.parametrize("value", ["", "   ", None, "abc", " pass", "pass ", "pa\nss", 1234])
def test_password_that_would_remove_or_garble_2fa_is_refused(value):
    assert tg_config.password_problem(value)


def test_ordinary_password_is_accepted():
    assert tg_config.password_problem("off") == "пароль короче 4 символов"
    assert tg_config.password_problem("qwerty-12") == ""


@pytest.mark.parametrize("raw, key, value", [
    ({"twoFA": "a1"}, "twoFA", "a1"),
    ({"2fa": "b2", "password": "zz"}, "2fa", "b2"),
    ({"twoFA": "", "password": "c3"}, "password", "c3"),
    ({"twoFA": 123456}, "twoFA", "123456"),        # пароль из цифр продавцы пишут числом
    ({"twoFA": None}, "twoFA", ""),
    ({}, "twoFA", ""),
])
def test_stored_password_is_found_under_any_known_name(raw, key, value):
    assert tg_config.stored_password(raw) == (key, value)


@pytest.mark.parametrize("value, ok", [
    ("ivan_petrov", True), ("Ivan5", True), ("ivan", False), ("5ivan", False),
    ("ivan_", False), ("iv__an", False), ("иван_петров", False), ("a" * 33, False),
])
def test_username_rules(value, ok):
    assert (tg_config.username_problem(value) == "") is ok


def test_username_is_cleaned_of_the_at_sign_and_link():
    assert tg_config.clean_username(" @ivan_p ") == "ivan_p"
    assert tg_config.clean_username("https://t.me/ivan_p/") == "ivan_p"


def test_name_is_split_by_the_first_space_and_limited():
    assert tg_config.split_name("  Иван   Петров  Старший ") == ("Иван", "Петров Старший")
    assert tg_config.name_problem("   ") and tg_config.name_problem("Я" * 65)
    assert tg_config.name_problem("Иван") == ""


def test_image_is_recognized_by_content_not_by_name():
    assert tg_config.image_kind(JPEG) == ".jpg" and tg_config.image_kind(PNG) == ".png"
    assert tg_config.image_kind(b"MZ\x90\x00 not a picture") == ""


# --- резервная копия ---------------------------------------------------------------

def _client_dir(tmp_path, cfg=GOOD, name=NAME):
    path = tmp_path / name
    path.mkdir(parents=True, exist_ok=True)
    (path / (name + ".session")).write_bytes(b"SESSION-1")
    (path / (name + ".json")).write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    return path


def test_backup_copies_session_and_json_next_to_the_account(tmp_path):
    path = _client_dir(tmp_path)
    copy = tg_store.backup_client(path)
    assert copy.parent == path / "_backup"
    assert (copy / (NAME + ".session")).read_bytes() == b"SESSION-1"
    assert json.loads((copy / (NAME + ".json")).read_text(encoding="utf-8"))["twoFA"] == "old-pass"
    assert tg_store.client_state(path) == ("ready", "")      # копия аккаунту не мешает


def test_backup_keeps_the_very_first_copy_and_the_latest(tmp_path, monkeypatch):
    path = _client_dir(tmp_path)
    stamps = iter(f"20260101-0000{n:02d}" for n in range(20))
    monkeypatch.setattr(tg_store.time, "strftime", lambda fmt: next(stamps))
    made = [tg_store.backup_client(path, keep=3).name for _ in range(6)]
    left = sorted(p.name for p in (path / "_backup").iterdir())
    assert left == [made[0], made[4], made[5]]


def test_backup_refuses_when_there_is_nothing_to_copy(tmp_path):
    path = _client_dir(tmp_path)
    (path / (NAME + ".json")).unlink()
    with pytest.raises(tg_store.TgStoreError):
        tg_store.backup_client(path)
    assert not (path / "_backup").exists()


# --- скрипт: подставной аккаунт ----------------------------------------------------

class _Me:
    id, username, first_name, last_name, premium, phone = 7, "old_name", "Старое", None, False, "7900"


class _Photo:
    def __init__(self, pid):
        self.id = pid


class Acc:
    """Аккаунт в Telegram глазами скрипта. `fail` — что бросить из какого метода
    (исключение или очередь исключений/None); `log` — что скрипт успел вызвать."""

    def __init__(self, password="old-pass", taken=(), fail=None):
        self.password = password                  # None — 2FA на аккаунте не стоит
        self.taken = {u.lower() for u in taken}
        self.fail = dict(fail or {})
        self.log = []
        self.pics = [_Photo(1), _Photo(2)]
        self.dirs = [(2, False), (5, True)]
        self.lost_after_change = None             # ошибка ПОСЛЕ того, как пароль сменился

    def _hit(self, name, *args):
        self.log.append((name, *args))
        exc = self.fail.get(name)
        if isinstance(exc, list):
            exc = exc.pop(0) if exc else None
        if exc:
            raise exc

    def calls(self, name):
        return [c for c in self.log if c[0] == name]

    async def me(self):
        self._hit("me")
        return _Me()

    async def set_name(self, first, last): self._hit("set_name", first, last)

    async def username_free(self, username):
        self._hit("username_free", username)
        return username.lower() not in self.taken

    async def set_username(self, username): self._hit("set_username", username)

    async def upload_avatar(self, path):
        self._hit("upload_avatar", Path(path).name)
        self.pics.insert(0, _Photo(99))
        return 99

    async def photos(self):
        self._hit("photos")
        return list(self.pics)

    async def delete_photos(self, photos): self._hit("delete_photos", sorted(p.id for p in photos))

    async def set_privacy(self, key, rule): self._hit("set_privacy", key)

    async def has_password(self):
        self._hit("has_password")
        return self.password is not None

    async def password_ok(self, password):
        self._hit("password_ok", password)
        return self.password is not None and password == self.password

    async def change_password(self, current, new, hint):
        self._hit("change_password", current, new, hint)
        self.password = new
        if self.lost_after_change:
            raise self.lost_after_change

    async def clear_bio(self): self._hit("clear_bio")

    async def folders(self):
        self._hit("folders")
        return list(self.dirs)

    async def delete_folder(self, fid, chatlist): self._hit("delete_folder", fid, chatlist)


@pytest.fixture
def mod(monkeypatch):
    module = _ops("tg_setup")

    async def quiet(*args, **kw):
        return None

    monkeypatch.setattr(module.tg_common, "make_client", lambda *a, **k: object())
    monkeypatch.setattr(module.tg_common, "connect", quiet)
    monkeypatch.setattr(module.tg_common, "disconnect", quiet)
    monkeypatch.setattr(module, "STEP_PAUSE", (0, 0))
    return module


def run(mod, monkeypatch, tmp_path, task, acc, cfg=GOOD):
    """Прогон setup() над аккаунтом на диске. Вернёт (ответ | исключение, JSON, папка)."""
    path = tmp_path / NAME
    if not path.exists():
        _client_dir(tmp_path, cfg)
    monkeypatch.setattr(mod, "Account", lambda client, timeout: acc)
    session, cfg_path = path / (NAME + ".session"), path / (NAME + ".json")
    try:
        answer = asyncio.run(mod.setup(session, cfg_path, mod.read_task(json.dumps(task)), 5))
    except Exception as exc:
        answer = exc
    return answer, json.loads(cfg_path.read_text(encoding="utf-8")), path


def _steps(answer):
    return {s["key"]: s["status"] for s in answer["steps"]}


FULL = {"name": "Иван Петров", "usernames": ["ivan_p"], "drop_avatars": True, "privacy": True,
        "password": "new-pass-1", "hint": "подсказка", "bio": True, "folders": True}


def test_full_setup_changes_everything_and_saves_it(mod, monkeypatch, tmp_path):
    avatar = tmp_path / "1.jpg"
    avatar.write_bytes(JPEG)
    acc = Acc()
    answer, cfg, path = run(mod, monkeypatch, tmp_path, {**FULL, "avatar": str(avatar)}, acc)
    assert answer["status"] == "ok" and set(_steps(answer).values()) == {"ok"}
    assert [s["key"] for s in answer["steps"]] == list(mod.STEP_ORDER)
    assert acc.calls("set_name") == [("set_name", "Иван", "Петров")]
    assert acc.calls("delete_photos") == [("delete_photos", [1, 2])]     # новую (99) не трогали
    assert len(acc.calls("set_privacy")) == len(mod.PRIVACY)
    assert acc.calls("change_password") == [("change_password", "old-pass", "new-pass-1", "подсказка")]
    assert acc.calls("delete_folder") == [("delete_folder", 2, False), ("delete_folder", 5, True)]
    # JSON: новое записано, чужое на месте, хвоста смены пароля нет
    assert cfg["twoFA"] == "new-pass-1" and cfg["username"] == "ivan_p"
    assert cfg["first_name"] == "Иван" and cfg["spamblock"] == "free" and "last_name" not in cfg
    assert tg_config.PASSWORD_PENDING not in cfg
    assert (answer["username"], answer["first_name"], answer["last_name"]) == ("ivan_p", "Иван", "Петров")
    # до изменений сделана копия — в ней прежний пароль
    copy = next((path / "_backup").iterdir())
    assert json.loads((copy / (NAME + ".json")).read_text(encoding="utf-8"))["twoFA"] == "old-pass"


@pytest.mark.parametrize("task, said", [
    ({"password": ""}, "пароль"), ({"password": "   "}, "пароль"), ({"password": "on"}, "короче"),
    ({"password": "good-pass", "hint": "мой good-pass"}, "подсказка"),
    ({"usernames": ["плохой"]}, "username"), ({"name": "   "}, "имя"),
    ({"avatar": "C:/nowhere/1.jpg"}, "аватара"), ({"avatar": "C:/nowhere/1.exe"}, "аватар"),
    ({}, "ни одного шага"),
])
def test_bad_task_is_refused_before_the_account_is_touched(mod, task, said):
    with pytest.raises(mod.ScriptError) as exc:
        mod.read_task(json.dumps(task))
    assert said in str(exc.value)


def test_no_backup_no_work(mod, monkeypatch, tmp_path):
    def boom(path):
        raise tg_store.TgStoreError("не удалось сделать резервную копию файлов: диск полон")
    monkeypatch.setattr(mod.tg_store, "backup_client", boom)
    made = []
    monkeypatch.setattr(mod.tg_common, "make_client", lambda *a, **k: made.append(1))
    acc = Acc()
    answer, cfg, _ = run(mod, monkeypatch, tmp_path, FULL, acc)
    assert isinstance(answer, mod.ScriptError) and "не тронут" in str(answer)
    assert not made and not acc.log and cfg == GOOD


def test_dead_session_is_found_before_any_change(mod, monkeypatch, tmp_path):
    dead = _err("AuthKeyUnregisteredError", _err("UnauthorizedError"))()
    acc = Acc(fail={"me": dead})
    answer, cfg, _ = run(mod, monkeypatch, tmp_path, FULL, acc)
    assert mod.tg_common.explain(answer).state == "dead"
    assert [c[0] for c in acc.log] == ["me"] and cfg == GOOD


# --- пароль 2FA --------------------------------------------------------------------

def test_wrong_stored_password_means_2fa_is_not_touched(mod, monkeypatch, tmp_path):
    acc = Acc(password="something-else")
    answer, cfg, _ = run(mod, monkeypatch, tmp_path, FULL, acc)
    assert answer["state"] == "partial" and _steps(answer)["password"] == "failed"
    assert "не подходит" in answer["message"] and not acc.calls("change_password")
    assert cfg["twoFA"] == "old-pass" and tg_config.PASSWORD_PENDING not in cfg
    assert _steps(answer)["name"] == "ok" and _steps(answer)["folders"] == "ok"   # остальное сделано
    # проверка пароля была ДО первого изменения
    order = [c[0] for c in acc.log]
    assert order.index("password_ok") < order.index("set_name")


def test_password_on_the_account_but_not_in_json_is_not_touched(mod, monkeypatch, tmp_path):
    acc = Acc()
    cfg0 = {k: v for k, v in GOOD.items() if k != "twoFA"}
    answer, cfg, _ = run(mod, monkeypatch, tmp_path, {"password": "new-pass-1"}, acc, cfg0)
    assert answer["state"] == "partial" and "в JSON его нет" in answer["message"]
    assert not acc.calls("change_password") and "twoFA" not in cfg


def test_account_without_2fa_gets_the_password_set(mod, monkeypatch, tmp_path):
    acc = Acc(password=None)
    answer, cfg, _ = run(mod, monkeypatch, tmp_path, {"password": "new-pass-1"}, acc)
    assert answer["status"] == "ok"
    assert acc.calls("change_password") == [("change_password", None, "new-pass-1", "")]
    assert cfg["twoFA"] == "new-pass-1"


def test_same_password_is_not_sent_again(mod, monkeypatch, tmp_path):
    acc = Acc()
    answer, cfg, _ = run(mod, monkeypatch, tmp_path, {"password": "old-pass"}, acc)
    assert answer["status"] == "ok" and not acc.calls("change_password")


def test_new_password_is_on_disk_before_it_goes_to_telegram(mod, monkeypatch, tmp_path):
    acc = Acc()
    seen = {}
    real = acc.change_password

    async def spy(current, new, hint):
        path = tmp_path / NAME / (NAME + ".json")
        seen.update(json.loads(path.read_text(encoding="utf-8")))
        await real(current, new, hint)

    acc.change_password = spy
    answer, cfg, _ = run(mod, monkeypatch, tmp_path, {"password": "new-pass-1"}, acc)
    assert seen["twoFA"] == "old-pass" and seen[tg_config.PASSWORD_PENDING] == "new-pass-1"
    assert answer["status"] == "ok" and cfg["twoFA"] == "new-pass-1"


def test_password_is_not_sent_if_it_could_not_be_saved_first(mod, monkeypatch, tmp_path):
    acc = Acc()
    real = tg_config.write

    def write(path, data):
        if tg_config.PASSWORD_PENDING in data:
            raise OSError("диск полон")
        return real(path, data)

    monkeypatch.setattr(mod.tg_config, "write", write)
    answer, cfg, _ = run(mod, monkeypatch, tmp_path, {"password": "new-pass-1", "bio": True}, acc)
    assert _steps(answer) == {"password": "failed", "bio": "ok"}
    assert "не отправлен" in answer["message"] and not acc.calls("change_password")
    assert acc.password == "old-pass" and cfg["twoFA"] == "old-pass"


def test_connection_lost_after_the_change_is_resolved_at_once(mod, monkeypatch, tmp_path):
    acc = Acc()
    acc.lost_after_change = asyncio.TimeoutError()
    answer, cfg, _ = run(mod, monkeypatch, tmp_path, {"password": "new-pass-1", "bio": True}, acc)
    assert answer["status"] == "ok"                       # выяснили: пароль сменился
    assert cfg["twoFA"] == "new-pass-1" and tg_config.PASSWORD_PENDING not in cfg


def test_unknown_outcome_keeps_both_passwords_and_stops(mod, monkeypatch, tmp_path):
    acc = Acc()
    acc.lost_after_change = asyncio.TimeoutError()
    acc.fail["password_ok"] = [None, ConnectionError("нет связи")]    # проверка до — прошла
    answer, cfg, _ = run(mod, monkeypatch, tmp_path, {"password": "new-pass-1", "bio": True}, acc)
    assert answer["state"] == "network" and answer["stage"] == "steps"
    assert "исход неизвестен" in answer["message"]
    assert cfg["twoFA"] == "old-pass" and cfg[tg_config.PASSWORD_PENDING] == "new-pass-1"
    assert _steps(answer) == {"password": "failed", "bio": "skipped"} and not acc.calls("clear_bio")


@pytest.mark.parametrize("actual, expect, said", [
    ("new-pass-1", "new-pass-1", "дошла"),          # прошлая смена прошла
    ("old-pass", "old-pass", "не дошла"),           # прошлая смена не прошла
])
def test_next_run_finds_out_which_password_is_in_force(mod, monkeypatch, tmp_path, actual, expect, said):
    cfg0 = {**GOOD, tg_config.PASSWORD_PENDING: "new-pass-1"}
    acc = Acc(password=actual)
    answer, cfg, _ = run(mod, monkeypatch, tmp_path, {"bio": True}, acc, cfg0)   # пароль в задании не просили
    assert answer["status"] == "ok" and said in answer["note"]
    assert cfg["twoFA"] == expect and tg_config.PASSWORD_PENDING not in cfg
    assert not acc.calls("change_password")


def test_two_passwords_and_neither_fits_nothing_is_touched(mod, monkeypatch, tmp_path):
    cfg0 = {**GOOD, tg_config.PASSWORD_PENDING: "new-pass-1"}
    acc = Acc(password="third-one")
    answer, cfg, _ = run(mod, monkeypatch, tmp_path, {"password": "brand-new-9"}, acc, cfg0)
    assert answer["state"] == "partial" and "ни один" in answer["message"]
    assert not acc.calls("change_password") and cfg == cfg0


def test_refusal_from_telegram_leaves_the_old_password_and_no_tail(mod, monkeypatch, tmp_path):
    acc = Acc(fail={"change_password": _err("NewSettingsInvalidError")("нельзя")})
    answer, cfg, _ = run(mod, monkeypatch, tmp_path, {"password": "new-pass-1", "bio": True}, acc)
    assert _steps(answer) == {"password": "failed", "bio": "ok"}
    assert cfg["twoFA"] == "old-pass" and tg_config.PASSWORD_PENDING not in cfg


# --- username, аватар, остальное ---------------------------------------------------

def test_taken_username_is_replaced_by_the_next_spare(mod, monkeypatch, tmp_path):
    acc = Acc(taken=["ivan_p", "spare_1"])
    task = {"usernames": ["ivan_p", "spare_1", "spare_2", "spare_3"]}
    answer, cfg, _ = run(mod, monkeypatch, tmp_path, task, acc)
    assert answer["status"] == "ok" and answer["username"] == "spare_2"
    assert answer["usernames_spent"] == ["ivan_p", "spare_1"]
    assert acc.calls("set_username") == [("set_username", "spare_2")] and cfg["username"] == "spare_2"


def test_username_lost_to_someone_between_check_and_set_goes_to_the_next(mod, monkeypatch, tmp_path):
    acc = Acc(fail={"set_username": [_err("UsernameOccupiedError")(), None]})
    answer, cfg, _ = run(mod, monkeypatch, tmp_path, {"usernames": ["ivan_p", "spare_1"]}, acc)
    assert answer["username"] == "spare_1" and cfg["username"] == "spare_1"


def test_all_usernames_taken_is_one_failed_step_not_a_stop(mod, monkeypatch, tmp_path):
    acc = Acc(taken=["ivan_p"])
    answer, cfg, _ = run(mod, monkeypatch, tmp_path, {"usernames": ["ivan_p"], "bio": True}, acc)
    assert _steps(answer) == {"username": "failed", "bio": "ok"} and "username" not in cfg
    assert answer["username"] == "old_name"


def test_username_that_is_already_set_is_left_alone(mod, monkeypatch, tmp_path):
    acc = Acc()
    answer, _, _ = run(mod, monkeypatch, tmp_path, {"usernames": ["Old_Name"]}, acc)
    assert answer["status"] == "ok" and not acc.calls("set_username")


def test_old_avatars_stay_if_the_new_one_did_not_upload(mod, monkeypatch, tmp_path):
    avatar = tmp_path / "1.png"
    avatar.write_bytes(PNG)
    acc = Acc(fail={"upload_avatar": _err("PhotoCropSizeSmallError")("мелкая")})
    answer, _, _ = run(mod, monkeypatch, tmp_path, {"avatar": str(avatar), "drop_avatars": True}, acc)
    assert _steps(answer) == {"avatar": "failed", "drop_avatars": "failed"}
    assert not acc.calls("delete_photos")


def test_dropping_avatars_without_a_new_one_removes_them_all(mod, monkeypatch, tmp_path):
    acc = Acc()
    run(mod, monkeypatch, tmp_path, {"drop_avatars": True}, acc)
    assert acc.calls("delete_photos") == [("delete_photos", [1, 2])]


def test_one_unknown_privacy_setting_does_not_cancel_the_rest(mod, monkeypatch, tmp_path):
    acc = Acc(fail={"set_privacy": [None, mod.StepError("эта версия Telethon такой настройки не знает")]})
    answer, _, _ = run(mod, monkeypatch, tmp_path, {"privacy": True, "bio": True}, acc)
    assert _steps(answer) == {"privacy": "failed", "bio": "ok"}
    assert len(acc.calls("set_privacy")) == len(mod.PRIVACY)
    assert "время захода" in answer["message"]


@pytest.mark.parametrize("exc, state", [
    (_err("FloodWaitError", seconds=300)(), "flood"),
    (_err("UserDeactivatedBanError")(), "banned"),
    (_err("AuthKeyUnregisteredError")(), "dead"),
    (ConnectionError("обрыв"), "network"),
])
def test_flood_ban_and_lost_session_stop_the_account_at_once(mod, monkeypatch, tmp_path, exc, state):
    acc = Acc(fail={"set_username": exc})
    task = {"name": "Иван", "usernames": ["ivan_p"], "privacy": True, "bio": True}
    answer, _, _ = run(mod, monkeypatch, tmp_path, task, acc)
    assert answer["status"] == "error" and answer["state"] == state and answer["stage"] == "steps"
    assert _steps(answer) == {"name": "ok", "username": "failed", "privacy": "skipped", "bio": "skipped"}
    assert not acc.calls("set_privacy") and not acc.calls("clear_bio")
    if state == "flood":
        assert answer["wait"] == 300


# --- скрипт целиком: stdin и ответ -------------------------------------------------

def _cli(mod, monkeypatch, capsys, tmp_path, task, acc):
    path = _client_dir(tmp_path)
    monkeypatch.setattr(mod, "Account", lambda client, timeout: acc)
    monkeypatch.setattr(sys, "argv", ["tg_setup.py", "--session", str(path / (NAME + ".session"))])
    stdin = io.TextIOWrapper(io.BytesIO(json.dumps(task, ensure_ascii=True).encode()), encoding="cp1251")
    monkeypatch.setattr(sys, "stdin", stdin)
    code = mod.main()
    return code, json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_cli_reads_the_task_from_stdin_and_answers_one_json_line(mod, monkeypatch, capsys, tmp_path):
    acc = Acc()
    code, out = _cli(mod, monkeypatch, capsys, tmp_path, {"name": "Иван Петров"}, acc)
    assert code == 0 and out["status"] == "ok" and out["first_name"] == "Иван"
    assert "phone" not in out


def test_cli_marks_a_failure_before_the_steps_as_untouched(mod, monkeypatch, capsys, tmp_path):
    acc = Acc(fail={"me": _err("UserDeactivatedBanError")()})
    code, out = _cli(mod, monkeypatch, capsys, tmp_path, {"name": "Иван"}, acc)
    assert code == 1 and out["state"] == "banned" and out["stage"] == "preflight"


def test_cli_does_not_open_a_session_another_process_holds(mod, monkeypatch, capsys, tmp_path):
    from tg import tg_lock
    path = _client_dir(tmp_path)
    other = tg_lock.session_lock(path / (NAME + ".session"))
    assert other.acquire()
    try:
        acc = Acc()
        code, out = _cli(mod, monkeypatch, capsys, tmp_path, {"name": "Иван"}, acc)
    finally:
        other.release()
    assert code == 1 and out["state"] == "busy" and not acc.log
    assert not (path / "_backup").exists()


def test_real_telethon_knows_every_request_the_script_sends():
    """Названия классов приватности и запросов — строками; опечатка всплыла бы
    только на живом аккаунте. Сверяем с настоящей библиотекой, если она есть."""
    pytest.importorskip("telethon")
    module = _ops("tg_setup")
    sent = []

    class Client:
        async def __call__(self, request):
            sent.append(type(request).__name__)
            return []

    acc = module.Account(Client(), 5)

    async def go():
        for _label, key, rule in module.PRIVACY:
            await acc.set_privacy(key, rule)
        await acc.set_name("Иван", "")
        await acc.username_free("ivan_p")
        await acc.set_username("ivan_p")
        await acc.clear_bio()
        assert await acc.folders() == []
        await acc.delete_folder(5, True)
        await acc.delete_folder(2, False)

    asyncio.run(go())
    assert sent.count("SetPrivacyRequest") == len(module.PRIVACY)
    assert sent[-2:] == ["LeaveChatlistRequest", "UpdateDialogFilterRequest"]


# --- очередь: задача «настройка» ---------------------------------------------------

@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(tg_store, "STORAGE", tmp_path / "storage_tg")
    monkeypatch.setattr(tg_code, "_locks", {})
    monkeypatch.setattr(tg_code, "_last_run", {})
    monkeypatch.setattr(tg_jobs, "LOCK_WAIT", 0.05)
    monkeypatch.setattr(tg_jobs, "_secrets", {})
    monkeypatch.setattr(tg_jobs, "FILES_GRACE", 0.0)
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


def _account(gid, name):
    status, error = tg_store.save_client_files(
        "рилликс", 2, name, {"session": b"S", "json": json.dumps(GOOD).encode()})
    with db.connect() as conn:
        return db.tg_upsert_client(conn, gid, name, status, error)


class ByName(dict):
    """Свой ответ скрипта для каждого аккаунта: {имя: ответ}."""


def _script(answers):
    """Заглушка скрипта: один ответ на всех или свой по имени (ByName). Помнит, что
    пришло в командной строке и что — в stdin."""
    calls = []

    def fake(cmd, **kw):
        session = Path(cmd[cmd.index("--session") + 1])
        task = json.loads(kw["input"]) if kw.get("input") else None
        calls.append({"cmd": cmd, "name": session.stem, "task": task, "timeout": kw.get("timeout")})
        answer = answers[session.stem] if isinstance(answers, ByName) else answers
        if isinstance(answer, Exception):
            raise answer
        return subprocess.CompletedProcess(cmd, 0, json.dumps(answer), "")

    fake.calls = calls
    return fake


def _done(**extra):
    return {"status": "ok", "state": "alive", "user_id": 7, "username": "ivan_p",
            "first_name": "Иван", "last_name": "Петров", "premium": False,
            "steps": [{"key": "name", "status": "ok", "text": "Иван Петров"}], **extra}


def _setup_job(rows, params=None, password=None):
    """rows — [(id, {…задание аккаунта…})]."""
    params = dict(params or {})
    if password:
        params.setdefault("steps", {})["password"] = True
        params["secret"] = tg_jobs.put_secret({"password": password, "hint": "h"})
    with db.connect() as conn:
        items = [(i, db.tg_get_client(conn, i)["name"], mine) for i, mine in rows]
        return db.tg_job_create(conn, "setup", items, params, by="999")


def _run(answers):
    script = _script(answers)
    runner = tg_jobs.Runner(run=script, pause=lambda kind: 0)
    assert runner.run_next() is True
    return script


def _job_state(job_id):
    with db.connect() as conn:
        return db.tg_job_get(conn, job_id), {i["name"]: i for i in db.tg_job_items(conn, job_id)}


def _client(cid):
    with db.connect() as conn:
        return db.tg_get_client(conn, cid)


def test_setup_task_goes_to_the_script_through_stdin_not_the_command_line(env, tmp_path):
    cid = _account(env, "1.2.1 Иван")
    job = _setup_job([(cid, {"name": "Иван Петров", "username": "ivan_p"})],
                     {"steps": {"privacy": True}, "spare_usernames": ["spare_1"]},
                     password="S3cret-pass")
    script = _run(_done())
    call = script.calls[0]
    assert call["task"] == {"privacy": True, "name": "Иван Петров",
                            "usernames": ["ivan_p", "spare_1"],
                            "password": "S3cret-pass", "hint": "h",
                            "pause": [8.0, 15.0]}       # пауза между шагами — из настроек
    assert "S3cret-pass" not in " ".join(call["cmd"])
    assert call["timeout"] == tg_jobs.KINDS["setup"].timeout
    # в базе пароля нет нигде
    assert b"S3cret-pass" not in (tmp_path / "t.db").read_bytes()
    state, items = _job_state(job)
    assert state["status"] == "done" and items["1.2.1 Иван"]["status"] == "ok"
    assert items["1.2.1 Иван"]["result"]["steps"][0]["key"] == "name"


def test_setup_result_updates_what_the_site_shows_about_the_account(env):
    cid = _account(env, "1.2.1 Иван")
    _setup_job([(cid, {"name": "Иван Петров"})])
    _run(_done())
    c = _client(cid)
    assert c["check_state"] == "alive"
    assert json.loads(c["tg_info"])["username"] == "ivan_p"


@pytest.mark.parametrize("answer", [
    {"status": "error", "state": "flood", "stage": "steps", "wait": 300,
     "message": "остановлено на шаге «username»: Telegram просит подождать 300 с",
     "steps": [{"key": "name", "status": "ok", "text": ""}]},
    {"status": "error", "state": "banned", "stage": "preflight", "message": "аккаунт заблокирован"},
    {"status": "error", "state": "dead", "stage": "preflight", "message": "сессия отозвана"},
])
def test_flood_ban_or_dead_session_stops_the_whole_job(env, answer):
    a, b, c = (_account(env, n) for n in ("1.2.1 Иван", "1.2.2 Пётр", "1.2.3 Олег"))
    job = _setup_job([(i, {"name": "Имя"}) for i in (a, b, c)])
    script = _run(ByName({"1.2.1 Иван": _done(), "1.2.2 Пётр": answer, "1.2.3 Олег": _done()}))
    state, items = _job_state(job)
    assert state["status"] == "halted" and [x["name"] for x in script.calls] == ["1.2.1 Иван", "1.2.2 Пётр"]
    assert items["1.2.2 Пётр"]["status"] == "failed"
    assert items["1.2.3 Олег"]["status"] == "skipped"
    assert "1.2.2 Пётр" in items["1.2.3 Олег"]["result"]["message"]
    assert _client(b)["check_state"] == answer["state"]
    with db.connect() as conn:
        assert db.tg_busy_clients(conn) == set()


def test_check_job_is_not_stopped_by_a_dead_session(env):
    a, b = _account(env, "1.2.1 Иван"), _account(env, "1.2.2 Пётр")
    with db.connect() as conn:
        job = db.tg_job_create(conn, "check", [(a, "1.2.1 Иван"), (b, "1.2.2 Пётр")], by="999")
    script = _run(ByName({"1.2.1 Иван": {"status": "error", "state": "dead", "message": "отозвана"},
                   "1.2.2 Пётр": _done()}))
    assert _job_state(job)[0]["status"] == "done" and len(script.calls) == 2


def test_partly_failed_account_does_not_stop_the_job(env):
    a, b = _account(env, "1.2.1 Иван"), _account(env, "1.2.2 Пётр")
    job = _setup_job([(a, {"username": "ivan_p"}), (b, {"username": "petr_p"})])
    part = {"status": "error", "state": "partial", "stage": "steps", "username": "old",
            "message": "не выполнено: username — занят",
            "steps": [{"key": "username", "status": "failed", "text": "занят"}]}
    script = _run(ByName({"1.2.1 Иван": part, "1.2.2 Пётр": _done()}))
    state, items = _job_state(job)
    assert state["status"] == "done" and len(script.calls) == 2
    assert items["1.2.1 Иван"]["status"] == "failed" and _client(a)["check_state"] == "alive"


def test_password_does_not_survive_a_site_restart_and_the_job_says_so(env, monkeypatch):
    cid = _account(env, "1.2.1 Иван")
    job = _setup_job([(cid, {"name": "Иван"})], password="S3cret-pass")
    monkeypatch.setattr(tg_jobs, "_secrets", {})          # сайт перезапустили
    script = _run(_done())
    state, items = _job_state(job)
    assert not script.calls and items["1.2.1 Иван"]["status"] == "skipped"
    assert "поставьте задачу заново" in items["1.2.1 Иван"]["result"]["message"]
    assert _client(cid)["check_state"] is None


def test_spare_username_taken_by_one_account_is_not_offered_to_the_next(env):
    a, b = _account(env, "1.2.1 Иван"), _account(env, "1.2.2 Пётр")
    _setup_job([(a, {"username": "ivan_p"}), (b, {"username": "petr_p"})],
               {"spare_usernames": ["spare_1", "spare_2", "spare_3"]})
    first = _done(username="spare_2", usernames_spent=["ivan_p", "spare_1"])
    script = _run(ByName({"1.2.1 Иван": first, "1.2.2 Пётр": _done()}))
    assert script.calls[0]["task"]["usernames"] == ["ivan_p", "spare_1", "spare_2", "spare_3"]
    assert script.calls[1]["task"]["usernames"] == ["petr_p", "spare_3"]


def test_killed_setup_script_is_reported_as_unknown_outcome(env):
    cid = _account(env, "1.2.1 Иван")
    job = _setup_job([(cid, {"name": "Иван"})])
    _run(subprocess.TimeoutExpired("tg_setup", 900))
    _state, items = _job_state(job)
    assert "исход неизвестен" in items["1.2.1 Иван"]["result"]["message"]
    assert _client(cid)["check_state"] == "error"


def test_avatar_file_reaches_the_script_and_is_removed_after_the_job(env):
    cid = _account(env, "1.2.1 Иван")
    token, folder = tg_jobs.new_files_dir()
    (folder / "000.jpg").write_bytes(JPEG)
    stray_token, stray = tg_jobs.new_files_dir()           # папка отменённой когда-то задачи
    _setup_job([(cid, {"avatar": "000.jpg"})], {"files": token}, password="S3cret-pass")
    script = _run(_done())
    assert script.calls[0]["task"]["avatar"] == str(folder / "000.jpg")
    assert not folder.exists() and not stray.exists()
    assert tg_jobs._secrets == {}


def test_cleanup_spares_files_of_a_job_that_is_still_waiting(env, monkeypatch):
    cid = _account(env, "1.2.1 Иван")
    token, folder = tg_jobs.new_files_dir()
    _setup_job([(cid, {"avatar": "000.jpg"})], {"files": token}, password="S3cret-pass")
    fresh_token, fresh = tg_jobs.new_files_dir()
    with db.connect() as conn:
        tg_jobs.sweep(conn)
        assert folder.exists() and not fresh.exists()
        assert len(tg_jobs._secrets) == 1
    # только что созданную папку (задача ещё не записана) уборка не трогает
    monkeypatch.setattr(tg_jobs, "FILES_GRACE", 600.0)
    _t, newest = tg_jobs.new_files_dir()
    with db.connect() as conn:
        tg_jobs.sweep(conn)
    assert newest.exists()


def test_missing_avatar_file_skips_the_account_without_touching_it(env):
    cid = _account(env, "1.2.1 Иван")
    job = _setup_job([(cid, {"avatar": "000.jpg"})], {"files": "нет-такой"})
    script = _run(_done())
    assert not script.calls and _job_state(job)[1]["1.2.1 Иван"]["status"] == "skipped"


def test_old_database_gets_the_item_params_column(tmp_path):
    path = tmp_path / "old.db"
    raw = sqlite3.connect(path)
    raw.execute("CREATE TABLE tg_job_items (id INTEGER PRIMARY KEY AUTOINCREMENT, job_id INTEGER "
                "NOT NULL, client_id INTEGER, name TEXT, status TEXT NOT NULL, result TEXT, "
                "started_at TEXT, finished_at TEXT)")
    raw.execute("INSERT INTO tg_job_items(job_id, client_id, name, status) VALUES(1, 1, 'a', 'ok')")
    raw.commit()
    raw.close()
    with db.connect(path) as conn:
        assert db.tg_job_items(conn, 1)[0]["params"] == {}


# --- сайт: приём плана -------------------------------------------------------------

def _hdr(chat):
    return {"X-Telegram-Init-Data": webauth.build_init_data(TOKEN, {"id": chat})}


@pytest.fixture
def site(env, monkeypatch):
    runner = tg_jobs.Runner(run=_script(_done()), pause=lambda k: 0)
    monkeypatch.setattr(tg_jobs, "runner", runner)
    assert runner._own()                 # этот «сайт» исполняет очередь сам
    yield TestClient(webapp.app, base_url="https://testserver")
    runner.stop()


def _post(site, plan, avatars=(), chat="999"):
    files = [("avatars", (name, blob, "image/jpeg")) for name, blob in avatars]
    return site.post("/api/tg/jobs/setup", data={"plan": json.dumps(plan)},
                     files=files or None, headers=_hdr(chat))


def test_plan_becomes_a_job_with_the_password_kept_out_of_the_database(site, env, tmp_path):
    a, b = _account(env, "1.2.1 Иван"), _account(env, "1.2.2 Пётр")
    plan = {"items": [{"client_id": a, "name": " Иван   Петров ", "username": "@ivan_p", "avatar": 1},
                      {"client_id": b, "name": "Пётр", "avatar": 0}],
            "spare_usernames": ["t.me/spare_1"], "steps": {"privacy": True, "bio": True},
            "password": "S3cret-pass", "hint": "как обычно"}
    r = _post(site, plan, [("b.png", PNG), ("a.jpg", JPEG)])
    assert r.status_code == 200, r.text
    assert r.json()["total"] == 2
    state, items = _job_state(r.json()["id"])
    assert state["kind"] == "setup" and state["params"]["steps"] == {
        "privacy": True, "bio": True, "password": True}
    assert state["params"]["spare_usernames"] == ["spare_1"]
    assert items["1.2.1 Иван"]["params"] == {"name": "Иван Петров", "username": "ivan_p",
                                             "avatar": "001.jpg"}
    assert items["1.2.2 Пётр"]["params"] == {"name": "Пётр", "avatar": "000.png"}
    folder = tg_jobs.files_root() / state["params"]["files"]
    assert (folder / "000.png").read_bytes() == PNG and (folder / "001.jpg").read_bytes() == JPEG
    assert tg_jobs.get_secret(state["params"]["secret"]) == {"password": "S3cret-pass",
                                                             "hint": "как обычно"}
    assert b"S3cret-pass" not in (tmp_path / "t.db").read_bytes()
    # и задача исполняется тем, что в неё положили
    assert tg_jobs.runner.run_next() is True
    task = tg_jobs.runner._run.calls[0]["task"]
    assert task["password"] == "S3cret-pass" and task["usernames"] == ["ivan_p", "spare_1"]
    assert Path(task["avatar"]).name == "001.jpg"


@pytest.mark.parametrize("change, said", [
    ({"password": "abc"}, "короче"),
    ({"password": "  spaced  "}, "пробел"),
    ({"password": "good-pass", "hint": "это good-pass"}, "Подсказка"),
    ({"items": [{"client_id": 1, "username": "ив"}]}, "не годится"),
    ({"items": [{"client_id": 1, "username": "same_name"}], "spare_usernames": ["Same_Name"]}, "дважды"),
    ({"items": [{"client_id": 1, "avatar": 3}]}, "аватара нет"),
    ({"items": [{"client_id": 1, "name": "Я" * 70}]}, "длиннее"),
    ({"items": [{"client_id": 1}], "steps": {}}, "ни одного действия"),
    ({"items": [{"client_id": 1, "name": "Иван"}, {"client_id": 2}], "steps": {}}, "ничего не назначено"),
    ({"items": [{"client_id": 1}, {"client_id": 1}]}, "дважды"),
    ({"items": []}, "Не выбраны"),
])
def test_bad_plan_is_refused_whole(site, env, change, said):
    _account(env, "1.2.1 Иван")
    _account(env, "1.2.2 Пётр")
    plan = {"items": [{"client_id": 1, "name": "Иван"}], "steps": {"privacy": True}, **change}
    r = _post(site, plan)
    assert r.status_code == 400 and said in r.json()["detail"], r.text
    with db.connect() as conn:
        assert db.tg_jobs_recent(conn) == []
    assert tg_jobs._secrets == {}


def test_file_that_is_not_a_picture_is_refused(site, env):
    cid = _account(env, "1.2.1 Иван")
    plan = {"items": [{"client_id": cid, "avatar": 0}]}
    assert _post(site, plan, [("a.jpg", b"MZ not a picture")]).status_code == 400
    assert _post(site, plan, [("a.exe", JPEG)]).status_code == 400
    assert not tg_jobs.files_root().exists() or not list(tg_jobs.files_root().iterdir())


def test_accounts_known_to_be_dead_or_busy_are_left_out(site, env):
    a, b, c, d = (_account(env, n) for n in ("1.2.1 Иван", "1.2.2 Пётр", "1.2.3 Олег", "1.2.4 Яна"))
    with db.connect() as conn:
        db.tg_set_check(conn, b, "banned", "заблокирован")
        db.tg_job_create(conn, "check", [(c, "1.2.3 Олег")], by="999")
        db.tg_upsert_client(conn, env, "1.2.4 Яна", "error", "не хватает файлов: json")
    plan = {"items": [{"client_id": i} for i in (a, b, c, d)], "steps": {"privacy": True}}
    r = _post(site, plan)
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "id": r.json()["id"], "total": 1, "skipped_not_ready": 1,
                        "skipped_busy": 1, "skipped_unfit": 1}
    assert list(_job_state(r.json()["id"])[1]) == ["1.2.1 Иван"]
    # одни неработающие — задачи нет вовсе
    r = _post(site, {"items": [{"client_id": b}], "steps": {"privacy": True}})
    assert r.status_code == 400 and "не работают" in r.json()["detail"]


def test_employee_cannot_start_a_setup(site, env):
    cid = _account(env, "1.2.1 Иван")
    r = _post(site, {"items": [{"client_id": cid}], "steps": {"privacy": True}}, chat="55")
    assert r.status_code == 403


# --- находки ревью -----------------------------------------------------------------

@pytest.mark.parametrize("exc", [
    ValueError("Request was unsuccessful 6 time(s)"),      # сбой на стороне Telegram
    _err("SrpIdInvalidError")("повтор со старыми параметрами"),
    RuntimeError("database is locked"),
])
def test_error_after_the_password_actually_changed_does_not_lose_it(mod, monkeypatch, tmp_path, exc):
    acc = Acc()
    acc.lost_after_change = exc
    answer, cfg, _ = run(mod, monkeypatch, tmp_path, {"password": "new-pass-1"}, acc)
    assert answer["status"] == "ok" and cfg["twoFA"] == "new-pass-1"
    assert tg_config.PASSWORD_PENDING not in cfg


def test_flood_on_the_password_change_is_still_a_flood(mod, monkeypatch, tmp_path):
    acc = Acc(fail={"change_password": _err("FloodWaitError", seconds=90)()})
    answer, cfg, _ = run(mod, monkeypatch, tmp_path, {"password": "new-pass-1", "bio": True}, acc)
    assert answer["state"] == "flood" and answer["wait"] == 90
    assert cfg["twoFA"] == "old-pass" and tg_config.PASSWORD_PENDING not in cfg


def test_json_unreadable_right_after_the_change_keeps_the_step_done(mod, monkeypatch, tmp_path):
    acc = Acc()
    real = acc.change_password

    async def then_break(current, new, hint):
        await real(current, new, hint)
        monkeypatch.setattr(mod.tg_config, "read",
                            lambda path: (_ for _ in ()).throw(tg_config.ConfigError("JSON не читается")))

    acc.change_password = then_break
    path = _client_dir(tmp_path)
    monkeypatch.setattr(mod, "Account", lambda client, timeout: acc)
    task = mod.read_task(json.dumps({"password": "new-pass-1"}))
    answer = asyncio.run(mod.setup(path / (NAME + ".session"), path / (NAME + ".json"), task, 5))
    assert answer["status"] == "ok" and "twoFA_new" in answer["steps"][0]["text"]
    saved = json.loads((path / (NAME + ".json")).read_text(encoding="utf-8"))
    assert saved[tg_config.PASSWORD_PENDING] == "new-pass-1"      # новый пароль не потерян


def test_failure_before_connecting_does_not_overwrite_what_the_last_check_said(env):
    cid = _account(env, "1.2.1 Иван")
    with db.connect() as conn:
        db.tg_set_check(conn, cid, "alive", "", {"username": "ivan"})
    job = _setup_job([(cid, {"name": "Иван"})])
    _run({"status": "error", "state": "error", "stage": "preflight",
          "message": "не удалось сделать резервную копию файлов — аккаунт не тронут"})
    item = _job_state(job)[1]["1.2.1 Иван"]
    assert item["status"] == "failed" and "резервную копию" in item["result"]["message"]
    assert _client(cid)["check_state"] == "alive"


def test_cancelled_setup_leaves_no_password_or_files_behind(site, env):
    a, b = _account(env, "1.2.1 Иван"), _account(env, "1.2.2 Пётр")
    with db.connect() as conn:
        db.tg_job_create(conn, "check", [(b, "1.2.2 Пётр")], by="999")     # очередь занята
    r = _post(site, {"items": [{"client_id": a, "avatar": 0}], "password": "S3cret-pass"},
              [("a.jpg", JPEG)])
    assert r.status_code == 200, r.text
    assert len(tg_jobs._secrets) == 1
    assert site.post(f"/api/tg/jobs/{r.json()['id']}/cancel", headers=_hdr("999")).status_code == 200
    assert tg_jobs._secrets == {} and not list(tg_jobs.files_root().iterdir())


def test_copy_of_the_site_that_does_not_run_the_queue_refuses_a_password(site, env):
    cid = _account(env, "1.2.1 Иван")
    tg_jobs.runner.stop()                                  # очередь отдали другому процессу
    assert not tg_jobs.runner.owns
    r = _post(site, {"items": [{"client_id": cid}], "password": "S3cret-pass"})
    assert r.status_code == 409 and "не исполняет очередь" in r.json()["detail"]
    assert tg_jobs._secrets == {}
    # без пароля задачу ставить можно: её выполнит тот, кто держит очередь
    assert _post(site, {"items": [{"client_id": cid}], "steps": {"privacy": True}}).status_code == 200


@pytest.mark.parametrize("change", [{"steps": ["privacy"]}, {"spare_usernames": 5},
                                    {"password": 12345}, {"items": "все"}])
def test_plan_with_wrong_types_is_a_400_not_a_crash(site, env, change):
    _account(env, "1.2.1 Иван")
    r = _post(site, {"items": [{"client_id": 1, "name": "Иван"}], **change})
    assert r.status_code == 400 and "не разобран" in r.json()["detail"]


def test_failed_cleanup_does_not_stop_the_runner_from_taking_the_queue(env, monkeypatch):
    cid = _account(env, "1.2.1 Иван")
    job = _setup_job([(cid, {"name": "Иван"})])
    monkeypatch.setattr(tg_jobs, "sweep", lambda conn: (_ for _ in ()).throw(PermissionError("нет доступа")))
    runner = tg_jobs.Runner(run=_script(_done()), pause=lambda kind: 0)
    try:
        assert runner._own() is True and runner.run_next() is True
    finally:
        runner.stop()
    assert _job_state(job)[0]["status"] == "done"
