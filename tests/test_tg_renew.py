"""Пересоздание сессий Telegram: скрипт ops/tg_renew.py, замена файлов сессии
(tg_store.finish_swap) и задача «пересоздание» в очереди.

Главное, что здесь проверяется, — аккаунт нельзя потерять: прежняя сессия остаётся
рабочей и на месте, пока новая не доказала, что жива; выйти из прежней не удалось —
её файл не стирается; обрыв в любой точке не оставляет аккаунт без сессии.
Telegram не участвует: вместо него подставные «прежняя» и «новая» сессии.
"""

import asyncio
import importlib.util
import json
import random
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from service import bot
from core import db
from tg import tg_code, tg_config, tg_jobs, tg_lock, tg_store
from panel import webapp, webauth

TOKEN = "123456:TEST_TOKEN_abcDEF"
NAME = "1.2.1 Иван"
GOOD = {"app_id": 2040, "app_hash": "0123456789abcdef", "device_model": "OLD-PC",
        "device": "OLD-PC", "app_version": "5.0 x64", "sdk": "Windows 7", "lang_pack": "ru",
        "system_lang_pack": "ru-RU", "proxy_attach": "10.0.0.1:8000:login:secret",
        "twoFA": "old-pass", "phone": "79001234567", "username": "ivan_old",
        "spamblock": "free", "register_time": 1700000000}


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


def _session(path: Path, key: bytes = b"KEY") -> Path:
    """Файл сессии как у Telethon: база SQLite с таблицей sessions и ключом."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE sessions (dc_id INTEGER, auth_key BLOB)")
    conn.execute("INSERT INTO sessions VALUES (2, ?)", (key,))
    conn.commit()
    conn.close()
    return path


def _key(path: Path) -> bytes:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT auth_key FROM sessions").fetchone()[0]
    finally:
        conn.close()


def _client_dir(root: Path, cfg=GOOD) -> Path:
    path = root / NAME
    _session(path / (NAME + ".session"), b"OLD")
    (path / (NAME + ".json")).write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    return path


def _files(path: Path):
    return path / (NAME + ".session"), path / (NAME + ".json")


# --- общие правила (tg_config) -----------------------------------------------------

@pytest.mark.parametrize("value, digits", [
    ("+7 (900) 123-45-67", "79001234567"), ("79001234567", "79001234567"),
    (79001234567, "79001234567"), ("+1 202.555.0101", "12025550101"),
])
def test_phone_is_reduced_to_digits(value, digits):
    assert tg_config.clean_phone(value) == digits


@pytest.mark.parametrize("value", ["", None, "+7900", "+7900abc4567", "7" * 16, "++79001234567"])
def test_bad_phone_is_refused(value):
    with pytest.raises(tg_config.ConfigError):
        tg_config.clean_phone(value)


def test_device_list_shipped_with_the_site_is_usable():
    pool = tg_config.load_pool()
    assert all(len(pool[k]) == len(set(pool[k])) for k in tg_config.POOL_KEYS)
    assert all("x64" in v for v in pool["app_version"])


def test_broken_device_list_is_an_error_not_a_default(tmp_path):
    bad = tmp_path / "pool.json"
    bad.write_text(json.dumps({"device": ["A"], "app_version": [], "sdk": ["W"],
                               "lang_pack": ["ru"], "system_lang_pack": ["ru-RU"]}))
    with pytest.raises(tg_config.ConfigError, match="app_version"):
        tg_config.load_pool(bad)
    with pytest.raises(tg_config.ConfigError):
        tg_config.load_pool(tmp_path / "missing.json")


def test_new_fingerprint_keeps_languages_consistent_and_changes_the_device():
    pool = {"device": ["A", "B"], "app_version": ["1"], "sdk": ["W"],
            "lang_pack": ["ru", "en"], "system_lang_pack": ["en-US", "ru-RU"]}
    for seed in range(30):
        fp = tg_config.new_fingerprint(pool, random.Random(seed), avoid={"device": "A"})
        assert fp["device"] == "B"
        assert fp["system_lang_pack"].lower().startswith(fp["lang_pack"])
    assert "lang_pack" not in tg_config.new_fingerprint(pool, random.Random(1), lang=False)


def test_new_fingerprint_replaces_the_device_and_nothing_else():
    fp = {"device": "NEW", "app_version": "7.0 x64", "sdk": "Windows 11 x64"}
    out = tg_config.apply_fingerprint(GOOD, fp)
    assert out["device"] == out["device_model"] == "NEW" and out["sdk"] == "Windows 11 x64"
    same = [k for k in GOOD if k not in ("device", "device_model", "app_version", "sdk")]
    assert all(out[k] == GOOD[k] for k in same) and list(out) == list(GOOD)
    assert GOOD["device"] == "OLD-PC"           # исходный словарь не тронут


def test_json_of_a_created_session_passes_the_same_check_as_an_uploaded_one():
    fp = tg_config.new_fingerprint(tg_config.load_pool(), random.Random(3))
    raw = tg_config.new_account("+7 900 123-45-67", "socks5://u:p@10.0.0.1:1080", fp)
    assert tg_config.problems(raw) == [] and raw["phone"] == "79001234567"
    assert raw["twoFA"] == ""


# --- замена файлов сессии (tg_store) -------------------------------------------------

def _staged(tmp_path, ready=True):
    """Аккаунт, у которого в `_new` лежит новая пара."""
    path = _client_dir(tmp_path)
    _session(tg_store.new_file(path, "session"), b"NEW")
    tg_config.write(tg_store.new_file(path, "json"), {**GOOD, "device": "NEW-PC"})
    if ready:
        tg_store.mark_ready(path)
    return path


def test_session_without_a_key_is_not_a_session(tmp_path):
    empty = tmp_path / "e.session"
    empty.write_bytes(b"")
    junk = tmp_path / "j.session"
    junk.write_bytes(b"not a database")
    nokey = tmp_path / "n.session"
    conn = sqlite3.connect(nokey)
    conn.execute("CREATE TABLE sessions (dc_id INTEGER, auth_key BLOB)")
    conn.execute("INSERT INTO sessions VALUES (2, NULL)")
    conn.commit()
    conn.close()
    assert not any(tg_store.session_key_ok(p) for p in (empty, junk, nokey, tmp_path / "no"))
    assert tg_store.session_key_ok(_session(tmp_path / "1.2.3 Имя #5% ok.session"))


def test_new_session_is_not_marked_ready_without_a_key_or_a_good_json(tmp_path):
    path = _client_dir(tmp_path)
    tg_store.new_dir(path).mkdir()
    tg_store.new_file(path, "session").write_bytes(b"")
    tg_config.write(tg_store.new_file(path, "json"), GOOD)
    with pytest.raises(tg_store.TgStoreError, match="ключа"):
        tg_store.mark_ready(path)
    _session(tg_store.new_file(path, "session"))
    tg_config.write(tg_store.new_file(path, "json"), {"device": "x"})
    with pytest.raises(tg_store.TgStoreError, match="JSON"):
        tg_store.mark_ready(path)
    assert not tg_store.swap_ready(path) and tg_store.finish_swap(path) is False


def test_nothing_is_swapped_until_the_new_session_is_marked_ready(tmp_path):
    path = _staged(tmp_path, ready=False)
    assert tg_store.finish_swap(path) is False
    assert _key(_files(path)[0]) == b"OLD"


def test_ready_session_replaces_the_old_one_and_the_old_file_is_kept(tmp_path):
    """Прежний файл ещё на месте — значит, из той сессии не вышли: в `_old`, не в никуда."""
    path = _staged(tmp_path)
    assert tg_store.finish_swap(path) is True
    session, cfg = _files(path)
    assert _key(session) == b"NEW" and json.loads(cfg.read_text("utf-8"))["device"] == "NEW-PC"
    assert not tg_store.new_dir(path).exists()
    kept = list((path / "_old").iterdir())
    assert len(kept) == 1 and _key(kept[0] / session.name) == b"OLD"
    assert json.loads((kept[0] / cfg.name).read_text("utf-8"))["device"] == "OLD-PC"
    assert tg_store.finish_swap(path) is False          # второй раз делать нечего


def test_swap_after_a_successful_logout_just_puts_the_new_pair_in_place(tmp_path):
    path = _staged(tmp_path)
    _files(path)[0].unlink()                 # выход из сессии стёр её файл
    assert tg_store.finish_swap(path) is True
    assert _key(_files(path)[0]) == b"NEW" and not (path / "_old").exists()


def test_swap_interrupted_halfway_is_finished_by_the_next_call(tmp_path):
    path = _staged(tmp_path)
    session, cfg = _files(path)
    session.unlink()
    tg_store.new_file(path, "json").replace(cfg)      # JSON переехал, сессия — ещё нет
    assert tg_store.swap_ready(path)
    assert tg_store.finish_swap(path) is True
    assert _key(session) == b"NEW" and not tg_store.new_dir(path).exists()


def test_uploading_a_session_by_hand_shelves_an_unfinished_renewal(tmp_path, monkeypatch):
    monkeypatch.setattr(tg_store, "STORAGE", tmp_path / "storage_tg")
    tg_store.save_client_files("рилликс", 2, NAME, {"session": b"S", "json": json.dumps(GOOD).encode()})
    path = tg_store.client_dir("рилликс", 2, NAME)
    _session(tg_store.new_file(path, "session"), b"NEW")
    tg_config.write(tg_store.new_file(path, "json"), GOOD)
    tg_store.mark_ready(path)
    tg_store.save_client_files("рилликс", 2, NAME, {"session": b"UPLOADED"})
    assert not tg_store.swap_ready(path) and _files(path)[0].read_bytes() == b"UPLOADED"
    shelved = [p for p in (path / "_old").iterdir() if p.name.endswith("-new")]
    assert len(shelved) == 1 and _key(shelved[0] / (NAME + ".session")) == b"NEW"


def test_refused_upload_does_not_touch_a_renewal_waiting_to_be_installed(tmp_path, monkeypatch):
    """Пустой файл отклоняется раньше, чем сайт что-либо трогает: иначе готовая новая
    сессия уехала бы в _old, а на её место так ничего и не легло бы."""
    monkeypatch.setattr(tg_store, "STORAGE", tmp_path / "storage_tg")
    tg_store.save_client_files("рилликс", 2, NAME, {"session": b"S", "json": json.dumps(GOOD).encode()})
    path = tg_store.client_dir("рилликс", 2, NAME)
    _session(tg_store.new_file(path, "session"), b"NEW")
    tg_config.write(tg_store.new_file(path, "json"), GOOD)
    tg_store.mark_ready(path)
    with pytest.raises(tg_store.TgStoreError, match="пустой"):
        tg_store.save_client_files("рилликс", 2, NAME, {"session": b""})
    with pytest.raises(tg_store.TgStoreError, match="неизвестный"):
        tg_store.save_client_files("рилликс", 2, NAME, {"session": b"X", "tdata": b"Y"})
    assert tg_store.swap_ready(path) and not (path / "_old").exists()
    assert _files(path)[0].read_bytes() == b"S"


# --- скрипт: подставные сессии -------------------------------------------------------

class _Me:
    def __init__(self, uid=7, username="ivan_old"):
        self.id, self.username, self.first_name, self.last_name = uid, username, "Иван", None
        self.premium, self.phone = False, "79001234567"


class World:
    """Telegram глазами скрипта: одна прежняя сессия и новые, сколько он их откроет.
    `fail` — что бросить из какого вызова (исключение или очередь исключений/None)."""

    def __init__(self, path: Path, password="old-pass", via="SentCodeTypeApp",
                 code_after=1, fail=None, new_id=7, logout=True):
        self.path, self.password, self.via = path, password, via
        self.code_after, self.new_id, self.logout = code_after, new_id, logout
        self.fail = dict(fail or {})
        self.log = []
        self.signed = set()              # файлы новых сессий, вошедших в аккаунт
        self.polls = 0

    def hit(self, name, *args):
        self.log.append((name, *args))
        exc = self.fail.get(name)
        if isinstance(exc, list):
            exc = exc.pop(0) if exc else None
        if exc:
            raise exc

    def names(self):
        return [c[0] for c in self.log]

    def old(self, session_path, cfg, timeout):
        self.old_cfg = cfg
        return _Old(self, Path(session_path))

    def new(self, session_path, cfg, timeout):
        self.new_cfg = cfg
        return _New(self, Path(session_path))


class _Old:
    def __init__(self, world, path):
        self.w, self.path = world, path

    async def connect(self): self.w.hit("old.connect")

    async def me(self):
        self.w.hit("old.me")
        return _Me()

    async def has_password(self):
        self.w.hit("old.has_password")
        return self.w.password is not None

    async def password_ok(self, password):
        self.w.hit("old.password_ok")
        return password == self.w.password

    async def last_service_id(self):
        self.w.hit("old.last_service_id")
        return 100

    async def find_code(self, after_id):
        self.w.hit("old.find_code", after_id)
        self.w.polls += 1
        return "54321" if self.w.code_after and self.w.polls >= self.w.code_after else None

    async def log_out(self):
        self.w.log.append(("old.log_out",))
        if self.w.logout:
            self.path.unlink()           # Telethon стирает файл завершённой сессии
        return self.w.logout

    async def disconnect(self): self.w.log.append(("old.disconnect",))


class _New:
    def __init__(self, world, path):
        self.w, self.path = world, path

    async def connect(self):
        self.w.hit("new.connect")
        if not self.path.exists():
            _session(self.path, b"NEW")

    async def send_code(self, phone):
        self.w.hit("new.send_code", phone)
        return self.w.via

    async def sign_in(self, phone, code):
        self.w.hit("new.sign_in", phone, code)
        if self.w.password is not None:
            raise _err("SessionPasswordNeededError")()
        self.w.signed.add(self.path)

    async def sign_in_password(self, password):
        self.w.hit("new.sign_in_password", password)
        self.w.signed.add(self.path)

    async def me(self):
        self.w.hit("new.me")
        if self.path not in self.w.signed:
            raise _err("AuthKeyUnregisteredError")()
        return _Me(self.w.new_id, "ivan_old")

    async def log_out(self):
        self.w.log.append(("new.log_out",))
        self.w.signed.discard(self.path)
        self.path.unlink(missing_ok=True)
        return True

    async def close(self): self.w.log.append(("new.close",))


@pytest.fixture
def mod(monkeypatch):
    module = _ops("tg_renew")
    monkeypatch.setattr(module, "CODE_TIMEOUT", 10.0)
    return module


def run(mod, monkeypatch, tmp_path, world=None, cfg=GOOD, **kw):
    """Прогон renew() над аккаунтом на диске. Вернёт (ответ | исключение, мир, папка)."""
    path = tmp_path / NAME
    if not path.exists():
        _client_dir(tmp_path, cfg)
    world = world or World(path, **kw)
    monkeypatch.setattr(mod, "open_old", world.old)
    monkeypatch.setattr(mod, "open_new", world.new)
    world.slept = []

    async def sleep(seconds):
        world.slept.append(seconds)

    session, cfg_path = _files(path)
    try:
        answer = asyncio.run(mod.renew(session, cfg_path, 5, sleep=sleep, rng=random.Random(1)))
    except Exception as exc:
        answer = exc
    return answer, world, path


def _json(path):
    return json.loads(_files(path)[1].read_text(encoding="utf-8"))


def _untouched(path):
    """Прежняя пара на месте, как была; недоделанной новой рядом нет."""
    return (_key(_files(path)[0]) == b"OLD" and _json(path) == GOOD
            and not tg_store.new_dir(path).exists())


def test_renewal_puts_a_new_session_in_place_and_keeps_everything_else(mod, monkeypatch, tmp_path):
    answer, w, path = run(mod, monkeypatch, tmp_path)
    assert answer["status"] == "ok" and answer["renewed"] is True and answer["user_id"] == 7
    assert "phone" not in answer
    assert _key(_files(path)[0]) == b"NEW"
    raw = _json(path)
    assert raw["device"] == raw["device_model"] != "OLD-PC"
    assert raw["sdk"] != "Windows 7" and raw["app_version"] != "5.0 x64"
    # язык, пароль, прокси, телефон и чужие поля продавца — прежние
    kept = [k for k in GOOD if k not in ("device", "device_model", "app_version", "sdk")]
    assert all(raw[k] == GOOD[k] for k in kept)
    assert not tg_store.new_dir(path).exists() and not (path / "_old").exists()
    # копия прежней пары сделана до начала
    backup = next((path / "_backup").iterdir())
    assert _key(backup / (NAME + ".session")) == b"OLD"
    # прежняя сессия открыта с прежним устройством, новая — с новым, обе через тот же прокси
    assert w.old_cfg["device"] == "OLD-PC" and w.new_cfg["device"] == raw["device"]
    assert w.new_cfg["proxy_attach"] == GOOD["proxy_attach"]
    assert ("new.sign_in", "+79001234567", "54321") in w.log
    assert ("new.sign_in_password", "old-pass") in w.log


PHONE = {**GOOD, "app_id": 6, "device": "Samsung SM-G998B", "device_model": "Samsung SM-G998B",
         "sdk": "SDK 31", "app_version": "10.2.3"}


def test_account_from_a_phone_keeps_its_device_and_still_gets_a_new_session(mod, monkeypatch, tmp_path):
    """Список устройств настольный. Телефону он дал бы «Android-приложение на Windows
    x64» — такого у настоящих клиентов не бывает. Отпечаток не трогаем, сессия новая."""
    answer, w, path = run(mod, monkeypatch, tmp_path, cfg=PHONE)
    assert answer["status"] == "ok" and answer["renewed"] is True
    assert "оставлены прежними" in answer["note"]
    assert _json(path) == PHONE and _key(_files(path)[0]) == b"NEW"
    assert w.new_cfg["device"] == "Samsung SM-G998B" and "old.log_out" in w.names()


def test_windows_account_gets_no_note_about_the_device(mod, monkeypatch, tmp_path):
    answer, w, path = run(mod, monkeypatch, tmp_path)
    assert answer["status"] == "ok" and "note" not in answer


def test_phone_account_interrupted_halfway_is_finished_with_the_same_device(mod, monkeypatch, tmp_path):
    answer, w, path = run(mod, monkeypatch, tmp_path, cfg=PHONE, password=None,
                          fail={"new.me": [None, ConnectionError("reset")]})
    assert answer["state"] == "network"
    w.log.clear()
    w.fail.clear()
    answer, w, path = run(mod, monkeypatch, tmp_path, world=w)
    assert answer["status"] == "ok" and "new.send_code" not in w.names()
    assert _json(path) == PHONE and "оставлены прежними" in answer["note"]


@pytest.mark.parametrize("sdk, desktop", [
    ("Windows 10 x64", True), ("windows 7", True), (" Windows 11", True),
    ("SDK 31", False), ("iOS 17.2", False), ("macOS 14.1", False), ("", False), (None, False),
])
def test_only_a_windows_json_counts_as_desktop(sdk, desktop):
    assert tg_config.desktop_system({"sdk": sdk}) is desktop


def test_old_session_is_ended_only_after_the_new_one_proved_alive(mod, monkeypatch, tmp_path):
    answer, w, path = run(mod, monkeypatch, tmp_path)
    names = w.names()
    out = names.index("old.log_out")
    assert names[:out].count("new.me") == 2 and names.index("new.close") < out
    assert max(w.slept) >= mod.SETTLE[0]         # новая сессия побыла на связи
    # и до запроса кода: жива ли прежняя, подходит ли пароль, открывается ли чат с кодами
    code = names.index("new.send_code")
    assert {"old.me", "old.password_ok", "old.last_service_id"} <= set(names[:code])


def test_json_of_the_new_session_exists_before_it_signs_in(mod, monkeypatch, tmp_path):
    seen = {}
    path = _client_dir(tmp_path)
    w = World(path)
    real = w.hit

    def hit(name, *args):
        if name == "new.send_code":
            seen["json"] = json.loads(tg_store.new_file(path, "json").read_text("utf-8"))
        real(name, *args)

    w.hit = hit
    answer, _w, _p = run(mod, monkeypatch, tmp_path, world=w)
    assert answer["status"] == "ok" and seen["json"]["twoFA"] == "old-pass"
    assert seen["json"]["device"] != "OLD-PC"


def test_device_comes_from_the_list_the_site_points_to(mod, monkeypatch, tmp_path):
    pool = tmp_path / "pool.json"
    pool.write_text(json.dumps({"device": ["MY-PC"], "app_version": ["9.9 x64"],
                                "sdk": ["Windows 11 x64"], "lang_pack": ["en"],
                                "system_lang_pack": ["en-US"]}), encoding="utf-8")
    path = _client_dir(tmp_path)
    world = World(path)
    monkeypatch.setattr(mod, "open_old", world.old)
    monkeypatch.setattr(mod, "open_new", world.new)

    async def sleep(_seconds):
        return None

    session, cfg_path = _files(path)
    answer = asyncio.run(mod.renew(session, cfg_path, 5, sleep=sleep, rng=random.Random(1),
                                   pool_path=pool))
    raw = _json(path)
    assert answer["status"] == "ok", answer
    assert raw["device"] == "MY-PC" and raw["app_version"] == "9.9 x64"
    assert raw["lang_pack"] == "ru"                 # языки аккаунта остаются прежними


def test_broken_device_list_leaves_the_account_untouched(mod, monkeypatch, tmp_path):
    bad = tmp_path / "pool.json"
    bad.write_text('{"device": []}', encoding="utf-8")
    path = _client_dir(tmp_path)
    world = World(path)
    monkeypatch.setattr(mod, "open_old", world.old)
    monkeypatch.setattr(mod, "open_new", world.new)
    session, cfg_path = _files(path)
    with pytest.raises(mod.ScriptError, match="не тронут"):
        asyncio.run(mod.renew(session, cfg_path, 5, pool_path=bad))
    _untouched(path)


def test_account_without_2fa_is_renewed_without_a_password(mod, monkeypatch, tmp_path):
    answer, w, path = run(mod, monkeypatch, tmp_path, password=None)
    assert answer["status"] == "ok" and "new.sign_in_password" not in w.names()


@pytest.mark.parametrize("cfg, world_password, said", [
    ({**GOOD, "twoFA": ""}, "real-pass", "в JSON его нет"),
    (GOOD, "another-pass", "не подходит"),
])
def test_2fa_that_cannot_be_passed_stops_before_the_code_is_requested(
        mod, monkeypatch, tmp_path, cfg, world_password, said):
    answer, w, path = run(mod, monkeypatch, tmp_path, cfg=cfg, password=world_password)
    assert isinstance(answer, Exception) and said in str(answer)
    assert "new.send_code" not in w.names() and "old.log_out" not in w.names()
    assert _key(_files(path)[0]) == b"OLD" and not tg_store.new_dir(path).exists()


def test_json_without_a_phone_stops_before_anything(mod, monkeypatch, tmp_path):
    cfg = {k: v for k, v in GOOD.items() if k != "phone"}
    answer, w, path = run(mod, monkeypatch, tmp_path, cfg=cfg)
    assert isinstance(answer, Exception) and answer.state == "config" and not w.log
    assert not (path / "_backup").exists()


def test_no_backup_no_renewal(mod, monkeypatch, tmp_path):
    def boom(_path):
        raise tg_store.TgStoreError("не удалось сделать резервную копию файлов: диск полон")

    monkeypatch.setattr(mod.tg_store, "backup_client", boom)
    answer, w, path = run(mod, monkeypatch, tmp_path)
    assert isinstance(answer, Exception) and "не тронут" in str(answer) and not w.log


def test_dead_old_session_is_found_before_the_code_is_requested(mod, monkeypatch, tmp_path):
    answer, w, path = run(mod, monkeypatch, tmp_path,
                          fail={"old.me": _err("AuthKeyUnregisteredError")()})
    assert isinstance(answer, Exception) and "new.send_code" not in w.names()
    assert _untouched(path)


def test_code_sent_by_sms_cannot_be_taken_from_the_old_session(mod, monkeypatch, tmp_path):
    answer, w, path = run(mod, monkeypatch, tmp_path, via="SentCodeTypeSms")
    assert answer["status"] == "error" and answer["stage"] == "steps"
    assert "по SMS" in answer["message"] and "Прежняя сессия на месте" in answer["message"]
    assert "new.sign_in" not in w.names() and "old.log_out" not in w.names()
    assert _untouched(path)


def test_code_that_never_arrives_leaves_the_old_session_alone(mod, monkeypatch, tmp_path):
    answer, w, path = run(mod, monkeypatch, tmp_path, code_after=0)
    assert answer["status"] == "error" and "не пришёл" in answer["message"]
    assert sum(w.slept) >= mod.CODE_TIMEOUT and "old.log_out" not in w.names()
    assert _untouched(path)


def test_only_a_message_newer_than_the_request_counts_as_the_code(mod):
    class Msg:
        def __init__(self, mid, text):
            self.id, self.message = mid, text

    class Client:
        box = [Msg(100, "Login code: 11111")]

        async def get_entity(self, who): return who

        async def get_messages(self, entity, limit):
            return list(self.box)[:limit]

    old = mod.Old(Client(), 5)

    async def go():
        base = await old.last_service_id()
        first = await old.find_code(base)
        Client.box = [Msg(102, "New login from Xiaomi 23021RAAEG"),
                      Msg(101, "Login code: 54321. Do not give this code to anyone"), *Client.box]
        return base, first, await old.find_code(base)

    assert asyncio.run(go()) == (100, None, "54321")


def test_flood_on_the_code_request_is_reported_as_flood(mod, monkeypatch, tmp_path):
    answer, w, path = run(mod, monkeypatch, tmp_path,
                          fail={"new.send_code": _err("FloodWaitError", seconds=900)()})
    assert answer["state"] == "flood" and answer["wait"] == 900 and answer["stage"] == "steps"
    assert _untouched(path)


@pytest.mark.parametrize("exc, said", [
    (_err("PhoneCodeInvalidError")(), "не принял код"),
    (_err("PhoneCodeExpiredError")(), "устарел"),
])
def test_rejected_code_leaves_the_old_session_alone(mod, monkeypatch, tmp_path, exc, said):
    answer, w, path = run(mod, monkeypatch, tmp_path, fail={"new.sign_in": exc})
    assert answer["status"] == "error" and said in answer["message"]
    assert "old.log_out" not in w.names() and _untouched(path)


def test_new_session_in_another_account_is_logged_out_and_dropped(mod, monkeypatch, tmp_path):
    answer, w, path = run(mod, monkeypatch, tmp_path, new_id=8)
    assert answer["status"] == "error" and "другой аккаунт" in answer["message"]
    assert "new.log_out" in w.names() and "old.log_out" not in w.names()
    assert _untouched(path)


def test_new_session_dropped_by_telegram_right_away_stops_the_whole_job(mod, monkeypatch, tmp_path):
    """Сессия не пережила паузу — прежняя ещё жива, и это спасает аккаунт. Сайту
    говорим не «аккаунт не действует», а «остановить задачу»."""
    answer, w, path = run(mod, monkeypatch, tmp_path, password=None,
                          fail={"new.me": [None, _err("AuthKeyUnregisteredError")()]})
    assert answer["status"] == "error" and answer["state"] == "error" and answer["halt"] is True
    assert "сбросил" in answer["message"] and "old.log_out" not in w.names()
    assert _key(_files(path)[0]) == b"OLD" and not tg_store.new_dir(path).exists()


def test_connection_lost_after_sign_in_keeps_the_new_session_for_the_next_run(mod, monkeypatch, tmp_path):
    answer, w, path = run(mod, monkeypatch, tmp_path, password=None,
                          fail={"new.me": [None, ConnectionError("reset")]})
    assert answer["state"] == "network" and "_new" in answer["message"]
    assert "old.log_out" not in w.names() and "new.log_out" not in w.names()
    assert _key(_files(path)[0]) == b"OLD"
    assert _key(tg_store.new_file(path, "session")) == b"NEW" and not tg_store.swap_ready(path)

    # следующий запуск: код не запрашивается, вошедшая сессия доводится до конца
    w.log.clear()
    w.fail.clear()
    answer, w, path = run(mod, monkeypatch, tmp_path, world=w)
    assert answer["status"] == "ok" and "new.send_code" not in w.names()
    assert _key(_files(path)[0]) == b"NEW" and not tg_store.new_dir(path).exists()


def test_timeout_on_sign_in_is_not_taken_for_a_failure(mod, monkeypatch, tmp_path):
    """Ответа на вход нет — он мог и пройти. Файл новой сессии не стираем; следующий
    запуск спросит у Telegram и, раз вход не прошёл, начнёт заново."""
    answer, w, path = run(mod, monkeypatch, tmp_path, password=None,
                          fail={"new.sign_in": asyncio.TimeoutError()})
    assert answer["state"] == "network" and tg_store.new_file(path, "session").exists()
    w.log.clear()
    w.fail.clear()
    answer, w, path = run(mod, monkeypatch, tmp_path, world=w)
    assert answer["status"] == "ok" and w.names().count("new.send_code") == 1


def test_leftover_that_cannot_be_asked_about_is_not_deleted(mod, monkeypatch, tmp_path):
    path = _client_dir(tmp_path)
    _session(tg_store.new_file(path, "session"), b"LEFT")
    tg_config.write(tg_store.new_file(path, "json"), GOOD)
    answer, w, path = run(mod, monkeypatch, tmp_path, fail={"new.connect": ConnectionError("x")})
    assert answer["state"] == "network" and "new.send_code" not in w.names()
    assert _key(tg_store.new_file(path, "session")) == b"LEFT"


def test_connection_lost_on_the_2fa_password_keeps_the_new_session(mod, monkeypatch, tmp_path):
    """Пароль мог дойти до Telegram, а ответ — нет. Стереть файл значило бы оставить
    на аккаунте вход без файла и запросить второй код подряд."""
    answer, w, path = run(mod, monkeypatch, tmp_path,
                          fail={"new.sign_in_password": asyncio.TimeoutError()})
    assert answer["state"] == "network" and answer["stage"] == "steps"
    assert "_new" in answer["message"] and tg_store.new_file(path, "session").exists()
    assert _key(_files(path)[0]) == b"OLD" and "old.log_out" not in w.names()


def test_leftover_is_finished_with_the_json_as_it_is_now(mod, monkeypatch, tmp_path):
    """Между запусками аккаунту сменили прокси. От прошлого запуска берётся только
    отпечаток: иначе его старый JSON встал бы на место и затёр правку."""
    answer, w, path = run(mod, monkeypatch, tmp_path, password=None,
                          fail={"new.me": [None, ConnectionError("reset")]})
    assert answer["state"] == "network"
    left = json.loads(tg_store.new_file(path, "json").read_text("utf-8"))
    fresh = {**GOOD, "proxy_attach": "10.9.9.9:9000:new:pass", "spamblock": "until 2027"}
    _files(path)[1].write_text(json.dumps(fresh, ensure_ascii=False), encoding="utf-8")
    w.log.clear()
    w.fail.clear()
    answer, w, path = run(mod, monkeypatch, tmp_path, world=w)
    assert answer["status"] == "ok" and "new.send_code" not in w.names()
    now = _json(path)
    assert now["proxy_attach"] == "10.9.9.9:9000:new:pass" and now["spamblock"] == "until 2027"
    assert now["device"] == left["device"] != "OLD-PC" and now["sdk"] == left["sdk"]
    assert "10.9.9.9" in str(w.new_cfg)             # и подключалась она уже через него


def test_leftover_with_an_unreadable_json_is_shelved_not_deleted(mod, monkeypatch, tmp_path):
    path = _client_dir(tmp_path)
    _session(tg_store.new_file(path, "session"), b"LEFT")
    tg_store.new_file(path, "json").write_text("{не json", encoding="utf-8")
    answer, w, path = run(mod, monkeypatch, tmp_path)
    assert answer["status"] == "ok" and w.names().count("new.send_code") == 1
    shelved = [p for p in (path / "_old").iterdir() if p.name.endswith("-new")]
    assert len(shelved) == 1 and _key(shelved[0] / (NAME + ".session")) == b"LEFT"


def test_cleanup_that_fails_is_not_reported_as_an_untouched_account(mod, monkeypatch, tmp_path):
    """Код уже запрошен. Занятый файл при уборке не превращает итог в «аккаунт не
    тронут» — и останавливает задачу: что на диске, должен посмотреть человек."""
    real, calls = tg_store.drop_new, []

    def flaky(client_path):
        calls.append(client_path)
        if len(calls) > 1:
            raise PermissionError("файл занят другим процессом")
        return real(client_path)

    monkeypatch.setattr(tg_store, "drop_new", flaky)
    answer, w, path = run(mod, monkeypatch, tmp_path, new_id=8)
    assert answer["stage"] == "steps" and answer["halt"] is True
    assert "другой аккаунт" in answer["message"] and "_new" in answer["message"]
    assert _key(_files(path)[0]) == b"OLD"


def test_unexpected_failure_after_the_checks_is_not_called_untouched(mod, monkeypatch, tmp_path):
    async def boom(*args, **kwargs):
        raise RuntimeError("такого не ждали")

    monkeypatch.setattr(mod, "steps", boom)
    answer, w, path = run(mod, monkeypatch, tmp_path)
    assert answer["stage"] == "steps" and answer["halt"] is True
    assert "такого не ждали" in answer["message"] and w.names()[-1] == "old.disconnect"


def test_old_session_that_would_not_log_out_is_kept_not_erased(mod, monkeypatch, tmp_path):
    answer, w, path = run(mod, monkeypatch, tmp_path, logout=False)
    assert answer["status"] == "error" and answer["state"] == "partial" and answer["renewed"]
    assert "_old" in answer["message"]
    assert _key(_files(path)[0]) == b"NEW" and _json(path)["device"] != "OLD-PC"
    kept = next((path / "_old").iterdir())
    assert _key(kept / (NAME + ".session")) == b"OLD"
    assert json.loads((kept / (NAME + ".json")).read_text("utf-8")) == GOOD


def test_swap_that_fails_leaves_the_ready_session_to_be_installed_later(mod, monkeypatch, tmp_path):
    real = tg_store.finish_swap

    def boom(_path):
        raise tg_store.TgStoreError("не удалось поставить новую сессию на место: файл занят")

    monkeypatch.setattr(mod.tg_store, "finish_swap", boom)
    answer, w, path = run(mod, monkeypatch, tmp_path)
    assert answer["status"] == "error" and answer["renewed"] and "_new" in answer["message"]
    assert tg_store.swap_ready(path) and not _files(path)[0].exists()   # из прежней вышли
    # любое следующее обращение к аккаунту ставит новую пару на место
    monkeypatch.setattr(mod.tg_store, "finish_swap", real)
    session = mod.tg_common.session_arg(str(_files(path)[0]))
    lock = mod.tg_common.hold_session(session)
    lock.release()
    assert _key(session) == b"NEW" and not tg_store.new_dir(path).exists()


def test_missing_session_without_a_pending_swap_is_still_an_error(mod, tmp_path):
    path = _client_dir(tmp_path)
    _files(path)[0].unlink()
    with pytest.raises(mod.tg_common.ScriptError) as info:
        mod.tg_common.session_arg(str(_files(path)[0]))
    assert info.value.state == "files"


def _cli(mod, monkeypatch, capsys, tmp_path, world):
    path = tmp_path / NAME
    if not path.exists():
        _client_dir(tmp_path)
    monkeypatch.setattr(mod, "open_old", world.old)
    monkeypatch.setattr(mod, "open_new", world.new)
    monkeypatch.setattr(mod, "SETTLE", (0, 0))
    monkeypatch.setattr(mod, "SHORT_PAUSE", (0, 0))
    monkeypatch.setattr(mod, "CODE_POLL", (0.01, 0.01))
    monkeypatch.setattr(tg_lock, "lock_dir", lambda: tmp_path / "locks")
    monkeypatch.setattr(sys, "argv", ["tg_renew.py", "--session", str(_files(path)[0])])
    code = mod.main()
    return code, json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_cli_answers_one_json_line(mod, monkeypatch, capsys, tmp_path):
    path = _client_dir(tmp_path)
    code, out = _cli(mod, monkeypatch, capsys, tmp_path, World(path))
    assert code == 0 and out["status"] == "ok" and out["renewed"] is True


def test_cli_marks_a_failure_before_the_code_request_as_untouched(mod, monkeypatch, capsys, tmp_path):
    path = _client_dir(tmp_path)
    world = World(path, fail={"old.me": _err("UserDeactivatedBanError")()})
    code, out = _cli(mod, monkeypatch, capsys, tmp_path, world)
    assert code == 1 and out["state"] == "banned" and out["stage"] == "preflight"


def test_cli_does_not_open_a_session_another_process_holds(mod, monkeypatch, capsys, tmp_path):
    path = _client_dir(tmp_path)
    monkeypatch.setattr(tg_lock, "lock_dir", lambda: tmp_path / "locks")
    other = tg_lock.session_lock(_files(path)[0])
    assert other.acquire()
    try:
        world = World(path)
        code, out = _cli(mod, monkeypatch, capsys, tmp_path, world)
    finally:
        other.release()
    assert code == 1 and out["state"] == "busy" and not world.log
    assert not (path / "_backup").exists()


def test_real_telethon_has_everything_the_script_calls():
    """Названия типов доставки кода и методы клиента — по именам; опечатка всплыла бы
    только на живом аккаунте. Сверяем с настоящей библиотекой, если она есть."""
    telethon = pytest.importorskip("telethon")
    module = _ops("tg_renew")
    from telethon.tl.types import auth
    assert all(hasattr(auth, name) for name in module.VIA)
    for method in ("send_code_request", "sign_in", "log_out", "get_entity", "get_messages"):
        assert callable(getattr(telethon.TelegramClient, method))
    from telethon import errors
    for name in ("SessionPasswordNeededError", "PhoneCodeInvalidError", "PhoneCodeExpiredError"):
        assert hasattr(errors, name)


# --- очередь: задача «пересоздание» --------------------------------------------------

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


def _account(gid, name, check=None):
    status, error = tg_store.save_client_files(
        "рилликс", 2, name, {"session": b"S", "json": json.dumps(GOOD).encode()})
    with db.connect() as conn:
        cid = db.tg_upsert_client(conn, gid, name, status, error)
        if check:
            db.tg_set_check(conn, cid, check, "так сказала прошлая проверка")
    return cid


class ByName(dict):
    """Свой ответ скрипта для каждого аккаунта: {имя: ответ}."""


def _script(answers):
    calls = []

    def fake(cmd, **kw):
        session = Path(cmd[cmd.index("--session") + 1])
        calls.append({"cmd": cmd, "name": session.stem, "input": kw.get("input"),
                      "timeout": kw.get("timeout")})
        answer = answers[session.stem] if isinstance(answers, ByName) else answers
        return subprocess.CompletedProcess(cmd, 0, json.dumps(answer), "")

    fake.calls = calls
    return fake


def _renewed(**extra):
    return {"status": "ok", "state": "alive", "renewed": True, "user_id": 7,
            "username": "ivan", "first_name": "Иван", "last_name": "", "premium": False, **extra}


def _job(ids):
    with db.connect() as conn:
        return db.tg_job_create(
            conn, "renew", [(i, db.tg_get_client(conn, i)["name"]) for i in ids], by="999")


def _run(answers):
    script = _script(answers)
    assert tg_jobs.Runner(run=script, pause=lambda kind: 0).run_next() is True
    return script


def _state(job_id):
    with db.connect() as conn:
        return db.tg_job_get(conn, job_id), {i["name"]: i for i in db.tg_job_items(conn, job_id)}


def _client(cid):
    with db.connect() as conn:
        return db.tg_get_client(conn, cid)


def test_renew_job_runs_the_renew_script_and_records_the_result(env):
    cid = _account(env, "1.2.1 Иван")
    job = _job([cid])
    script = _run(_renewed())
    call = script.calls[0]
    assert Path(call["cmd"][1]).name == "tg_renew.py" and call["input"] is None
    assert call["timeout"] == tg_jobs.KINDS["renew"].timeout
    state, items = _state(job)
    assert state["status"] == "done" and items["1.2.1 Иван"]["status"] == "ok"
    assert items["1.2.1 Иван"]["result"]["renewed"] is True
    c = _client(cid)
    assert c["check_state"] == "alive" and json.loads(c["tg_info"])["username"] == "ivan"


def test_old_session_left_logged_in_is_shown_as_a_problem_but_the_account_is_alive(env):
    cid = _account(env, "1.2.1 Иван")
    job = _job([cid])
    _run(_renewed(status="error", state="partial", stage="steps",
                  message="новая сессия установлена, но прежнюю завершить не удалось"))
    state, items = _state(job)
    assert state["status"] == "done" and items["1.2.1 Иван"]["status"] == "failed"
    assert items["1.2.1 Иван"]["result"]["renewed"] is True
    assert _client(cid)["check_state"] == "alive"


def test_failed_attempt_does_not_overwrite_what_is_known_about_the_installed_session(env):
    """Код не пришёл, нет связи — прежняя сессия на месте, и прошлый итог её проверки в силе."""
    a, b = _account(env, "1.2.1 Иван", check="alive"), _account(env, "1.2.2 Пётр", check="alive")
    job = _job([a, b])
    script = _run(ByName({
        "1.2.1 Иван": {"status": "error", "state": "error", "stage": "steps",
                       "message": "код входа не пришёл. Прежняя сессия на месте"},
        "1.2.2 Пётр": _renewed()}))
    state, items = _state(job)
    assert state["status"] == "done" and len(script.calls) == 2      # задача пошла дальше
    assert items["1.2.1 Иван"]["status"] == "failed"
    assert _client(a)["check_state"] == "alive"


@pytest.mark.parametrize("answer, recorded", [
    ({"status": "error", "state": "flood", "stage": "steps", "wait": 900,
      "message": "Telegram просит подождать 900 с. Прежняя сессия на месте"}, "flood"),
    ({"status": "error", "state": "error", "stage": "steps", "halt": True,
      "message": "Telegram сбросил новую сессию сразу после входа. Прежняя сессия на месте"}, "alive"),
    ({"status": "error", "state": "banned", "stage": "preflight", "message": "аккаунт заблокирован"},
     "banned"),
])
def test_flood_ban_or_a_dropped_new_session_stops_the_whole_job(env, answer, recorded):
    a, b, c = (_account(env, n, check="alive") for n in ("1.2.1 Иван", "1.2.2 Пётр", "1.2.3 Олег"))
    job = _job([a, b, c])
    script = _run(ByName({"1.2.1 Иван": _renewed(), "1.2.2 Пётр": answer, "1.2.3 Олег": _renewed()}))
    state, items = _state(job)
    assert state["status"] == "halted" and [x["name"] for x in script.calls] == ["1.2.1 Иван", "1.2.2 Пётр"]
    assert items["1.2.3 Олег"]["status"] == "skipped"
    assert "1.2.2 Пётр" in items["1.2.3 Олег"]["result"]["message"]
    assert _client(b)["check_state"] == recorded
    with db.connect() as conn:
        assert db.tg_busy_clients(conn) == set()


# --- сайт: постановка задачи ---------------------------------------------------------

def _hdr(chat):
    return {"X-Telegram-Init-Data": webauth.build_init_data(TOKEN, {"id": chat})}


@pytest.fixture
def site(env, monkeypatch):
    monkeypatch.setattr(tg_jobs, "runner", tg_jobs.Runner(run=_script(_renewed()), pause=lambda k: 0))
    return TestClient(webapp.app, base_url="https://testserver")


def test_renew_is_queued_for_working_accounts_only(site, env):
    a = _account(env, "1.2.1 Иван", check="alive")
    b = _account(env, "1.2.2 Пётр", check="dead")
    c = _account(env, "1.2.3 Олег")                       # не проверяли — берём
    r = site.post("/api/tg/jobs", json={"kind": "renew", "client_ids": [a, b, c]}, headers=_hdr("999"))
    assert r.status_code == 200, r.text
    assert r.json()["total"] == 2 and r.json()["skipped_unfit"] == 1
    _state_, items = _state(r.json()["id"])
    assert set(items) == {"1.2.1 Иван", "1.2.3 Олег"}


def test_renew_of_only_dead_accounts_is_refused_with_the_reason(site, env):
    b = _account(env, "1.2.2 Пётр", check="banned")
    r = site.post("/api/tg/jobs", json={"kind": "renew", "client_ids": [b]}, headers=_hdr("999"))
    assert r.status_code == 400 and "не работают" in r.json()["detail"]


def test_check_still_takes_dead_accounts(site, env):
    b = _account(env, "1.2.2 Пётр", check="dead")
    r = site.post("/api/tg/jobs", json={"kind": "check", "client_ids": [b]}, headers=_hdr("999"))
    assert r.status_code == 200 and r.json()["total"] == 1 and r.json()["skipped_unfit"] == 0


def test_setup_cannot_be_queued_without_its_plan(site, env):
    a = _account(env, "1.2.1 Иван")
    r = site.post("/api/tg/jobs", json={"kind": "setup", "client_ids": [a]}, headers=_hdr("999"))
    assert r.status_code == 400


def test_employee_cannot_start_a_renewal(site, env):
    a = _account(env, "1.2.1 Иван")
    r = site.post("/api/tg/jobs", json={"kind": "renew", "client_ids": [a]}, headers=_hdr("55"))
    assert r.status_code == 403
