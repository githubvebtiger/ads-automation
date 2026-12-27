"""Общее для скриптов ops/tg_*.py: клиент Telegram, перевод ошибок, ответ в stdout.

Каждый такой скрипт запускается сайтом отдельным процессом на ОДИН аккаунт и
отвечает одной строкой JSON. Здесь то, что у них одинаково, — чтобы правило
«только через прокси из JSON» или текст ошибки не расходились от скрипта к скрипту.

Ответ всегда содержит `status` ("ok" или "error"). У ошибки есть ещё `state` —
короткий код причины, по которому сайт решает, что показать и можно ли повторить:

    dead     сессия больше не действует (отозвана, истекла, ключ не признан)
    banned   аккаунт или номер заблокирован либо удалён
    flood    Telegram просит подождать (в `wait` — сколько секунд)
    network  не достучались: прокси не отвечает, таймаут, обрыв
    config   с JSON что-то не так, до подключения дело не дошло
    files    нет файла сессии, до подключения дело не дошло
    busy     с этой сессией прямо сейчас работает другой процесс
    need_2fa нужен пароль двухэтапной проверки
    error    всё остальное — текст ошибки как есть
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path

# Общий разбор JSON и прокси лежит в корне проекта — скрипты запускаются из ops/.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tg import tg_config  # noqa: E402
from tg import tg_lock  # noqa: E402
from tg import tg_store  # noqa: E402

CONNECT_TIMEOUT = 45.0


class ScriptError(Exception):
    """Ошибка с готовым текстом для человека и кодом причины для сайта."""

    def __init__(self, message: str, state: str = "error", **extra):
        super().__init__(message)
        self.state = state
        self.extra = extra


# Имя класса ошибки → (код причины, текст). Сверяем по ИМЕНАМ классов в цепочке
# наследования, а не через isinstance: так таблица не зависит от версии Telethon
# (в старой может не быть части классов) и проверяется тестами без библиотеки.
# Порядок важен: частное раньше общего.
_ERRORS: tuple[tuple[str, str, str], ...] = (
    ("FloodWaitError", "flood", "Telegram просит подождать"),
    ("FloodError", "flood", "Telegram ограничил запросы с этого аккаунта"),
    ("SessionRevokedError", "dead", "сессия отозвана — её завершили с другого устройства"),
    ("SessionExpiredError", "dead", "сессия истекла"),
    ("AuthKeyUnregisteredError", "dead", "сессия больше не действует (ключ не зарегистрирован)"),
    ("AuthKeyInvalidError", "dead", "сессия больше не действует (ключ недействителен)"),
    ("AuthKeyPermEmptyError", "dead", "сессия больше не действует (ключ пуст)"),
    ("AuthKeyDuplicatedError", "dead",
     "сессия сброшена: ею одновременно пользовались с двух адресов"),
    ("UserDeactivatedBanError", "banned", "аккаунт заблокирован"),
    ("UserDeactivatedError", "banned", "аккаунт удалён или деактивирован"),
    ("PhoneNumberBannedError", "banned", "номер заблокирован"),
    ("SessionPasswordNeededError", "need_2fa", "требуется пароль двухэтапной проверки"),
    ("AuthKeyError", "dead", "ошибка ключа авторизации"),
    # Сервер «не знает» ключ: так бывает и с давно удалённой сессией, и при сбое на
    # стороне Telegram — библиотека сама не берётся судить. Мёртвой не называем
    # (аккаунт ушёл бы на замену), но и сырой английский текст человеку не отдаём.
    ("AuthKeyNotFound", "error",
     "Telegram не узнаёт ключ этой сессии — повторите позже; если повторится, "
     "сессия удалена и нужен новый файл"),
    # Общий «401 без подробностей» — после частных случаев выше (бан, отзыв, 2FA).
    ("UnauthorizedError", "dead", "сессия не авторизована — нужен новый файл сессии"),
    ("ProxyTimeoutError", "network", "прокси не ответил вовремя"),
    ("ProxyConnectionError", "network", "не удалось соединиться с прокси"),
    ("ProxyError", "network", "прокси отклонил соединение — проверьте логин и пароль прокси"),
    ("TimeoutError", "network", "нет ответа от Telegram через прокси (таймаут)"),
    ("IncompleteReadError", "network", "соединение с Telegram оборвалось"),
    ("ConnectionError", "network", "нет связи с Telegram через прокси"),
    ("gaierror", "network", "адрес прокси не найден"),
)


def explain(exc: BaseException) -> ScriptError:
    """Любое исключение → ScriptError с понятным текстом и кодом причины."""
    if isinstance(exc, ScriptError):
        return exc
    if isinstance(exc, tg_config.ConfigError):
        return ScriptError(str(exc), "config")
    names = {cls.__name__ for cls in type(exc).__mro__}
    for name, state, text in _ERRORS:
        if name in names:
            extra = {}
            seconds = getattr(exc, "seconds", None)
            if state == "flood" and isinstance(seconds, int):
                extra["wait"] = seconds
                text = f"{text} {seconds} с"
            return ScriptError(text, state, **extra)
    if "database is locked" in str(exc).lower():
        # Файл держит программа, которая наших замков не берёт. О самой сессии мы
        # ничего не узнали — «busy», и прошлый итог проверки остаётся в силе.
        return ScriptError("файл сессии занят другим процессом — повторите позже", "busy")
    return ScriptError(f"{type(exc).__name__}: {exc}", "error")


def load_config(session_path: Path, json_path: Path | None = None) -> dict:
    """Проверенный конфиг аккаунта. JSON по умолчанию лежит рядом с сессией."""
    return tg_config.load(json_path or Path(session_path).with_suffix(".json"))


def make_client(session_path: Path, cfg: dict, *, flood_sleep_threshold: int = 0, **extra):
    """TelegramClient с отпечатком и прокси из JSON.

    Прокси обязателен — tg_config.load без него конфиг не пропустит. Порог флуда 0:
    скрипт не должен молча уснуть на минуту внутри запроса, пусть вернёт ошибку.
    """
    try:
        from telethon import TelegramClient
    except ImportError:
        raise ScriptError("на сервере не установлена библиотека telethon "
                          "(pip install -r requirements.txt)", "error") from None
    require_proxy_support()
    api_id, api_hash = tg_config.credentials(cfg)
    kwargs = tg_config.client_kwargs(cfg)
    kwargs["proxy"] = tg_config.parse_proxy(cfg["proxy_attach"])
    kwargs.update(extra)
    # Telethon сам добавит «.session», поэтому передаём путь без расширения.
    return TelegramClient(str(Path(session_path).with_suffix("")), api_id, api_hash,
                          flood_sleep_threshold=flood_sleep_threshold, **kwargs)


def require_proxy_support() -> None:
    """Без библиотеки python-socks Telethon прокси не использует — пишет об этом одно
    предупреждение и подключается напрямую, с адреса сервера. Для нас это не
    предупреждение, а отказ: все аккаунты вышли бы с одного адреса."""
    try:
        import python_socks  # noqa: F401
    except ImportError:
        raise ScriptError("на сервере не установлена библиотека python-socks — без неё "
                          "подключение пошло бы мимо прокси (pip install -r "
                          "requirements.txt)", "error") from None


async def connect(client, timeout: float = CONNECT_TIMEOUT) -> None:
    await asyncio.wait_for(client.connect(), timeout=timeout)


def self_request():
    """Запрос «кто я» — самый дешёвый из тех, что требуют авторизации."""
    from telethon import functions, types
    return functions.users.GetUsersRequest([types.InputUserSelf()])


async def authorized_me(client, timeout: float = CONNECT_TIMEOUT):
    """Профиль владельца сессии одним прямым запросом.

    НЕ через client.is_user_authorized(): тот ловит любую ошибку Telegram и отвечает
    «не авторизована». Флуд, бан и сбой сервера выглядели бы как мёртвая сессия, и
    рабочий аккаунт пошёл бы на замену. Здесь ошибка уходит наверх как есть, а
    explain() называет настоящую причину.
    """
    users = await asyncio.wait_for(client(self_request()), timeout=timeout)
    if not users:
        raise ScriptError("Telegram не вернул профиль аккаунта", "error")
    return users[0]


async def disconnect(client) -> None:
    try:
        await asyncio.wait_for(client.disconnect(), timeout=15)
    except Exception:
        pass


def profile(me) -> dict:
    """Что показываем на сайте об аккаунте. Телефон не отдаём: он есть в JSON."""
    return {"user_id": getattr(me, "id", None),
            "username": getattr(me, "username", None) or "",
            "first_name": getattr(me, "first_name", None) or "",
            "last_name": getattr(me, "last_name", None) or "",
            "premium": bool(getattr(me, "premium", False))}


# --- спамблок (@SpamBot) -----------------------------------------------------------
# Отвечает на языке аккаунта, поэтому признаки — на русском и английском.
_SPAM_FREE = ("good news", "no limits", "free as a bird", "свободен от", "хорошие новости",
              "нет ограничений")
_SPAM_LIMITED = ("limited", "ограничен", "restricted")
_SPAM_UNTIL = re.compile(r"(?:released on|lifted on|until|будут автоматически сняты|сняты|до)\s+"
                         r"([0-9][^\n]{3,40}?(?:UTC|\d{4}))", re.I)


def parse_spam(text) -> dict:
    """Ответ @SpamBot → {"spam": free|limited|unknown, "spam_until": дата или "",
    "spam_text": начало ответа}. «limited» без даты — блок бессрочный."""
    text = str(text or "").strip()
    low = text.lower()
    short = " ".join(text.split())[:300]
    if any(k in low for k in _SPAM_FREE):
        return {"spam": "free", "spam_until": "", "spam_text": short}
    if any(k in low for k in _SPAM_LIMITED):
        m = _SPAM_UNTIL.search(text)
        return {"spam": "limited", "spam_until": m.group(1).strip() if m else "", "spam_text": short}
    return {"spam": "unknown", "spam_until": "", "spam_text": short}


SPAM_WAIT = 15.0


async def spam_status(client, timeout: float = CONNECT_TIMEOUT, sleep=asyncio.sleep) -> dict:
    """Спрашивает @SpamBot (/start) и разбирает ответ. Любой сбой — «unknown» с
    причиной: проверка сессии из-за бота не должна проваливаться, сессия-то жива."""
    try:
        bot = await asyncio.wait_for(client.get_input_entity("SpamBot"), timeout)
        sent = await asyncio.wait_for(client.send_message(bot, "/start"), timeout)
        waited = 0.0
        while waited < SPAM_WAIT:
            await sleep(1.5)
            waited += 1.5
            for m in await asyncio.wait_for(client.get_messages(bot, limit=3), timeout):
                if m.id > sent.id and not m.out and (m.message or "").strip():
                    return parse_spam(m.message)
        return {"spam": "unknown", "spam_until": "", "spam_text": "SpamBot не ответил"}
    except Exception as exc:
        return {"spam": "unknown", "spam_until": "", "spam_text": "SpamBot: " + str(explain(exc))}


def emit(payload: dict) -> None:
    """Ответ скрипта: одна строка JSON в stdout (ASCII — консоль Windows не испортит)."""
    print(json.dumps(payload, ensure_ascii=True), flush=True)


def fail(exc: BaseException) -> int:
    """Печатает ошибку в формате ответа и возвращает код выхода 1."""
    err = explain(exc)
    emit({"status": "error", "state": err.state, "message": str(err), **err.extra})
    return 1


def session_arg(value: str) -> Path:
    """Путь к сессии из аргумента. Расширение дописываем, если его нет."""
    path = Path(value)
    if path.suffix.lower() != ".session":
        path = path.with_name(path.name + ".session")
    # Файла может не быть посреди замены сессии на новую: прежнюю уже завершили, а
    # новая ещё лежит в `_new`. Её поставит на место hold_session.
    if not path.is_file() and not tg_store.swap_ready(path.parent):
        raise ScriptError("файл сессии не найден", "files")
    return path


def hold_session(session_path: Path):
    """Занимает аккаунт на время работы скрипта (см. tg_lock) и возвращает замок —
    его надо отпустить в конце; если скрипт убьют, замок снимет ОС. Уже занят —
    ScriptError(busy): открывать сессию вторым процессом нельзя."""
    lock = tg_lock.session_lock(session_path)
    if not lock.acquire():
        raise ScriptError("с аккаунтом сейчас работает другой процесс — повторите позже",
                          "busy")
    try:
        finish_swap(session_path)
    except BaseException:
        lock.release()
        raise
    return lock


def finish_swap(session_path: Path) -> None:
    """Доводит до конца оборванное пересоздание сессии: готовая новая пара из `_new`
    встаёт на место прежней (см. tg_store.finish_swap). Звать под замком на аккаунт."""
    session_path = Path(session_path)
    try:
        tg_store.finish_swap(session_path.parent)
    except tg_store.TgStoreError as exc:
        raise ScriptError(str(exc), "files") from None
    if not session_path.is_file():
        raise ScriptError("файл сессии не найден", "files")
