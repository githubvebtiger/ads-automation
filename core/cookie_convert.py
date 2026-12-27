"""Netscape cookies.txt → JSON для Undetectable (профиль поднимается уже залогиненным).

Зачем: вход по логину/паролю упирается в лимит VK (flood_control). Если в профиль
положить рабочие куки сессии, браузер открывается уже авторизованным — шага входа
нет вообще, и лимит не при чём.

Формат на входе — Netscape (его отдаёт большинство расширений-экспортёров кук):

    # каждая строка — 7 полей через ТАБ:
    # domain  includeSub(TRUE/FALSE)  path  secure(TRUE/FALSE)  expiry  name  value
    .vk.com   TRUE   /   TRUE   1790000000   remixsid   AbCd...

Строки с `#` — комментарии, КРОМЕ префикса `#HttpOnly_` (так помечают httpOnly-куку).

Формат на выходе — массив объектов, как у экспорта Chrome/EditThisCookie (именно его
принимает импорт кук Undetectable): domain, name, value, path, secure, httpOnly,
expirationDate (число), hostOnly, session, sameSite.
"""

from __future__ import annotations

import json
import re

HTTPONLY_PREFIX = "#HttpOnly_"


class CookieConvertError(Exception):
    """Ошибка разбора, которую можно показать пользователю как есть."""


def _split_fields(line: str) -> list[str]:
    """Netscape — это ТАБы. Но экспортёры порой кладут пробелы, а значение куки
    пробелов не содержит, поэтому по табам делим строго, а на пробелы переходим
    только если табов не оказалось вовсе."""
    if "\t" in line:
        return line.split("\t")
    return line.split()


def _one(raw: str, line_no: int) -> dict | None:
    """Одна строка Netscape → объект куки (или None для комментария/пустой)."""
    line = raw.rstrip("\n").rstrip("\r")
    if not line.strip():
        return None
    http_only = False
    if line.startswith(HTTPONLY_PREFIX):
        http_only = True
        line = line[len(HTTPONLY_PREFIX):]
    elif line.lstrip().startswith("#"):
        return None

    f = _split_fields(line)
    # 7 полей — канон. Значение куки бывает пустым (тогда экспортёр даёт 6 полей) —
    # это законно, дополняем пустым значением, а не отбрасываем строку.
    if len(f) == 6:
        f = f + [""]
    if len(f) != 7:
        raise CookieConvertError(
            f"строка {line_no}: ожидалось 7 полей через таб, получено {len(f)}")

    domain, include_sub, path, secure, expiry, name, value = (x.strip() for x in f)
    if not name:
        raise CookieConvertError(f"строка {line_no}: пустое имя куки")

    try:
        exp = int(float(expiry)) if expiry else 0
    except ValueError:
        raise CookieConvertError(f"строка {line_no}: возраст куки не число: {expiry!r}")

    # Формат объекта — как у Undetectable (см. GET /profile/cookies): ключи
    # domain/name/value/path/secure/httpOnly/session/expirationDate. samesite
    # НЕ шлём: у Undetectable это поле строчными и со своим набором значений
    # («Unspecefied»), а неверное значение кука может не принять — без него
    # применится значение по умолчанию, и на переход к vk.ru кука всё равно уйдёт.
    cookie = {
        "domain": domain,
        "name": name,
        "value": value,
        "path": path or "/",
        "secure": secure.upper() == "TRUE",
        "httpOnly": http_only,
    }
    # expiry 0 в Netscape = сессионная кука.
    if exp > 0:
        cookie["expirationDate"] = exp
        cookie["session"] = False
    else:
        cookie["session"] = True
    return cookie


def parse(text: str) -> list[dict]:
    """Весь файл Netscape → список объектов куков. Пустой результат — ошибка:
    значит файл не тот, и молча отдавать профиль без кук нельзя."""
    cookies = []
    for i, raw in enumerate(text.splitlines(), 1):
        c = _one(raw, i)
        if c:
            cookies.append(c)
    if not cookies:
        raise CookieConvertError("не нашлось ни одной куки — файл пустой или не в формате Netscape")
    return cookies


def to_json(text: str, indent: int | None = None) -> str:
    """Netscape-текст → строка JSON (для сохранения в файл/передачи в Undetectable)."""
    return json.dumps(parse(text), ensure_ascii=False,
                      indent=indent, separators=None if indent else (",", ":"))


# Срок жизни для кук без своего expiry (kv-строка его не несёт): делаем их
# ПОСТОЯННЫМИ на полгода, а не сессионными — сессионная кука может не пережить
# перезапуск браузера профиля, а нам нужно, чтобы вход держался.
KV_TTL_SECONDS = 180 * 24 * 3600


def from_kv_string(kv: str, domain: str = ".vk.ru", now=None) -> list[dict]:
    """Куки строкой «имя=значение,имя=значение» (формат выгрузки VKTalker) → объекты.

    Значения VK url-кодированы (запятая внутри значения приходит как %2C), поэтому
    делить по запятой безопасно. Дубли имён (VKTalker склеивает старые и новые куки)
    разрешаем в пользу ПОСЛЕДНЕГО — обычно оно свежее. Формат объекта — как у
    Undetectable (без samesite, см. _one).
    """
    import time
    exp = int((now or time.time()) + KV_TTL_SECONDS)
    out: dict[str, dict] = {}
    for part in (kv or "").split(","):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        if not name:
            continue
        out[name] = {                       # по имени: последний побеждает
            "domain": domain, "name": name, "value": value.strip(),
            "path": "/", "secure": True, "httpOnly": False,
            "session": False, "expirationDate": exp,
        }
    return list(out.values())


def _login_key(login: str) -> str:
    """Нормализованный логин для сопоставления: без ведущего +, в нижнем регистре.
    У телефона ещё убираем пробелы, дефисы, скобки и точки — «+7 999 000-00-00» и
    «79990000000» один и тот же аккаунт. Телефоном считаем то, что после чистки — одни
    цифры; прочие логины (почта, «ivan.petrov») не трогаем. Префикс 8→7 НЕ сводим: в
    базе есть номера других стран на 8 (84… — Вьетнам), их нельзя склеить с +7.
    Одна функция на весь код: и для куков, и для защиты от дублей (db.LoginIndex)."""
    s = (login or "").strip().lower()
    if "@" not in s:
        digits = _PHONE_SEPARATORS.sub("", s)
        if digits.lstrip("+").isdigit():
            s = digits
    return s.lstrip("+")


# Разделители в записи телефона: любые пробелы (вкл. неразрывный из Telegram/таблиц),
# дефис и юникод-тире, скобки, точки.
_PHONE_SEPARATORS = re.compile(r"[\s\-‐-―−().]")


def parse_vktalker(text: str) -> list[dict]:
    """Выгрузка VKTalker (строка на аккаунт, поля через обратный апостроф) → список
    [{login, login_key, password, cookies}]. Строку берём как:

        логин:пароль ` тип:прокси ` user-agent ` имя=значение,имя=значение

    login — часть до первого ':', password — после (для различения дублей логина);
    куки — ПОСЛЕДНЕЕ поле (в UA и прокси апострофов нет). Строки без remixsid здесь
    не отбрасываем — это решает вызывающий (может предупредить).
    """
    rows = []
    for i, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        fields = line.split("`")
        if len(fields) < 2:
            raise CookieConvertError(f"строка {i}: не формат VKTalker (нет полей через `)")
        cred = fields[0].split(":", 1)
        login = cred[0].strip()
        password = cred[1].strip() if len(cred) > 1 else ""
        cookies = from_kv_string(fields[-1])
        if not login or not cookies:
            raise CookieConvertError(f"строка {i}: пустой логин или нет куков")
        rows.append({"login": login, "login_key": _login_key(login),
                     "password": password, "cookies": cookies})
    if not rows:
        raise CookieConvertError("не нашлось ни одной строки с куками")
    return rows


def session_ids(cookies: list[dict], names=("remixsid",)) -> set[str]:
    """Значения кук сессии VK (remixsid) — по ним VK пускает на сайт. «DELETED» — так
    VK затирает куку при выходе, это не сессия. Одно правило для загрузки куков
    (webapp), подкладывания их в профиль (main) и проверки входа (vk_login)."""
    want = {n.lower() for n in names}
    return {str(c.get("value")) for c in cookies
            if (c.get("name") or "").lower() in want and c.get("value")
            and str(c.get("value")).upper() != "DELETED"}


def has_auth_cookie(cookies: list[dict], names=("remixsid",)) -> bool:
    """Есть ли среди кук та, что означает залогиненную сессию VK (remixsid).
    Без неё профиль откроется гостем — предупреждаем до создания, а не после."""
    return bool(session_ids(cookies, names))
