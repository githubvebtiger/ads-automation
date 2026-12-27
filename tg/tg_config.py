"""Конфиг Telegram-аккаунта (JSON рядом с сессией) и строка прокси — один разбор на всё.

Раньше каждый скрипт читал JSON по-своему, и один и тот же файл проходил в одном
месте и падал в другом: кто-то знал только `system_lang_pack`, кто-то только
`app_id`, а прокси в виде `socks5://…` понимал один модуль из четырёх. Здесь
правила записаны один раз, и ими пользуются и сайт, и все скрипты в ops/.

Модуль намеренно «чистый»: ни Telethon, ни сети, ни базы. Его можно звать из
веб-приложения при загрузке файла и проверять тестами без единой заглушки.

Три правила, ради которых он написан:

* **Поле ищем под всеми известными названиями.** Продавцы пишут `lang_code` и
  `system_lang_code`, наши программы — `lang_pack` и `system_lang_pack`; встречаются
  и `api_id`/`api_hash` вместо `app_id`/`app_hash`.
* **Недостающее название дописываем в файл, чужое не трогаем.** Тогда тот же JSON
  начинает проходить и в сторонних программах. Существующие поля не меняются и не
  удаляются — это чужие данные (`spamblock`, `register_time` и т.п.).
* **Значение не выдумываем.** Языка нет ни под одним названием — это ошибка, а не
  повод подставить `en`: сессия создавалась с каким-то другим, и угадывать отпечаток
  устройства наугад хуже, чем остановиться.

В текст ошибок никогда не попадает содержимое полей: строка прокси — это логин и
пароль, а ошибку увидит сотрудник.
"""

from __future__ import annotations

import json
import os
import random
import re
from pathlib import Path
from urllib.parse import unquote
from core.paths import ROOT


class ConfigError(Exception):
    """Проблема с JSON или прокси, которую можно показать человеку как есть."""


# Каноническое название → под какими ещё названиями это поле встречается.
ALIASES: dict[str, tuple[str, ...]] = {
    "app_id": ("api_id",),
    "app_hash": ("api_hash",),
    "device": ("device_model",),
    "lang_pack": ("lang_code",),
    "system_lang_pack": ("system_lang_code",),
}

# У части продавцов `lang_pack` — не язык, а ТИП ПРИЛОЖЕНИЯ, а язык лежит в
# `lang_code`. Отправить такое в Telegram как язык значит сообщить ему, что
# интерфейс на языке «tdesktop».
APP_PACKS = frozenset({"tdesktop", "android", "android_x", "ios", "macos",
                       "weba", "webk", "webz", "web"})

# Без этих полей к Telegram не подключиться. Прокси обязателен наравне с ключами:
# выход с адреса сервера сводит все аккаунты к одному отпечатку.
REQUIRED = ("app_id", "app_hash", "device", "app_version", "sdk",
            "lang_pack", "system_lang_pack", "proxy_attach")

LABELS = {
    "app_id": "app_id (или api_id)",
    "app_hash": "app_hash (или api_hash)",
    "device": "device (или device_model)",
    "app_version": "app_version",
    "sdk": "sdk",
    "lang_pack": "язык приложения (lang_pack или lang_code)",
    "system_lang_pack": "язык системы (system_lang_pack или system_lang_code)",
    "proxy_attach": "прокси (proxy_attach)",
}

PROXY_SCHEMES = ("socks5", "socks4", "http")
_SCHEME_ALIASES = {"socks5h": "socks5", "socks": "socks5", "socks4a": "socks4"}

_USERINFO_TAIL = re.compile(r"@[^:@/]+:\d+/?$")

# Код входа: 5 цифр, у части аккаунтов 6. Отдельным числом: не часть более длинного
# числа и не цифры внутри слова — иначе за код сошла бы модель телефона из
# уведомления о входе («Xiaomi 23021RAAEG», «SM-A51234»).
_CODE_RE = re.compile(r"(?<!\w)\d{5,6}(?!\w)")


def filled(value) -> bool:
    """Есть ли в поле что-то осмысленное. `null`, пустая строка и пробелы — нет."""
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return True


def _is_app_pack(value) -> bool:
    return isinstance(value, str) and value.strip().lower() in APP_PACKS


def resolve(raw: dict) -> dict:
    """Копия конфига, где каждое поле лежит под каноническим названием.

    Только в памяти: файл не меняется. Этим результатом пользуются скрипты.
    """
    cfg = dict(raw)
    for canon, aliases in ALIASES.items():
        if filled(cfg.get(canon)):
            continue
        for alias in aliases:
            if filled(cfg.get(alias)):
                cfg[canon] = cfg[alias]
                break
    # Тип приложения в lang_pack: язык берём из lang_code, если он там есть. Если
    # нет — оставляем как было: аккаунт с таким JSON уже работал, и отказать ему
    # теперь значило бы сломать работающее (см. warnings).
    code = raw.get("lang_code")
    if _is_app_pack(cfg.get("lang_pack")) and filled(code) and not _is_app_pack(code):
        cfg["lang_pack"] = code
    return cfg


def warnings(raw: dict) -> list[str]:
    """Что в конфиге подозрительно, но работать не мешает."""
    if _is_app_pack(resolve(raw).get("lang_pack")):
        return ["в lang_pack записан тип приложения, а языка (lang_code) нет — "
                "в Telegram уходит он вместо языка"]
    return []


def additions(raw: dict) -> dict:
    """Что дописать в файл: канонические поля, которых нет, но есть их двойник.

    Заполненное поле не перезаписываем никогда — даже `lang_pack: "tdesktop"`:
    это значение положил продавец, и другая программа может на него рассчитывать.
    """
    out = {}
    for canon, aliases in ALIASES.items():
        if filled(raw.get(canon)):
            continue
        for alias in aliases:
            value = raw.get(alias)
            if filled(value) and not (canon == "lang_pack" and _is_app_pack(value)):
                out[canon] = value
                break
    return out


def problems(raw: dict) -> list[str]:
    """Что мешает работать с аккаунтом. Пустой список — конфиг годен."""
    cfg = resolve(raw)
    out = []
    missing = [LABELS[k] for k in REQUIRED if not filled(cfg.get(k))]
    if missing:
        out.append("в JSON нет: " + ", ".join(missing))
    if filled(cfg.get("app_id")):
        try:
            if int(cfg["app_id"]) <= 0:
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            out.append("app_id должен быть положительным числом")
    if filled(cfg.get("proxy_attach")):
        try:
            parse_proxy(cfg["proxy_attach"])
        except ConfigError as exc:
            out.append(f"прокси: {exc}")
    return out


def read(json_path) -> dict:
    """JSON с диска как есть. BOM в начале файла — не ошибка."""
    path = Path(json_path)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise ConfigError("JSON-файл не найден") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"JSON не читается ({type(exc).__name__})") from None
    return parse(text)


def parse(text: str) -> dict:
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ConfigError(f"JSON повреждён: {exc}") from None
    if not isinstance(data, dict):
        raise ConfigError("JSON должен быть объектом {…}")
    return data


def load(json_path) -> dict:
    """Готовый к работе конфиг (см. resolve) или ConfigError с перечнем проблем."""
    raw = read(json_path)
    found = problems(raw)
    if found:
        raise ConfigError("; ".join(found))
    return resolve(raw)


def write(json_path, data: dict) -> None:
    """Пишет JSON через временный файл: полузаписанный конфиг никто не увидит."""
    path = Path(json_path)
    tmp = path.with_name(path.name + ".part")
    try:
        try:
            text = json.dumps(data, ensure_ascii=False, indent=2)
            text.encode("utf-8")
        except UnicodeEncodeError:
            # Оборванный эмодзи в имени (одиночный суррогат) в UTF-8 не пишется.
            # Оставляем его таким же экранированным, каким он пришёл в файле.
            text = json.dumps(data, ensure_ascii=True, indent=2)
        tmp.write_text(text + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)       # недописанный файл за собой не оставляем
        raise


def fill_file(json_path) -> list[str]:
    """Дописывает в файл недостающие названия полей. Возвращает, что дописано.

    Новые поля встают в конец, порядок и значения остальных сохраняются.
    """
    raw = read(json_path)
    add = additions(raw)
    if not add:
        return []
    raw.update(add)
    write(json_path, raw)
    return sorted(add)


def fill_file_quiet(json_path) -> list[str]:
    """То же, но без исключений: дописать поля — удобство, а не условие работы.

    Скрипты читают конфиг через resolve() и обойдутся без дописанных полей, так что
    занятый другим процессом файл — не повод отменять операцию.
    """
    try:
        return fill_file(json_path)
    except (ConfigError, OSError, ValueError):
        return []


def credentials(cfg: dict) -> tuple[int, str]:
    """(api_id, api_hash) из готового конфига."""
    try:
        api_id = int(cfg.get("app_id"))
    except (TypeError, ValueError, OverflowError):
        raise ConfigError("app_id должен быть положительным числом") from None
    if api_id <= 0 or not filled(cfg.get("app_hash")):
        raise ConfigError("app_id должен быть положительным числом, app_hash — непустым")
    return api_id, str(cfg["app_hash"]).strip()


def client_kwargs(cfg: dict) -> dict:
    """Отпечаток устройства в тех названиях, которые принимает TelegramClient."""
    return {
        "device_model": str(cfg["device"]),
        "system_version": str(cfg["sdk"]),
        "app_version": str(cfg["app_version"]),
        "lang_code": str(cfg["lang_pack"]),
        "system_lang_code": str(cfg["system_lang_pack"]),
    }


# --- прокси --------------------------------------------------------------------

def _proxy(scheme: str, host, port, username=None, password=None) -> dict:
    scheme = _SCHEME_ALIASES.get(scheme, scheme)
    if scheme not in PROXY_SCHEMES:
        raise ConfigError("неподдерживаемый тип (нужен socks5, socks4 или http)")
    if not host:
        raise ConfigError("не указан хост")
    try:
        port = int(port)
    except (TypeError, ValueError):
        raise ConfigError("порт не является числом") from None
    if not 1 <= port <= 65535:
        raise ConfigError("порт вне диапазона 1–65535")
    out = {"proxy_type": scheme, "addr": str(host), "port": port, "rdns": True}
    if username:
        out["username"] = username
    if password not in (None, ""):
        out["password"] = password
    return out


def _proxy_from_address(scheme: str, rest: str, decode: bool) -> dict:
    """«логин:пароль@хост:порт» или «хост:порт». Делим по ПОСЛЕДНЕЙ «@» и последнему
    двоеточию руками: urlparse спотыкается о «#», «/» и «?» в пароле."""
    creds, at, hostport = rest.strip().rstrip("/").rpartition("@")
    host, sep, port = hostport.rpartition(":")
    if not sep:
        raise ConfigError("в адресе нет хоста или порта")
    user = password = None
    if at:
        user, has_password, password = creds.partition(":")
        if decode:                      # в настоящем URL спецсимволы закодированы
            user, password = unquote(user), unquote(password)
        user = user or None
        password = password if has_password else None
    return _proxy(scheme, host.strip("[] "), port.strip(), user, password)


def _proxy_from_colons(text: str) -> dict:
    parts = text.split(":")
    scheme = "socks5"
    head = parts[0].strip().lower()
    if head in PROXY_SCHEMES or head in _SCHEME_ALIASES:
        scheme, parts = head, parts[1:]
    if len(parts) < 2:
        raise ConfigError("ожидается хост:порт или хост:порт:логин:пароль")
    host, port, rest = parts[0].strip(), parts[1].strip(), parts[2:]
    user = (rest[0] or None) if rest else None
    # В пароле может быть двоеточие — всё после логина считаем паролем.
    password = ":".join(rest[1:]) if len(rest) > 1 else None
    return _proxy(scheme, host, port, user, password)


def parse_proxy(value) -> dict:
    """Строка прокси → словарь для TelegramClient(proxy=…).

    Понимает всё, что встречается в `proxy_attach`:

        хост:порт                          хост:порт:логин:пароль
        socks5:хост:порт:логин:пароль      логин:пароль@хост:порт
        socks5://логин:пароль@хост:порт    socks4://…   http://…

    Тип по умолчанию — socks5. Имена резолвит прокси (rdns), а не сервер.
    """
    text = str(value if value is not None else "").strip()
    if not text:
        raise ConfigError("строка пустая")
    if "://" in text:
        scheme, _, rest = text.partition("://")
        return _proxy_from_address(scheme.strip().lower(), rest, decode=True)
    # «логин:пароль@хост:порт» узнаём по двум признакам сразу: после последней «@»
    # ровно хост и числовой порт, а до неё — не больше одного двоеточия. Иначе «@»
    # это символ пароля в записи через двоеточия («хост:порт:логин:па@роль:123»),
    # и принять её за адрес значило бы молча подключаться не к тому прокси.
    if _USERINFO_TAIL.search(text) and text.rpartition("@")[0].count(":") <= 1:
        return _proxy_from_address("socks5", text, decode=False)
    return _proxy_from_colons(text)


def proxy_label(proxy: dict) -> str:
    """Прокси для журнала и экрана: тип и адрес, без логина и пароля."""
    return f"{proxy.get('proxy_type')} {proxy.get('addr')}:{proxy.get('port')}"


# --- код входа -----------------------------------------------------------------

def find_code(text) -> str | None:
    """Код подтверждения в тексте сообщения от Telegram (5 или 6 цифр)."""
    m = _CODE_RE.search(str(text or ""))
    return m.group(0) if m else None


# --- пароль 2FA и username -------------------------------------------------------

# Под какими названиями в JSON лежит пароль двухэтапной проверки. Первое — основное.
PASSWORD_KEYS = ("twoFA", "2fa", "twofa", "2FA", "password")
# Новый пароль на время смены. Он записывается в файл ДО отправки в Telegram и
# убирается, когда исход смены известен: оборвись операция посередине, в файле
# останутся оба пароля, и какой из них действует, можно проверить.
PASSWORD_PENDING = "twoFA_new"

_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,30}[A-Za-z0-9]$")


def stored_password(raw: dict) -> tuple[str, str]:
    """(название поля, пароль 2FA) из JSON. Пароля нет — название основное, пароль ""."""
    for key in PASSWORD_KEYS:
        value = raw.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            value = str(value)          # пароль из одних цифр продавцы пишут числом
        if isinstance(value, str) and value:
            return key, value
    return PASSWORD_KEYS[0], ""


def pending_password(raw: dict) -> str:
    """Новый пароль от смены, исход которой остался неизвестен (или "")."""
    value = raw.get(PASSWORD_PENDING)
    return value if isinstance(value, str) else ""


def password_problem(value) -> str:
    """Почему строка не годится в пароли 2FA ("" — годится).

    Пустой пароль в Telegram означает «снять двухэтапную проверку» — исходная
    программа так сняла бы её со всех аккаунтов разом. Здесь это не пароль.
    """
    if not isinstance(value, str) or not value:
        return "пароль пустой"
    if value != value.strip():
        return "пароль начинается или кончается пробелом"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return "в пароле есть перевод строки или другой служебный символ"
    if len(value) < 4:
        return "пароль короче 4 символов"
    if len(value) > 128:
        return "пароль длиннее 128 символов"
    return ""


def clean_username(value) -> str:
    """Username без «@», ссылки и пробелов по краям."""
    text = str(value or "").strip()
    for prefix in ("https://t.me/", "http://t.me/", "t.me/", "@"):
        if text.lower().startswith(prefix):
            text = text[len(prefix):]
    return text.strip().strip("/")


def username_problem(value) -> str:
    """Почему строка не годится в username ("" — годится). Правила Telegram: 5–32
    знака, латиница, цифры и «_», начинается с буквы, не кончается на «_»."""
    text = str(value or "")
    if not _USERNAME_RE.match(text):
        return "нужно 5–32 знака: латиница, цифры и «_», первая — буква, последняя — не «_»"
    if "__" in text:
        return "два подчёркивания подряд Telegram не принимает"
    return ""


# --- имя и аватар ----------------------------------------------------------------

NAME_MAX = 64                 # предел Telegram на имя и на фамилию, знаков
AVATAR_EXTS = (".jpg", ".jpeg", ".png")
AVATAR_MAX_BYTES = 10 * 1024 * 1024


def split_name(full) -> tuple[str, str]:
    """«Иван Петров Старший» → («Иван», «Петров Старший»): делим по первому пробелу."""
    parts = str(full or "").split(maxsplit=1)
    return (parts[0] if parts else ""), (" ".join(parts[1].split()) if len(parts) > 1 else "")


def name_problem(full) -> str:
    """Почему строка не годится в имя профиля ("" — годится)."""
    first, last = split_name(full)
    if not first:
        return "имя пустое"
    if len(first) > NAME_MAX or len(last) > NAME_MAX:
        return f"имя или фамилия длиннее {NAME_MAX} знаков"
    return ""


def image_kind(blob: bytes) -> str:
    """".jpg" / ".png" по первым байтам файла или "" — это не картинка."""
    if blob[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if blob[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    return ""


# --- телефон и новый отпечаток устройства ------------------------------------------
# Нужны там, где сессия создаётся заново: вход по номеру (tg_create) и пересоздание
# сессии (tg_renew). Устройство для новой сессии берём из списка настоящих моделей,
# версий приложения и систем — умолчание Telethon («PC 64bit») выдаёт бота сразу.

POOL_PATH = ROOT / "ops" / "tg_devices.json"
POOL_KEYS = ("device", "app_version", "sdk", "lang_pack", "system_lang_pack")
# Под какими ещё названиями устройство и система лежат в JSON продавцов. Меняя
# отпечаток, правим и их: два разных устройства в одном файле хуже любого из них.
FINGERPRINT_ALIASES = {"device": ("device_model",), "app_version": (),
                       "sdk": ("system_version",)}
# Ключи приложения Telegram Desktop — общеизвестные, из его открытого исходного кода.
# Список устройств в POOL_PATH тоже настольный, так что пара согласована.
DESKTOP_APP = (2040, "b18441a1ff607e10a989891a5462e627")


def desktop_system(raw: dict) -> bool:
    """Система в JSON аккаунта — Windows. Только таким аккаунтам годится устройство
    из нашего списка (он настольный): телефону оно дало бы сочетание, какого не
    выдаёт ни одно настоящее приложение, — мобильное приложение на «Windows x64»."""
    return str((raw or {}).get("sdk") or "").strip().lower().startswith("windows")


def clean_phone(value) -> str:
    """Номер телефона одними цифрами (без «+») или ConfigError."""
    text = str(value if value is not None else "").strip()
    digits = re.sub(r"[\s()\-.]", "", text).removeprefix("+")
    if not digits.isdigit() or not 8 <= len(digits) <= 15:
        raise ConfigError("номер телефона должен быть в международном формате, "
                          "например +79991234567")
    return digits


def load_pool(path=None) -> dict:
    """Списки для нового отпечатка устройства. Битый файл — ConfigError: подставлять
    что попало вместо устройства нельзя."""
    try:
        data = json.loads(Path(path or POOL_PATH).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"список устройств не читается ({type(exc).__name__})") from None
    return clean_pool(data)


POOL_NAMES = {"device": "устройства", "app_version": "версии приложения", "sdk": "системы",
              "lang_pack": "языки приложения", "system_lang_pack": "языки системы"}
POOL_MAX_ITEMS = 1000
POOL_MAX_LENGTH = 64


def load_given_pool(path=None) -> dict:
    """Список, на который указал сайт (свой), либо встроенный, если не указал. Если
    своего файла уже нет — его убрали («вернуть встроенный»), пока задача шла, — тоже
    встроенный: это ровно то, что действует с этого момента. Битый — ConfigError."""
    if not path:
        return load_pool()
    try:
        return load_pool(path)
    except ConfigError:
        if Path(path).exists():
            raise
        return load_pool()


def clean_pool(data, strict: bool = False) -> dict:
    """Списки для отпечатка, приведённые к рабочему виду: строки без пробелов по
    краям и без повторов, в исходном порядке. Пустой список, слишком длинная строка
    или невидимый символ — ConfigError: это попадёт в Telegram как есть.
    strict — для списка, который вводит человек: элемент не текстом — тоже ошибка."""
    if not isinstance(data, dict):
        raise ConfigError("список устройств должен быть объектом {…}")
    pool = {}
    for key in POOL_KEYS:
        values = data.get(key)
        if strict and isinstance(values, list) and not all(isinstance(v, str) for v in values):
            raise ConfigError(f"{POOL_NAMES[key]}: каждая строка должна быть текстом")
        cleaned = ([str(v).strip() for v in values if filled(v) and str(v).strip()]
                   if isinstance(values, list) else [])
        cleaned = list(dict.fromkeys(cleaned))
        if not cleaned:
            raise ConfigError(f"в списке устройств пусто: {POOL_NAMES[key]} ({key})")
        if len(cleaned) > POOL_MAX_ITEMS:
            raise ConfigError(f"{POOL_NAMES[key]}: больше {POOL_MAX_ITEMS} строк")
        for value in cleaned:
            if len(value) > POOL_MAX_LENGTH:
                raise ConfigError(f"{POOL_NAMES[key]}: строка длиннее {POOL_MAX_LENGTH} "
                                  f"знаков — «{value[:30]}…»")
            if not value.isprintable():         # управляющие, нулевой ширины, U+2028…
                shown = "".join(ch for ch in value[:30] if ch.isprintable())
                raise ConfigError(f"{POOL_NAMES[key]}: в строке «{shown}» "
                                  "непечатаемый символ")
        pool[key] = cleaned
    return pool


def new_fingerprint(pool: dict, rng=None, avoid: dict | None = None,
                    lang: bool = True) -> dict:
    """Случайный отпечаток из списков: устройство, версия приложения, система и —
    если lang — согласованная пара языков (ru → ru-RU, а не ru → en-US).

    avoid — прежний конфиг: то же самое устройство второй раз не выдаём, иначе
    «новая» сессия ничем не отличалась бы от старой.
    """
    rng = rng or random
    devices = pool["device"]
    old = str((avoid or {}).get("device") or "")
    others = [d for d in devices if d != old]
    out = {"device": rng.choice(others or devices),
           "app_version": rng.choice(pool["app_version"]),
           "sdk": rng.choice(pool["sdk"])}
    if lang:
        code = rng.choice(pool["lang_pack"])
        primary = code.split("-", 1)[0].lower()
        match = [s for s in pool["system_lang_pack"]
                 if s.lower().split("-", 1)[0] == primary]
        out["lang_pack"] = code
        out["system_lang_pack"] = rng.choice(match or pool["system_lang_pack"])
    return out


def apply_fingerprint(raw: dict, fingerprint: dict) -> dict:
    """Копия JSON аккаунта с новым отпечатком. Всё остальное — пароль 2FA, прокси,
    телефон, чужие поля продавца (`username`, `register_time`…) и их порядок —
    остаётся как было: исходная программа их при пересоздании теряла."""
    out = dict(raw)
    for key, value in fingerprint.items():
        out[key] = value
        for alias in FINGERPRINT_ALIASES.get(key, ()):
            if alias in out:
                out[alias] = value
    return out


def new_account(phone: str, proxy: str, fingerprint: dict) -> dict:
    """JSON для сессии, которая создаётся входом по номеру. Пароль 2FA вписывается
    позже — когда вход с ним прошёл."""
    app_id, app_hash = DESKTOP_APP
    return {"app_id": app_id, "app_hash": app_hash, **fingerprint,
            "phone": clean_phone(phone), PASSWORD_KEYS[0]: "", "proxy_attach": str(proxy).strip()}
