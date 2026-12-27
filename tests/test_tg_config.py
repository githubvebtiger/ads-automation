"""Общий разбор JSON аккаунта и строки прокси (tg_config) и скрипт получения кода.

Здесь собраны случаи, на которых раньше один и тот же файл проходил в одной
программе и падал в другой: поле под другим названием, прокси в виде адреса,
шестизначный код. Telegram не трогаем — вместо клиента подставляется заглушка.
"""

import asyncio
import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tg import tg_config

# JSON в том виде, в каком его отдаёт продавец: язык системы назван
# system_lang_code, есть оба названия языка приложения и куча посторонних полей.
SELLER = {
    "app_id": 2040, "app_hash": "0123456789abcdef", "sdk": "Windows 10 x64",
    "device": "OptiPlex 7050", "app_version": "7.4.4 x64",
    "lang_code": "en", "system_lang_code": "en-US", "lang_pack": "en",
    "twoFA": "pw", "id": 1, "phone": "70000000000", "username": None,
    "is_premium": False, "first_name": "Cheryl", "spamblock": "free",
    "register_time": 1623531822, "proxy_attach": "10.0.0.1:8000:login:secret",
}


def _write(tmp_path, data, name="a.json", bom=False):
    path = tmp_path / name
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                    encoding="utf-8-sig" if bom else "utf-8")
    return path


# --- названия полей --------------------------------------------------------------

def test_seller_json_is_usable_as_is():
    """Тот самый файл, на котором падал модуль проверки: system_lang_pack нет."""
    assert "system_lang_pack" not in SELLER
    assert tg_config.problems(SELLER) == []
    cfg = tg_config.resolve(SELLER)
    assert cfg["system_lang_pack"] == "en-US" and cfg["lang_pack"] == "en"
    assert tg_config.client_kwargs(cfg) == {
        "device_model": "OptiPlex 7050", "system_version": "Windows 10 x64",
        "app_version": "7.4.4 x64", "lang_code": "en", "system_lang_code": "en-US"}


def test_api_id_and_api_hash_are_accepted():
    raw = {k: v for k, v in SELLER.items() if k not in ("app_id", "app_hash")}
    raw.update(api_id="2040", api_hash="hash")
    assert tg_config.problems(raw) == []
    assert tg_config.credentials(tg_config.resolve(raw)) == (2040, "hash")


def test_device_model_is_accepted():
    raw = {k: v for k, v in SELLER.items() if k != "device"}
    raw["device_model"] = "Dell"
    assert tg_config.resolve(raw)["device"] == "Dell"
    assert tg_config.problems(raw) == []


def test_app_type_in_lang_pack_is_not_sent_as_language():
    """У части продавцов lang_pack — тип приложения, а язык лежит в lang_code."""
    raw = dict(SELLER, lang_pack="tdesktop", lang_code="ru")
    assert tg_config.resolve(raw)["lang_pack"] == "ru"
    assert tg_config.problems(raw) == []
    assert tg_config.additions(raw) == {"system_lang_pack": "en-US"}   # lang_pack не трогаем


def test_app_type_without_lang_code_keeps_working_but_is_flagged():
    """Такой аккаунт уже работал — отказывать ему нельзя, но сказать об этом надо."""
    raw = {k: v for k, v in SELLER.items() if k != "lang_code"}
    raw["lang_pack"] = "android"
    assert tg_config.problems(raw) == []
    assert tg_config.resolve(raw)["lang_pack"] == "android"
    assert "тип приложения" in tg_config.warnings(raw)[0]
    assert tg_config.warnings(SELLER) == []
    assert tg_config.warnings(dict(SELLER, lang_pack="tdesktop", lang_code="ru")) == []


@pytest.mark.parametrize("gone, said", [
    (("system_lang_code",), "язык системы"),
    (("lang_code", "lang_pack"), "язык приложения"),
    (("proxy_attach",), "прокси"),
    (("app_hash",), "app_hash"),
])
def test_missing_field_is_named_in_plain_words(gone, said):
    raw = {k: v for k, v in SELLER.items() if k not in gone}
    found = tg_config.problems(raw)
    assert len(found) == 1 and said in found[0]


@pytest.mark.parametrize("empty", [None, "", "   "])
def test_null_and_blank_count_as_missing(empty):
    raw = dict(SELLER, system_lang_code=empty)
    assert "язык системы" in tg_config.problems(raw)[0]


def test_language_is_never_invented(tmp_path):
    """Языка системы нет ни под одним названием — стоп, а не подстановка en-US."""
    raw = {k: v for k, v in SELLER.items() if k != "system_lang_code"}
    assert "system_lang_pack" not in tg_config.additions(raw)
    assert tg_config.resolve(raw).get("system_lang_pack") is None
    with pytest.raises(tg_config.ConfigError, match="язык системы"):
        tg_config.load(_write(tmp_path, raw))


@pytest.mark.parametrize("bad", ["abc", 0, -5, 1.5e400])
def test_app_id_must_be_a_positive_number(bad):
    assert "app_id" in "; ".join(tg_config.problems(dict(SELLER, app_id=bad)))


# --- дописывание в файл ----------------------------------------------------------

def test_fill_adds_the_missing_name_and_keeps_everything_else(tmp_path):
    path = _write(tmp_path, SELLER)
    assert tg_config.fill_file(path) == ["system_lang_pack"]
    after = json.loads(path.read_text(encoding="utf-8"))
    assert after["system_lang_pack"] == "en-US"
    assert {k: after[k] for k in SELLER} == SELLER          # чужие поля целы
    assert list(after)[:len(SELLER)] == list(SELLER)        # и стоят в прежнем порядке
    assert not list(tmp_path.glob("*.part"))


def test_fill_is_idempotent(tmp_path):
    path = _write(tmp_path, SELLER)
    tg_config.fill_file(path)
    stamp = path.read_bytes()
    assert tg_config.fill_file(path) == []
    assert path.read_bytes() == stamp


def test_fill_does_not_overwrite_a_filled_field(tmp_path):
    path = _write(tmp_path, dict(SELLER, system_lang_pack="ru-RU"))
    assert tg_config.fill_file(path) == []
    assert json.loads(path.read_text(encoding="utf-8"))["system_lang_pack"] == "ru-RU"


def test_fill_replaces_an_empty_field(tmp_path):
    path = _write(tmp_path, dict(SELLER, system_lang_pack=""))
    assert tg_config.fill_file(path) == ["system_lang_pack"]


def test_bom_is_not_an_error(tmp_path):
    path = _write(tmp_path, SELLER, bom=True)
    assert tg_config.load(path)["system_lang_pack"] == "en-US"


@pytest.mark.parametrize("body, said", [("{oops", "повреждён"), ("[1, 2]", "объектом")])
def test_broken_json_is_explained(tmp_path, body, said):
    path = tmp_path / "a.json"
    path.write_text(body, encoding="utf-8")
    with pytest.raises(tg_config.ConfigError, match=said):
        tg_config.read(path)
    assert tg_config.fill_file_quiet(path) == []            # и не роняет вызывающего
    assert path.read_text(encoding="utf-8") == body


def test_missing_file_is_explained(tmp_path):
    with pytest.raises(tg_config.ConfigError, match="не найден"):
        tg_config.read(tmp_path / "нет.json")


# --- прокси ----------------------------------------------------------------------

@pytest.mark.parametrize("text, expect", [
    ("10.0.0.1:8000", ("socks5", "10.0.0.1", 8000, None, None)),
    ("10.0.0.1:8000:u:p", ("socks5", "10.0.0.1", 8000, "u", "p")),
    ("10.0.0.1:8000:u:p:a:ss", ("socks5", "10.0.0.1", 8000, "u", "p:a:ss")),
    ("10.0.0.1:8000:u:p@ss", ("socks5", "10.0.0.1", 8000, "u", "p@ss")),
    ("socks5:10.0.0.1:8000:u:p", ("socks5", "10.0.0.1", 8000, "u", "p")),
    ("http:10.0.0.1:8000", ("http", "10.0.0.1", 8000, None, None)),
    ("u:p@10.0.0.1:8000", ("socks5", "10.0.0.1", 8000, "u", "p")),
    ("u:p#q/z@host.example:1080", ("socks5", "host.example", 1080, "u", "p#q/z")),
    ("socks5://u:p%40x@10.0.0.1:8000", ("socks5", "10.0.0.1", 8000, "u", "p@x")),
    ("socks5h://10.0.0.1:8000/", ("socks5", "10.0.0.1", 8000, None, None)),
    ("socks4://10.0.0.1:5", ("socks4", "10.0.0.1", 5, None, None)),
    ("HTTP://u:p@10.0.0.1:3128", ("http", "10.0.0.1", 3128, "u", "p")),
    ("  10.0.0.1:8000  ", ("socks5", "10.0.0.1", 8000, None, None)),
])
def test_every_proxy_spelling_is_understood(text, expect):
    got = tg_config.parse_proxy(text)
    assert (got["proxy_type"], got["addr"], got["port"],
            got.get("username"), got.get("password")) == expect
    assert got["rdns"] is True                      # имена резолвит прокси, не сервер


@pytest.mark.parametrize("text", ["", "abc", "10.0.0.1:x", "ftp://10.0.0.1:1",
                                  "https://10.0.0.1:1", "10.0.0.1:70000",
                                  "socks5://10.0.0.1", "login:TOPSECRET:10.0.0.1:8000"])
def test_bad_proxy_is_refused_without_echoing_it(text):
    """Строка прокси — это логин и пароль. Ошибку увидит сотрудник."""
    with pytest.raises(tg_config.ConfigError) as err:
        tg_config.parse_proxy(text)
    assert "TOPSECRET" not in str(err.value) and "10.0.0.1" not in str(err.value)


def test_bad_proxy_in_json_is_a_problem_without_the_secret():
    found = tg_config.problems(dict(SELLER, proxy_attach="login:TOPSECRET:10.0.0.1:8000"))
    assert len(found) == 1 and found[0].startswith("прокси:") and "TOPSECRET" not in found[0]


def test_label_never_shows_credentials():
    label = tg_config.proxy_label(tg_config.parse_proxy("10.0.0.1:8000:login:TOPSECRET"))
    assert label == "socks5 10.0.0.1:8000"


# --- код -------------------------------------------------------------------------

@pytest.mark.parametrize("text, code", [
    ("Login code: 12345. Do not give this code to anyone", "12345"),
    ("Код для входа в Telegram: 654321.", "654321"),
    ("**Login code:** 01234", "01234"),
    ("Звоните +79030543758", None),
    ("1234 и 1234567", None),
    # цифры внутри слова — модель телефона из уведомления о входе, а не код
    ("New login. Device: Xiaomi 23021RAAEG", None),
    ("Redmi 220333QAG", None),
    ("SM-A51234, код 12345", "12345"),
    ("", None), (None, None),
])
def test_code_is_five_or_six_digits_and_not_part_of_a_number(text, code):
    assert tg_config.find_code(text) == code


# --- скрипт получения кода (ops/get_code.py) с подставным клиентом ---------------

def _load_script():
    path = Path(__file__).resolve().parent.parent / "ops" / "get_code.py"
    spec = importlib.util.spec_from_file_location("get_code_under_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module          # dataclass ищет свой модуль по имени
    spec.loader.exec_module(module)
    # Клиент в этих тестах подставной и в сеть не ходит: настоящая библиотека прокси
    # ему не нужна. Сам отказ без неё проверяется отдельным тестом ниже.
    module.proxy_check, module.require_proxy_support = module.require_proxy_support, lambda: None
    return module


def test_code_script_refuses_to_connect_without_the_proxy_library(monkeypatch):
    """Без python-socks Telethon молча подключился бы с адреса сервера, мимо прокси."""
    script = _load_script()
    monkeypatch.setitem(sys.modules, "python_socks", None)       # импорт даст ImportError
    with pytest.raises(script.ScriptError, match="python-socks"):
        script.proxy_check()
    monkeypatch.setitem(sys.modules, "python_socks", type(sys)("python_socks"))
    script.proxy_check()                                         # библиотека есть — молчит


class _Msg:
    def __init__(self, id, text):
        self.id, self.text, self.date = id, text, datetime.now(timezone.utc)


class _FakeClient:
    made = []

    def __init__(self, session, api_id, api_hash, **kwargs):
        self.args, self.kwargs = (session, api_id, api_hash), kwargs
        self.inbox = [_Msg(7, "Login code: 654321. Do not give it to anyone")]
        self.closed = False
        _FakeClient.made.append(self)

    async def connect(self): pass
    async def get_entity(self, who): return who
    async def get_messages(self, entity, limit=1): return self.inbox[:limit]
    async def disconnect(self): self.closed = True

    async def __call__(self, request):          # прямой запрос «кто я»
        return [type("Me", (), {"username": "u", "id": 1})()]


@pytest.fixture
def script(monkeypatch):
    module = _load_script()
    _FakeClient.made = []
    monkeypatch.setattr(module, "TelegramClient", _FakeClient)
    monkeypatch.setattr(module, "self_request", lambda: "who-am-i")   # telethon тут нет
    return module


def _settings(script, tmp_path, data):
    session = tmp_path / "1.2.3 Иван.session"
    session.write_bytes(b"x")
    _write(tmp_path, data, "1.2.3 Иван.json")
    return script.RunSettings(session_path=session, json_path=None, connect_timeout=5,
                              flood_sleep_threshold=0, polling_timeout=1,
                              polling_interval=0.01, max_code_age=120)


def test_script_reads_seller_json_and_a_six_digit_code(script, tmp_path):
    raw = dict(SELLER, proxy_attach="socks5://login:secret@10.0.0.1:8000")
    code = asyncio.run(script.get_code_from_telegram(_settings(script, tmp_path, raw)))
    assert code == "654321"
    client = _FakeClient.made[0]
    assert client.args[1:] == (2040, "0123456789abcdef")
    assert client.kwargs["system_lang_code"] == "en-US" and client.kwargs["lang_code"] == "en"
    assert client.kwargs["proxy"] == {"proxy_type": "socks5", "addr": "10.0.0.1", "port": 8000,
                                      "rdns": True, "username": "login", "password": "secret"}
    assert client.closed


def test_script_never_connects_without_a_proxy(script, tmp_path):
    raw = {k: v for k, v in SELLER.items() if k != "proxy_attach"}
    with pytest.raises(script.ScriptError, match="прокси"):
        asyncio.run(script.get_code_from_telegram(_settings(script, tmp_path, raw)))
    assert _FakeClient.made == []


def test_script_reports_no_code_as_an_error_not_success(script, tmp_path, monkeypatch, capsys):
    """Кода нет — это ошибка с кодом возврата 1, а не «успешно» с пустым ответом."""
    settings = _settings(script, tmp_path, SELLER)

    class Silent(_FakeClient):
        async def get_messages(self, entity, limit=1): return []

    monkeypatch.setattr(script, "TelegramClient", Silent)
    monkeypatch.setattr("sys.argv", ["get_code.py", "--session", str(settings.session_path),
                                     "--polling-timeout", "0.05", "--polling-interval", "0.01"])
    assert script.main() == 1
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == {
        "status": "error", "message": "Код не найден за отведённое время"}


def test_script_accepts_fractional_timeouts(script, tmp_path, monkeypatch, capsys):
    settings = _settings(script, tmp_path, SELLER)
    monkeypatch.setattr("sys.argv", ["get_code.py", "--session", str(settings.session_path),
                                     "--timeout", "4.5", "--polling-timeout", "0.5",
                                     "--max-code-age", "90.5"])
    assert script.main() == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == {
        "status": "ok", "code": "654321"}


# --- то, что нашло ревью -----------------------------------------------------------

def test_flood_on_the_first_request_is_not_called_a_dead_session(script, tmp_path, monkeypatch):
    """is_user_authorized() прятал любую ошибку за «не авторизована» — и человеку
    говорили, что рабочей сессии нужен новый файл."""
    class FloodWaitError(Exception):
        seconds = 30

    class Flooded(_FakeClient):
        async def __call__(self, request):
            raise FloodWaitError("A wait of 30 seconds is required")

    monkeypatch.setattr(script, "TelegramClient", Flooded)
    with pytest.raises(script.ScriptError) as err:
        asyncio.run(script.get_code_from_telegram(_settings(script, tmp_path, SELLER)))
    assert "не авторизована" not in str(err.value) and "30" in str(err.value)
    assert _FakeClient.made[0].closed


def test_only_a_real_401_is_called_unauthorized(script, tmp_path, monkeypatch):
    class UnauthorizedError(Exception):
        pass

    class AuthKeyUnregisteredError(UnauthorizedError):
        pass

    class Dead(_FakeClient):
        async def __call__(self, request):
            raise AuthKeyUnregisteredError("The key is not registered in the system")

    monkeypatch.setattr(script, "TelegramClient", Dead)
    with pytest.raises(script.ScriptError, match="не авторизована"):
        asyncio.run(script.get_code_from_telegram(_settings(script, tmp_path, SELLER)))


def test_script_does_not_open_a_session_another_process_holds(script, tmp_path, monkeypatch,
                                                              capsys):
    """Вторая копия сайта или скрипт, переживший перезапуск: сессию вторым не открываем."""
    from tg import tg_lock
    settings = _settings(script, tmp_path, SELLER)
    other = tg_lock.session_lock(settings.session_path)
    assert other.acquire()
    try:
        monkeypatch.setattr("sys.argv", ["get_code.py", "--session", str(settings.session_path)])
        assert script.main() == 1
    finally:
        other.release()
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["status"] == "error" and "занят" in out["message"]
    assert _FakeClient.made == []                  # до клиента дело не дошло
    assert script.main() == 0                      # замок отпущен — код берётся


def test_lone_surrogate_in_a_name_does_not_break_the_fill(tmp_path):
    """Оборванный эмодзи в имени: JSON читается, а записать его в UTF-8 как есть нельзя."""
    path = tmp_path / "a.json"
    path.write_text('{"api_id": 2040, "first_name": "\\ud83d"}', encoding="utf-8")
    assert tg_config.fill_file_quiet(path) == ["app_id"]
    after = json.loads(path.read_text(encoding="utf-8"))
    assert after["app_id"] == 2040 and after["first_name"] == "\ud83d"
    assert not list(tmp_path.glob("*.part"))


def test_failed_write_leaves_no_half_written_file(tmp_path, monkeypatch):
    path = _write(tmp_path, SELLER)
    before = path.read_bytes()

    def boom(src, dst):
        raise PermissionError("файл занят")

    monkeypatch.setattr(tg_config.os, "replace", boom)
    assert tg_config.fill_file_quiet(path) == []
    assert path.read_bytes() == before and not list(tmp_path.glob("*.part"))


def test_at_sign_in_a_colon_form_password_is_not_taken_for_an_address():
    got = tg_config.parse_proxy("10.0.0.1:1080:user:p@ss:123")
    assert (got["addr"], got["port"], got["username"], got["password"]) == (
        "10.0.0.1", 1080, "user", "p@ss:123")
    with pytest.raises(tg_config.ConfigError):      # двусмысленно — лучше отказать
        tg_config.parse_proxy("user:pa:ss@10.0.0.1:1080")
    ok = tg_config.parse_proxy("socks5://user:pa:ss@10.0.0.1:1080")   # с типом — однозначно
    assert (ok["username"], ok["password"]) == ("user", "pa:ss")
