"""Проверка подписи Telegram Mini App (initData) — это «логин» веб-приложения.

Telegram при открытии Mini App передаёт строку initData, подписанную ботом.
Проверка (по докам Telegram, «Validating data received via the Mini App»):

    secret_key = HMAC_SHA256(key="WebAppData", message=<bot_token>)
    hash       = HMAC_SHA256(key=secret_key, message=data_check_string)

где data_check_string — все поля initData (кроме hash), отсортированные по ключу,
склеенные как "k=v" через \\n. Если посчитанный hash совпал с присланным —
данные подлинные, и из них можно доверять полю user (id, username).

Модуль без сторонних зависимостей (stdlib), поэтому тестируется без сети/FastAPI.
"""

import base64
import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl


# Поля, которые НЕ входят в data_check_string при проверке HMAC:
#   hash      — сама подпись;
#   signature — Ed25519-подпись для стороннего метода (Telegram добавил позже и в
#               расчёт hash её НЕ включает) — если её не исключить, проверка падает.
_EXCLUDE_FROM_CHECK = ("hash", "signature")


def _data_check_string(pairs: list[tuple[str, str]]) -> str:
    items = [f"{k}={v}" for k, v in pairs if k not in _EXCLUDE_FROM_CHECK]
    items.sort()
    return "\n".join(items)


def verify_init_data(init_data: str, bot_token: str,
                     max_age_sec: int = 86400) -> dict | None:
    """Проверяет подпись initData. Возвращает разобранные данные (с полем `user`
    как dict), если подпись валидна и не просрочена; иначе None.

    max_age_sec — максимальный возраст auth_date (защита от переигровки старой
    подписи). 0 — не проверять возраст.
    """
    if not init_data or not bot_token:
        return None
    pairs = parse_qsl(init_data, keep_blank_values=True)
    data = dict(pairs)
    received_hash = data.get("hash")
    if not received_hash:
        return None

    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calc_hash = hmac.new(secret_key, _data_check_string(pairs).encode(),
                         hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc_hash, received_hash):
        return None

    if max_age_sec:
        try:
            auth_date = int(data.get("auth_date", "0"))
        except ValueError:
            return None
        if auth_date <= 0 or (time.time() - auth_date) > max_age_sec:
            return None

    if "user" in data:
        try:
            data["user"] = json.loads(data["user"])
        except (ValueError, TypeError):
            data["user"] = None
    return data


def verify_login_widget(data: dict, bot_token: str, max_age_sec: int = 86400) -> dict | None:
    """Проверка данных от Telegram Login Widget («Войти через Telegram» на САЙТЕ).

    ВАЖНО: схема подписи ОТЛИЧАЕТСЯ от Mini App initData —
        secret_key = SHA256(<bot_token>)            (не HMAC(WebAppData, token))
        hash       = HMAC_SHA256(key=secret_key, message=data_check_string)
    data_check_string — поля (кроме hash), отсортированные, склеенные "k=v" через \\n.
    Возвращает data (с id/username/...), если подпись валидна и не просрочена, иначе None.
    """
    if not data or not bot_token or not data.get("hash"):
        return None
    received = data["hash"]
    pairs = [(k, str(v)) for k, v in data.items() if k != "hash"]
    check = "\n".join(sorted(f"{k}={v}" for k, v in pairs))
    secret = hashlib.sha256(bot_token.encode()).digest()
    calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, received):
        return None
    if max_age_sec:
        try:
            auth_date = int(data.get("auth_date", "0"))
        except (ValueError, TypeError):
            return None
        if auth_date <= 0 or (time.time() - auth_date) > max_age_sec:
            return None
    return data


def session_secret(bot_token: str, override: str | None = None) -> str:
    """Секрет для подписи cookie-сессии сайта. Общий для бота и веб-приложения,
    чтобы бот мог выдавать ссылку-автологин, а веб её проверял тем же ключом.
    override — отдельный VK_WEBAPP_SECRET (если задан); иначе производный от токена."""
    return override or hashlib.sha256(("sess:" + bot_token).encode()).hexdigest()


def make_session(payload: dict, secret: str, now: int | None = None) -> str:
    """Подписанный токен сессии (для cookie сайта): base64(json).hmac."""
    payload = dict(payload)
    payload["ts"] = int(now if now is not None else time.time())
    body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode()
    sig = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def read_session(token: str, secret: str, max_age_sec: int = 86400,
                 now: int | None = None) -> dict | None:
    """Проверяет токен сессии. Возвращает payload (с chat_id/username) или None."""
    if not token or "." not in token:
        return None
    body, _, sig = token.partition(".")
    expect = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expect, sig):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(body.encode()))
    except (ValueError, TypeError):
        return None
    if max_age_sec:
        ts = data.get("ts", 0)
        if (int(now if now is not None else time.time()) - ts) > max_age_sec:
            return None
    return data


def build_init_data(bot_token: str, user: dict, auth_date: int | None = None,
                    extra: dict | None = None) -> str:
    """Собирает ПОДПИСАННУЮ строку initData (для тестов/отладки, не для прода)."""
    auth_date = auth_date if auth_date is not None else int(time.time())
    fields = {"auth_date": str(auth_date), "user": json.dumps(user, separators=(",", ":"))}
    if extra:
        fields.update({k: str(v) for k, v in extra.items()})
    pairs = list(fields.items())
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    h = hmac.new(secret_key, _data_check_string(pairs).encode(), hashlib.sha256).hexdigest()
    from urllib.parse import urlencode
    return urlencode(fields) + "&hash=" + h


def build_login_widget(bot_token: str, data: dict, auth_date: int | None = None) -> dict:
    """Собирает ПОДПИСАННЫЙ payload Login Widget (для тестов/отладки)."""
    fields = {k: str(v) for k, v in data.items() if k != "hash"}
    fields.setdefault("auth_date", str(auth_date if auth_date is not None else int(time.time())))
    check = "\n".join(sorted(f"{k}={v}" for k, v in fields.items()))
    secret = hashlib.sha256(bot_token.encode()).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return fields
