"""Веб-приложение (Telegram Mini App) поверх той же БД, что и бот.

Бот остаётся «мотором» (фоновый воркер + пуш-уведомления). Здесь — удобный
интерфейс для людей: сотрудник запрашивает замену, выдающий вписывает креды,
админ видит всё. Действия пишутся в ту же SQLite — воркер бота их подхватывает.

Аутентификация — подпись Telegram initData (см. webauth). Отдельных логинов нет:
личность подтверждает Telegram, роль берём из той же системы ролей, что и бот.

Запуск (за Cloudflare Tunnel, наружу порты не открываем):
    uvicorn webapp:app --host 127.0.0.1 --port 8080
"""

import asyncio
import json
import os
import re
import shutil
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor

from contextlib import asynccontextmanager, contextmanager

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from pathlib import Path

from profiles import antik_names
from service import bot, worker
from core import db
from vk import login_schedule
from core import redact
from tg import tg_code, tg_config, tg_folders, tg_jobs, tg_lock, tg_login, tg_settings, tg_store
from core import undetectable
from vk import vk_edit
from panel import webauth
from core.paths import ROOT

WEBAPP_DIR = ROOT / "webapp"
LOGS_DIR = ROOT / "logs"     # скриншоты/дампы входа (logs/<имя>_XX_*.png)
INIT_MAX_AGE = int(os.environ.get("VK_WEBAPP_INIT_MAX_AGE", "86400"))
# Сессия сайта в браузере. Раньше жила сутки от входа и не продлевалась — выкидывало
# посреди работы. Теперь живёт SESSION_MAX_AGE с ПОСЛЕДНЕГО захода: раз в
# SESSION_RENEW_AFTER cookie перевыпускается со свежим временем. Права при этом не
# копятся: роль читается заново на каждом запросе (снятому с роли сессия не поможет).
SESSION_MAX_AGE = int(os.environ.get("VK_WEBAPP_SESSION_MAX_AGE", str(30 * 86400)))
SESSION_RENEW_AFTER = int(os.environ.get("VK_WEBAPP_SESSION_RENEW_AFTER", str(12 * 3600)))
if SESSION_MAX_AGE <= 0:                 # 0 у cookie — «удалить сразу», а не «без срока»
    SESSION_MAX_AGE = 30 * 86400
if not 0 < SESSION_RENEW_AFTER < SESSION_MAX_AGE:
    SESSION_RENEW_AFTER = SESSION_MAX_AGE // 2
# Срок жизни ссылки-автологина из бота (короткий: ссылка одноразовая по смыслу).
LINK_MAX_AGE = int(os.environ.get("VK_WEBAPP_LINK_MAX_AGE", "300"))
# Имя бота без @ — для кнопки «Войти через Telegram» на сайте.
BOT_USERNAME = os.environ.get("VK_BOT_USERNAME", "").lstrip("@")
COOKIE = "session"



@asynccontextmanager
async def _lifespan(_app):
    """Исполнитель фоновых задач Telegram живёт в этом же процессе (почему — см.
    tg_jobs). VK_TG_JOBS=0 его отключает: второй экземпляр сайта, поднятый для
    отладки на той же базе, не должен разбирать чужую очередь."""
    if os.environ.get("VK_TG_JOBS", "1") != "0":
        tg_jobs.runner.start()
    # правка профилей VK — по той же причине и с тем же выключателем
    if os.environ.get("VK_EDIT_JOBS", "1") != "0":
        vk_edit.runner.start()
    try:
        yield
    finally:
        tg_jobs.runner.stop()
        vk_edit.runner.stop()


app = FastAPI(title="ads-automation webapp", lifespan=_lifespan)
# Список аккаунтов — мегабайты однотипного JSON, и доска качает его раз в 15–45 секунд.
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)

_token_cache = {"v": None}


def _session_gen(chat_id) -> int:
    """Поколение сессий человека: «Выйти» его увеличивает, и все выданные ему раньше
    сессии сайта (в том числе скопированные с его браузера) перестают действовать."""
    with db.connect() as conn:
        return int(db.get_setting(conn, f"websess:{int(chat_id)}", "0") or 0)


def _bump_session_gen(chat_id) -> None:
    with db.connect() as conn:
        key = f"websess:{int(chat_id)}"
        db.set_setting(conn, key, str(int(db.get_setting(conn, key, "0") or 0) + 1), by="logout")


def _set_session_cookie(resp, payload: dict) -> None:
    # kind=web — сессия сайта; g — поколение (см. _session_gen). Ссылка входа из бота
    # подписана тем же секретом и того же вида, но без kind — сессией она не продлевается
    cid = int(payload["chat_id"])
    tok = webauth.make_session({"chat_id": cid, "username": payload.get("username"),
                                "kind": "web", "g": _session_gen(cid)}, _session_secret())
    resp.set_cookie(COOKIE, tok, max_age=SESSION_MAX_AGE, httponly=True,
                    secure=True, samesite="lax")


def _read_web_session(tok: str) -> dict | None:
    """Сессия сайта из cookie. Своя (kind=web) — до SESSION_MAX_AGE с последнего
    продления и пока не нажали «Выйти» (поколение совпадает). Без kind — выданные до
    продления сессий (и ссылка из бота, если её вставить вместо cookie) — как раньше:
    до INIT_MAX_AGE от выдачи и без продления."""
    s = webauth.read_session(tok, _session_secret(), 0)
    if not s or not s.get("chat_id"):
        return None
    age = time.time() - int(s.get("ts") or 0)
    if s.get("kind") == "web":
        if age > SESSION_MAX_AGE or int(s.get("g") or 0) != _session_gen(s["chat_id"]):
            return None
    elif INIT_MAX_AGE and age > INIT_MAX_AGE:
        return None
    return s


@app.middleware("http")
async def _renew_session(request: Request, call_next):
    """Продлевает сессию сайта, пока ею пользуются (см. SESSION_MAX_AGE). Не трогаем
    ответы, которые сами ставят или стирают cookie (вход, выход): иначе выход тут же
    отменился бы перевыпуском."""
    resp = await call_next(request)
    tok = request.cookies.get(COOKIE)
    if (not tok or resp.status_code >= 400 or "set-cookie" in resp.headers
            or request.url.path.startswith("/auth/")):
        return resp
    try:
        s = _read_web_session(tok)
        # только своя сессия (не ссылка из бота) и только тому, у кого есть роль
        if (s and s.get("kind") == "web" and time.time() - int(s.get("ts") or 0) > SESSION_RENEW_AFTER
                and bot._role(s["chat_id"], s.get("username"))):
            _set_session_cookie(resp, s)
    except Exception as exc:                    # продление — не повод ронять ответ
        print(f"[webapp] сессию не продлили: {exc!r}", flush=True)
    return resp


def _bot_token() -> str:
    if _token_cache["v"] is None:
        _token_cache["v"] = bot.load_token()
    return _token_cache["v"]


def _session_secret() -> str:
    """Секрет для подписи cookie-сессии — общий с ботом (см. webauth.session_secret),
    чтобы бот выдавал ссылку-автологин, а веб проверял её тем же ключом."""
    return webauth.session_secret(_bot_token(), os.environ.get("VK_WEBAPP_SECRET"))


def _user(chat_id, username, name=None) -> dict:
    """Единая точка: запоминаем контакт (и имя из ТГ) и считаем роль СВЕЖЕЙ.
    В ответ кладём отображаемое имя (name) — из ТГ-профиля, иначе из БД."""
    bot._remember_contact(chat_id, username, name)
    disp = (name or "").strip()
    if not disp:
        try:
            with db.connect() as conn:
                disp = db.get_name(conn, chat_id) or ""
        except Exception:
            disp = ""
    return {"chat_id": chat_id, "username": username, "name": disp,
            "role": bot._role(chat_id, username)}


def _tg_name(u: dict) -> str:
    """Имя Фамилия из объекта пользователя Telegram (initData)."""
    return " ".join(p for p in (u.get("first_name"), u.get("last_name")) if p).strip()


def current_user(request: Request,
                 x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data")) -> dict:
    """Аутентификация двумя путями:
    1) Mini App внутри Telegram — подпись initData в заголовке;
    2) сайт в браузере — cookie-сессия, выданная после входа через Login Widget."""
    if x_telegram_init_data:
        data = webauth.verify_init_data(x_telegram_init_data, _bot_token(), INIT_MAX_AGE)
        if data and data.get("user"):
            u = data["user"]
            return _user(u.get("id"), u.get("username"), _tg_name(u))
    tok = request.cookies.get(COOKIE)
    if tok:
        s = _read_web_session(tok)
        if s:
            return _user(s.get("chat_id"), s.get("username"))
    raise HTTPException(status_code=401, detail="Не авторизовано.")


def require(*roles):
    """Зависимость: пускает только указанные роли."""
    def dep(u: dict = Depends(current_user)) -> dict:
        if u["role"] not in roles:
            raise HTTPException(status_code=403, detail="Недостаточно прав.")
        return u
    return dep


# --- API ----------------------------------------------------------------------

class RequestBody(BaseModel):
    names: str = ""                 # имена через пробел/запятую/строки
    target: str = ""                # chat_id сотрудника, на кого оформить (пусто = на себя)
    # причина замены: ban_hook | suspicious | other:<текст>.
    # Длину НЕ режем валидатором (это дало бы пользователю невнятный 422 на длинную
    # вставку) — _norm_reason схлопывает пробелы и обрезает до REASON_TEXT_MAX.
    reason: str = ""


class FulfillItem(BaseModel):
    name: str
    login: str
    password: str
    clear: bool = False             # только черновик: поле стёрли нарочно
    proxy: str = ""                 # только /api/replace: прокси, вставленный вместе с кредами


class FulfillBody(BaseModel):
    items: list[FulfillItem]


class NamesBody(BaseModel):
    names: list[str] = []           # имена профилей (для повтора/отмены)


class LoginScheduleBody(BaseModel):
    interval_sec: int
    window_on: bool = False
    window_from: str = "01:00"
    window_to: str = "07:00"


class RoleBody(BaseModel):
    subject: str = ""               # @username или chat_id
    role: str = ""                  # admin | issuer | user


class FolderBody(BaseModel):
    names: list[str] = []           # имена профилей
    group: str = ""                 # облачная папка (cloud_group)


class ProxyItem(BaseModel):
    name: str
    proxy: str                      # host:port:login:pass
    shown: str = ""                 # что панель показывала у аккаунта до правки (прокси с профиля)
    guess: bool = False             # «Вернуть прежний»: прокси был догадкой из пачки — ею и остаётся


class ProxyBody(BaseModel):
    items: list[ProxyItem]


class VkIdItem(BaseModel):
    name: str
    vk_id: str = ""                 # id страницы VK; пустая строка — сброс


class VkIdBody(BaseModel):
    items: list[VkIdItem]


class NickBody(BaseModel):
    chat: str = ""                  # chat_id сотрудника
    nick: str = ""                  # его ник в антике (пусто = сбросить к @username)


def _index_profiles(profiles):
    """Поиск профиля по имени в готовом /list (см. undetectable.profile_finder). Из
    одноимённых — тот, что панель помнит за аккаунтом (его id в базе)."""
    try:
        with db.connect() as conn:
            known = db.known_profile_ids(conn)
    except Exception:
        known = set()
    return undetectable.profile_finder(profiles, known)


# Доска опрашивается часто и многими вкладками, а /list у антика бывает долгим (или антик
# завис — тогда до 90 с). Поэтому один запрос к антику на всех, ждём его недолго, а если не
# успел — берём прошлый список: статусы входов лежат в базе и антика ждать не должны.
LIST_WAIT, LIST_FIRST_WAIT = 3.0, 20.0           # второе — пока прошлого списка ещё нет
# Список моложе LIST_REUSE берём как есть; до LIST_STALE — тоже сразу, а новый тянем фоном.
LIST_REUSE, LIST_STALE = 10.0, 90.0
_list_lock = threading.Lock()
_list_job: Future | None = None
_list_last: tuple[float, list] | None = None     # (когда НАЧАЛИ запрос, профили)
_folder_moves: dict[str, tuple[float, str]] = {}  # имя → (когда, папка): перенесли из панели


def _fetch_list(job: Future, started: float) -> None:
    global _list_last
    try:
        profiles = undetectable.list_profiles()
    except BaseException as exc:
        job.set_exception(exc)
        return
    _list_last = (started, profiles)
    job.set_result(profiles)


def _recent_list() -> tuple[float, list] | None:
    """(когда начали запрос, профили) — свежий или недавний /list, не дольше LIST_WAIT.
    None — антик не ответил, и прошлого списка ещё нет."""
    global _list_job
    age = time.monotonic() - _list_last[0] if _list_last else None
    with _list_lock:
        job = _list_job
        if (job is None or job.done()) and (age is None or age >= LIST_REUSE):
            job = Future()
            threading.Thread(target=_fetch_list, args=(job, time.monotonic()), daemon=True).start()
            _list_job = job                       # после start(): не стартовал — не ждать его вечно
    if job and (age is None or age >= LIST_STALE):
        try:
            job.result(timeout=LIST_WAIT if _list_last else LIST_FIRST_WAIT)
        except Exception:                         # не успел или антик недоступен
            pass
    return _list_last


def _board_folders(names) -> dict:
    """Папки живых профилей для доски: как _live_folders, но не дольше LIST_WAIT."""
    last = _recent_list()
    if not last:
        return {}
    folders = _folders_in(last[1], names)
    for name, (at, group) in list(_folder_moves.items()):
        if at < last[0]:
            _folder_moves.pop(name, None)         # список новее переноса — он уже всё знает
        elif name in folders:
            folders[name] = group
    return folders


def _live_folders(names=None) -> dict:
    """Карта имя_аккаунта → облачная папка живого профиля одним вызовом /list.
    Сопоставление терпимо к пробелам/дубль-индексу. Пусто, если Undetectable
    недоступен — тогда папку доберёт фронт (loadDetStatus)."""
    try:
        profiles = undetectable.list_profiles()
    except Exception:
        return {}
    return _folders_in(profiles, names)


def _folders_in(profiles, names) -> dict:
    find = _index_profiles(profiles)
    m = {}
    for n in (names or []):
        p = find(n)
        if p:
            f = undetectable._folder_of(p)
            if f:
                m[n] = f
    return m


def _creds_issued(a: dict) -> bool:
    """Креды по аккаунту уже ВЫДАНЫ, а не набираются прямо сейчас.

    Важно для заявителя: пока заявка открыта (request='requested'), в тех же полях
    vk_login/vk_password лежит ЧЕРНОВИК выдающего (автосохранение по мере набора).
    Показывать его заявителю нельзя — он увидит недонабранное и чужую работу.
    После выдачи fulfill_request снимает request, и креды становятся окончательными."""
    return bool((a.get("vk_login") or a.get("vk_password"))
                and (a.get("request") or "") != "requested")


def _acc_view(a: dict, names: dict | None = None, req: dict | None = None,
              folders: dict | None = None, with_creds: bool = True,
              with_proxy: bool | None = None) -> dict:
    st = a.get("status")
    chat = str(a.get("requested_chat") or "")
    by = a.get("requested_by") or ""
    # для показа: имя из ТГ-профиля (по chat_id) → иначе @ник/сохранённое → иначе id
    disp = (names or {}).get(chat) or by or (("id " + chat) if chat else "")
    view = {
        "name": a.get("name"),
        "status": st,
        "label": bot.status_label(st),
        "cls": bot._status_class(st),           # ok | wait | problem | deleted — для цвета
        "requested_by": disp,
        "updated_at": a.get("updated_at") or "",
        "requested_chat": chat,                 # стабильный ключ группировки по сотруднику
        "folder": a.get("folder") or "",                        # желаемая папка (для создания профиля)
        "folder_guess": bool(a.get("folder_guess")),            # папка угадана по пачке — проверить
        "cloud_folder": (folders or {}).get(a.get("name")) or "",  # облачная папка живого профиля (сразу)
        # для группировки в тикеты: ticket — точный id пачки, requested_at — запасной
        # ключ для строк, заведённых до появления ticket
        "requested_at": ((req or {}).get(a.get("name")) or {}).get("at") or "",
        "ticket": ((req or {}).get(a.get("name")) or {}).get("ticket") or "",
        # место в заявке (как вписали); None — у заявок, поданных до этого поля
        "req_pos": ((req or {}).get(a.get("name")) or {}).get("pos"),
        "reason": a.get("reason") or "",                        # причина замены (код/other:текст)
        "new_profile": bool(a.get("new_profile")),              # профиля ещё нет, создаём с нуля
        "has_cookies": db.cookies_usable(a),   # куки ЕГО логина загружены → вход без пароля
        "cookies_stored": bool((a.get("cookies") or "").strip()),   # хранятся (любые) — можно снять
        "has_proxy": bool((a.get("proxy") or "").strip()),
        "has_folder": bool((a.get("folder") or "").strip()),
        "reason_label": bot.reason_label(a.get("reason")),      # человеко-понятная причина
    }
    # Логин/пароль: выдающему и админу — всегда, заявителю — по его аккаунтам и
    # только после выдачи (решает вызывающий, см. api_board).
    if with_creds:
        login_key = db.cookie_convert._login_key
        pend = (a.get("request") or "") == "requested"   # заявка открыта (только тогда креды — черновик)
        old_key = login_key(a.get("old_login") or "") if pend else ""
        old_pw = (a.get("old_pw_hash") or "") if pend else ""
        view.update({
            "login": a.get("vk_login") or "",
            "password": a.get("vk_password") or "",
            "vk_id": a.get("vk_id") or "",      # заявитель копирует его вместе с кредами
            # логин заменяемого аккаунта (нормализованный) и отпечаток его пароля — пока
            # заявка открыта: те же логин и пароль в строке — это старые данные, сайт их
            # подсвечивает. Тот же логин с новым паролем — новые данные, не старые.
            "old_key": old_key,
            "old_pw": old_pw,
            "creds_old": bool(old_key) and login_key(a.get("vk_login") or "") == old_key
                         and (not old_pw or db.pw_print(a.get("name"), a.get("vk_password")) == old_pw),
        })
    # Прокси — инфраструктура выдающего: заявителю не нужен (он работает внутри
    # готового профиля, прокси там уже прописан), поэтому по умолчанию идёт вместе
    # с ролью, а не с кредами.
    if with_creds if with_proxy is None else with_proxy:
        view.update({
            "proxy": a.get("proxy") or "",
            "proxy_guess": bool(a.get("proxy_guess")),          # прокси из пачки — надо проверить
        })
    return view


@app.get("/api/config")
def api_config():
    """Публичная конфигурация для фронтенда (имя бота для кнопки входа)."""
    return {"bot_username": BOT_USERNAME}


@app.get("/auth/tg")
def auth_tg(s: str = ""):
    """Ссылка-автологин из бота: бот подписал (chat_id, username) общим секретом.
    Проверяем короткоживущий токен и ставим полноценную cookie-сессию."""
    data = webauth.read_session(s, _session_secret(), max_age_sec=LINK_MAX_AGE)
    if not data or not data.get("chat_id"):
        raise HTTPException(status_code=401, detail="Ссылка входа недействительна или истекла.")
    bot._remember_contact(data.get("chat_id"), data.get("username"))
    resp = RedirectResponse("/", status_code=302)
    _set_session_cookie(resp, data)
    return resp


@app.get("/auth/logout")
def auth_logout(request: Request):
    # «Выйти» гасит все сессии сайта этого человека, а не только cookie в этом браузере:
    # сессия живёт месяц, и скопированная иначе пережила бы выход
    s = _read_web_session(request.cookies.get(COOKIE) or "")
    if s:
        _bump_session_gen(s["chat_id"])
    resp = RedirectResponse("/", status_code=302)
    resp.delete_cookie(COOKIE)
    return resp


@app.get("/api/me")
def api_me(u: dict = Depends(current_user)):
    return u


def _board_bucket(status) -> str:
    """Бакет заявки для сводки (то же деление, что на фронте): waiting/progress/
    problem/ready/cancelled."""
    cls = bot._status_class(status)
    if cls == "ok":
        return "ready"
    if cls == "problem":
        return "problem"
    if cls == "deleted":
        return "cancelled"
    return "waiting" if (status or "") == "requested" else "progress"


@app.get("/api/board")
def api_board(scope: str = "open", limit: int = 50,
              u: dict = Depends(require("admin", "issuer", "user"))):
    """Заявки текущего пользователя (его «доска») — по его chat_id, так что сотрудник
    видит только свои. По умолчанию отдаём ТОЛЬКО АКТИВНЫЕ (готовые/отменённые не тянем),
    чтобы ответ не рос бесконечно; scope=all — вместе с завершёнными. counts считаются
    всегда по ВСЕМ заявкам, чтобы сводка была честной."""
    with db.connect() as conn:
        accs = db.accounts_for_requester(conn, str(u["chat_id"]))
        names = db.list_names(conn)
        req = db.latest_requests(conn)          # чтобы фронт сгруппировал по заявкам (пачкам)
    counts = {"waiting": 0, "progress": 0, "problem": 0,
              "ready": 0, "cancelled": 0, "total": len(accs)}
    for a in accs:
        counts[_board_bucket(a.get("status"))] += 1
    scope = "all" if scope == "all" else "open"
    if scope != "all":                          # активные = не готовые и не отменённые
        accs = [a for a in accs
                if _board_bucket(a.get("status")) not in ("ready", "cancelled")]
    limit = max(1, min(int(limit or 50), 500))
    has_more = len(accs) > limit
    staff = u["role"] in ("admin", "issuer")
    # Заявитель получает логин/пароль по СВОИМ аккаунтам (доска и так отфильтрована
    # по его chat_id) и только по ВЫДАННЫМ — черновик выдающего ему не показываем.
    # Прокси остаётся у штата: заявитель работает внутри готового профиля.
    items = [_acc_view(a, names, req,
                       with_creds=staff or _creds_issued(a),
                       with_proxy=staff)
             for a in accs[:limit]]
    return {"items": items, "counts": counts, "has_more": has_more, "scope": scope}


def _norm_reason(reason: str) -> str | None:
    """Валидирует/нормализует причину замены. Возвращает код (`ban_hook`/`suspicious`)
    или `other:<текст>`; None — если причина не задана/некорректна."""
    r = (reason or "").strip()
    if not r:
        return None
    if r in ("ban_hook", "suspicious"):
        return r
    if r == "other" or r.startswith("other:"):
        # схлопываем переносы/пробелы и режем по длине: иначе длинный текст ломает
        # уведомление в Telegram (лимит 4096) и плодит уникальные строки в статистике
        txt = " ".join(r[len("other:"):].split())[:bot.REASON_TEXT_MAX] if r.startswith("other:") else ""
        return ("other:" + txt) if txt else None      # «Другое» без текста — невалидно
    return None


# Невидимые символы, которые приезжают при копировании из таблиц и мессенджеров
# (нулевой ширины, метки направления письма). Один такой в конце строки делал
# последним «словом» не прокси, и вся строка — вместе с тем, что стояло после имени, —
# уходила в имя профиля. Меняем на пробел, а не выбрасываем: слова не должны слипаться.
_INVISIBLE = undetectable.INVISIBLE
_PROXY_HOST = re.compile(r"^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
_INNER_COLON = re.compile(r"[^:]:[^:]")              # «что-то:что-то», а не «слово:» и не «:»
_IP_LIKE = re.compile(r"^[0-9]+(\.[0-9]+)+$")
# что не так со строкой заявки — словами, для окна «Заявка не отправлена»
REQUEST_LINE_PROBLEMS = {
    "creds": "после имени логин и пароль, а не прокси",
    "proxy": "прокси записан неверно",
    "unclear": "непонятно, где кончается имя",
    "noname": "нет имени профиля",
}


def _proxy_like(token: str) -> bool:
    """Похоже на прокси (пусть и записанный неверно), а не на логин с паролем: есть
    схема, либо первое поле — IP, либо хост с точкой (или localhost) и числовой порт."""
    if "://" in token:
        return True
    for side in token.rsplit("@", 1):                   # логин:пароль@хост:порт и наоборот
        parts = side.split(":")
        host, port = parts[0], parts[1] if len(parts) > 1 else ""
        if _IP_LIKE.match(host):
            return True
        if (host == "localhost" or _PROXY_HOST.match(host)) and port.isdigit():
            return True
    return False


def _parse_request_line(line: str):
    """Строка заявки «имя_профиля [прокси]» → (имя, прокси, что не так, исправленная
    строка).

    Имя — слова до первого, в котором есть «:» (в имени бывают пробелы, двоеточий не
    бывает). После имени допустим ровно один прокси в верном формате. Иначе — «что не
    так», ключ REQUEST_LINE_PROBLEMS:
      creds   — после имени логин:пароль (с прокси или без); раньше такой хвост либо
                отклонялся как «прокси в неверном формате», либо молча становился частью
                имени, и в списке аккаунтов появлялось имя с паролем внутри;
      proxy   — прокси есть, но записан неверно (поля, порт, схема, пробел внутри);
      unclear — двоеточие стоит отдельно от слов («логин : пароль», «Иван: …»): где
                кончается имя, наверняка не сказать, и имя в ответ не отдаём — в нём
                может оказаться логин;
      noname  — строка начинается не с имени.
    Исправленная строка есть только у creds: имя и прокси, если он там один, верный и
    стоит последним. Остальное человек правит сам — угадывать за него нельзя."""
    line = (line or "").translate(_INVISIBLE).strip()
    if not line:
        return "", "", "", ""
    toks = line.split()
    cut = next((i for i, t in enumerate(toks) if ":" in t), len(toks))
    name, extra = " ".join(toks[:cut]), toks[cut:]
    if not extra:
        return name, "", "", name
    if len(extra) == 1 and _valid_proxy(extra[0]) and name:
        return name, extra[0], "", name + " " + extra[0]
    if not _INNER_COLON.search(extra[0]):
        return "", "", "unclear", ""
    if not name:
        return "", "", "noname", ""
    rest = [t for t in extra if t.strip(":")]           # одиночные «:» — пустые поля
    like = [t for t in rest if _proxy_like(t)]
    if like and (len(like) == len(rest) or rest[0] in like):
        return name, "", "proxy", ""                    # один неверный, два, через пробел
    keep = like[0] if len(like) == 1 and like[0] == rest[-1] and _valid_proxy(like[0]) else ""
    return name, "", "creds", (name + " " + keep).strip()


def _split_name_proxy(line: str):
    """(имя, прокси) строки заявки. У строки, с которой что-то не так, прокси пуст —
    такие заявки отклоняются раньше (см. _request_problems)."""
    name, proxy, _kind, _fixed = _parse_request_line(line)
    return name, proxy


def _request_problems(raw: str):
    """Строки заявки, которые нельзя принять: ([{line, name, kind}], исправленный текст).
    В исправленном тексте у строк с логином и паролем остаётся имя (и прокси, если он
    там есть), пустые строки убраны, остальное — как набрано: такие строки человек
    правит сам. В списке — только имена и номера строк, без того, что стояло после
    имени: там бывают пароли."""
    wrong, fixed = [], []
    for i, line in enumerate((raw or "").split("\n"), 1):
        name, _proxy, kind, clean = _parse_request_line(line)
        if kind:
            wrong.append({"line": i, "name": name, "kind": kind})
        if line.strip():
            fixed.append(clean or line.strip())
    return wrong, "\n".join(fixed)


def _valid_proxy(proxy: str) -> bool:
    """Прокси в формате, который понимает создание профиля: ip:порт или
    ip:порт:логин:пароль (хост может быть и доменом). Ровно 2 или 4 поля — как
    разбирает решатель капчи (captcha_solver.parse_proxy). Без проверки в БД уходил
    любой токен с двоеточием — «логин:пароль» от VK, «10:30» — и профиль при замене
    создавался с ним вместо прокси. Схему (http://) не принимаем: её добавляет
    создание профиля, вышло бы http://http://."""
    parts = (proxy or "").strip().split(":")
    if len(parts) not in (2, 4) or not all(parts):
        return False
    host, port = parts[0], parts[1]
    if not _PROXY_HOST.match(host) or not re.fullmatch(r"[0-9]{1,5}", port) or not 0 < int(port) < 65536:
        return False
    if host.replace(".", "").isdigit():              # IP — ровно 4 числа до 255
        octets = host.split(".")
        return len(octets) == 4 and all(int(o) <= 255 for o in octets)
    return True


_proxy_key = vk_edit.proxy_key           # ip:порт — по нему узнаём один и тот же прокси


def _request_proxies(raw: str):
    """Прокси из текста заявки: [(имя, прокси)]. Только строки, которые заявка примет
    (см. _parse_request_line). Повтор имени не учитываем — как и сама заявка (берёт
    первую строку)."""
    pairs, seen = [], set()
    for line in (raw or "").split("\n"):
        name, proxy = _split_name_proxy(line)
        if not name or name in seen:
            continue
        seen.add(name)
        if proxy:
            pairs.append((name, proxy))
    return pairs


def _bad_proxy_error(names) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail="Прокси в неверном формате у: " + ", ".join(names)
               + ". Нужно ip:порт или ip:порт:логин:пароль.")


def _request_lines_error(wrong) -> HTTPException:
    """Отказ по строкам заявки. В тексте — только имена и номера строк."""
    if all(w["kind"] == "proxy" for w in wrong):
        return _bad_proxy_error([w["name"] for w in wrong])
    shown = [w["name"] or ("строка " + str(w["line"])) for w in wrong[:10]]
    more = len(wrong) - len(shown)
    return HTTPException(
        status_code=400,
        detail="Заявка не отправлена, строки записаны неверно: "
               + ", ".join(shown) + (f" и ещё {more}" if more else "")
               + ". В строке — имя профиля и, если нужно, прокси ip:порт:логин:пароль. "
                 "Логин и пароль аккаунта в заявку не пишут.")


def _proxy_shared(conn, pairs, viewer=None) -> list[dict]:
    """Кто ещё сидит на тех же прокси (ip:порт), включая совпадения внутри самой
    пачки. Общий прокси допустим (по схеме один прокси на номер в пачках одной
    чётности) — это только предупреждение, чтобы человек увидел, у кого такой же.
    viewer=(chat, ник) — смотрит сотрудник: показываем только его аккаунты (его
    папка или закреплён за ним), о чужих — ни имён, ни счёта (прокси — данные штата)."""
    if not pairs:
        return []
    batch: dict = {}
    for n, p in pairs:
        batch.setdefault(_proxy_key(p), []).append(n)
    moving = {n for n, _ in pairs}            # их прокси в БД сейчас сменится — не держатели
    holders: dict = {}
    for a in conn.execute("SELECT name, proxy, folder, status, action, requested_chat "
                          "FROM accounts WHERE proxy IS NOT NULL AND proxy != ''"):
        a = dict(a)
        k = _proxy_key(a["proxy"])
        if k in batch and a["name"] not in moving and not db.is_removed(a):
            if viewer is None or str(a["requested_chat"] or "") == viewer[0] \
                    or _folder_is_mine(a["folder"], viewer[1]):
                holders.setdefault(k, []).append(a["name"])
    out = []
    for n, p in pairs:
        k = _proxy_key(p)
        names = [m for m in batch[k] if m != n] + holders.get(k, [])
        if names:
            out.append({"name": n, "proxy": k, "with": names})
    return out


def _proxy_changes(olds: dict, pairs, show_old: bool = True) -> list[dict]:
    """У кого из pairs [(имя, прокси)] уже стоит ДРУГОЙ прокси: было → станет.
    olds — {имя: прежний прокси}. same_host — ip:порт тот же, меняются только логин и
    пароль. show_old=False — прежний адрес не отдаём (сотруднику: прокси — данные штата)."""
    out = []
    for name, proxy in pairs:
        old = (olds.get(name) or "").strip()
        if old and not _same_proxy(old, proxy):
            out.append({"name": name, "old": _proxy_key(old) if show_old else "",
                        "new": _proxy_key(proxy),
                        "same_host": _proxy_key(old) == _proxy_key(proxy)})
    return out


def _proxy_plain(proxy) -> str:
    """Прокси в виде host:port[:login:pass] — в каком его принимает назначение. В базе
    и на профиле встречаются записи login:pass@host:port и со схемой; не привёлся —
    отдаём как есть."""
    creds = _proxy_creds(proxy)
    plain = _proxy_key(proxy) + (":" + ":".join(creds) if creds else "")
    return plain if _valid_proxy(plain) else (proxy or "").strip()


def _proxy_creds(proxy) -> list:
    """Логин и пароль прокси — в любом из форматов, что понимает _proxy_key."""
    p = (proxy or "").strip().split("://")[-1]
    if "@" in p:
        a, b = p.rsplit("@", 1)
        return (a if re.match(r"^[\w.-]+:\d+$", b) else b).split(":")
    return p.split(":")[2:]


def _same_proxy(a: str, b: str) -> bool:
    """Тот же прокси: ip:порт без учёта регистра, логин/пароль — точно."""
    return _proxy_key(a) == _proxy_key(b) and _proxy_creds(a) == _proxy_creds(b)


def _names_of(raw: str) -> list:
    """Имена профилей из текста заявки (без прокси) — для предварительных проверок."""
    out = []
    for line in (raw or "").split("\n"):
        n, _ = _split_name_proxy(line)
        if n:
            out.append(n)
    return out


def _nick_of(conn, chat: str) -> str:
    """Ник сотрудника в антике (по нему подписаны его папки); иначе @username."""
    return (db.get_nick(conn, str(chat)) or _default_nick(conn, str(chat)) or "").strip().lower().lstrip("@")


def _folder_is_mine(folder: str, nick: str) -> bool:
    """Папка принадлежит этому сотруднику? Сравнение как в api_employee_all_profiles:
    имя папки содержит его ник («Рилликс 4» ↔ ник «рилликс»)."""
    return bool(nick and folder and nick in folder.strip().lower())


@app.post("/api/request")
def api_request(body: RequestBody, u: dict = Depends(require("admin", "issuer", "user"))):
    """Создать заявки на замену. Каждая строка: `имя_профиля [прокси]` — прокси
    (host:port[:login:pass]) необязателен, сохраняется на аккаунт, чтобы профиль
    создался С НИМ при замене. Причина замены обязательна. Сотрудник (user) оформляет
    заявку только на себя (target игнорируется); админ/выдающий могут указать target."""
    reason = _norm_reason(body.reason)
    if not reason:
        raise HTTPException(status_code=400, detail="Укажите причину замены.")
    wrong, _fixed = _request_problems(body.names)
    if wrong:                                       # до записи: заявка целиком или никак
        raise _request_lines_error(wrong)
    target = (body.target or "").strip()
    if u["role"] == "user":                         # сотрудник — всегда на себя
        target = ""
    created, seen, names_made, foreign = 0, set(), [], []
    ticket = db.new_ticket()        # одна заявка = один id, даже если её подали секунда в секунду
    # для проверки «своей» папки: живые папки тянем ОДНИМ запросом, а не по имени
    live_folders = _live_folders(_names_of(body.names)) if u["role"] == "user" else {}
    with db.connect() as conn:
        if target:                                  # на конкретного сотрудника
            chat = target
            who = db.get_name(conn, target) or ("id " + target)
        else:                                       # на себя
            chat = str(u["chat_id"])
            who = u["username"] or str(u["chat_id"])
        nick = _nick_of(conn, chat) if u["role"] == "user" else ""
        known = db.known_names(conn, _names_of(body.names))
        for raw in (body.names or "").split("\n"):
            asked, proxy = _split_name_proxy(raw)
            name = known.get(asked, "")             # как аккаунт записан в панели
            if not name or name in seen:
                continue
            seen.add(name)
            # Сотрудник не может перехватить ЧУЖОЙ аккаунт (имена профилей
            # предсказуемы, а после выдачи заявитель видит креды). «Свой» — это его
            # папка: исторически все заявки подавал выдающий, и по прошлому заявителю
            # владение определять нельзя. Папку берём из БД, а если её там нет —
            # из живого профиля (одним запросом на всю пачку, best-effort).
            if u["role"] == "user":
                owner = db.owner_chat(conn, name)
                if owner and owner != chat:
                    acc = db.get_account(conn, name) or {}
                    folder = (acc.get("folder") or "").strip() or live_folders.get(asked, "")
                    if not _folder_is_mine(folder, nick):
                        foreign.append(name)
                        continue
            if db.request_replacement(conn, name, requested_by=who, requested_chat=chat,
                                      reason=reason, ticket=ticket, pos=len(seen) - 1):
                created += 1
                names_made.append(name)
                if proxy:
                    db.set_proxy(conn, name, proxy)     # указан явно → подтверждён (guess=0)
        # уведомление «Новая заявка» выдающим намеренно НЕ шлём (по просьбе — лишний шум)
    if not seen:
        raise HTTPException(status_code=400, detail="Не разобрал имена профилей.")
    if foreign and not created:
        raise HTTPException(
            status_code=403,
            detail="Эти профили не в ваших папках: " + ", ".join(foreign)
                   + ". Если они всё-таки ваши — попросите выдающего оформить заявку "
                     "на вас, после этого они закрепятся за вами.")
    # Ловим опечатки в именах СРАЗУ (как превью в боте): иначе профиль не найдётся
    # только на этапе входа, часами позже. Не блокируем — Undetectable может лежать,
    # да и профиль иногда создаётся позже; просто предупреждаем.
    unknown = sorted(bot._unknown_profiles(names_made)) if names_made else []
    # ticket и chat — чтобы панель сразу открыла созданную заявку (у кого она и какая)
    return {"created": created, "foreign": foreign, "unknown": unknown, "names": names_made,
            "ticket": ticket if created else "", "chat": chat if created else ""}


@app.post("/api/request/preview")
def api_request_preview(body: RequestBody, u: dict = Depends(require("admin", "issuer", "user"))):
    """Проверка прокси заявки ДО отправки, ничего не пишет: bad — прокси в неверном
    формате; changes — у аккаунта уже стоит другой прокси, заявка его заменит
    (было → станет); shared — такой прокси уже стоит у других аккаунтов.
    Сотруднику прежний прокси не показываем (прокси — данные штата), в shared — только
    его аккаунты, а чужие строки заявки (их api_request всё равно пропустит) не
    разбираем вовсе. «Свой» — по тем же правилам, что в api_request (папка из БД,
    а если её нет — из живого профиля).
    same_host — у аккаунта тот же ip:порт, меняются только логин/пароль.
    wrong — строки, которые заявка не примет ([{line, name, kind}], kind — ключ
    REQUEST_LINE_PROBLEMS); fixed — тот же текст заявки без логинов и паролей после имён."""
    pairs = _request_proxies(body.names)
    wrong, fixed = _request_problems(body.names)
    bad = list(dict.fromkeys(w["name"] for w in wrong if w["name"]))   # прежнее поле ответа
    staff = u["role"] in ("admin", "issuer")
    chat = str(u["chat_id"])
    live_folders = _live_folders([n for n, _ in pairs]) if pairs and not staff else {}
    with db.connect() as conn:
        nick = None if staff else _nick_of(conn, chat)
        known = db.known_names(conn, [n for n, _ in pairs])
        live_folders = {known.get(n, n): f for n, f in live_folders.items()}
        first: dict = {}
        for n, p in pairs:
            first.setdefault(known[n], p)
        pairs = list(first.items())
        accs = {n: db.get_account(conn, n) or {} for n, _ in pairs}
        if not staff:
            def _mine(name):
                acc = accs[name]
                owner = str(acc.get("requested_chat") or "")
                folder = (acc.get("folder") or "").strip() or live_folders.get(name, "")
                return not owner or owner == chat or _folder_is_mine(folder, nick)
            pairs = [(n, p) for n, p in pairs if _mine(n)]
        changes = _proxy_changes({n: accs[n].get("proxy") for n, _ in pairs}, pairs,
                                 show_old=staff)
        shared = _proxy_shared(conn, pairs, None if staff else (chat, nick))
    return {"bad": bad, "wrong": wrong, "fixed": fixed if wrong else "",
            "changes": changes, "shared": shared}


def _antik_names(names) -> set | None:
    """Имена профилей в антике — для _no_profile. Один /list и ДО транзакции: запрос на
    каждый аккаунт внутри неё держал запись в базу, и бот с панелью ждали. None — антик
    не ответил или не нужен (у всех аккаунтов профиль записан в базе)."""
    want = list({(n or "").strip() for n in names} - {""})
    with db.connect() as conn:
        accs = [db.get_account(conn, n) for n in want]
    if all(not a or a.get("cloud_id") or a.get("profile_id") for a in accs):
        return None
    try:
        return {undetectable.norm_name(p.get("name")) for p in undetectable.list_profiles()
                if isinstance(p, dict)}
    except Exception:
        return None


def _no_profile(acc: dict, antik: set | None) -> bool:
    """У аккаунта нет живого профиля в Undetectable? Сначала дешёвая проверка по БД
    (нет ни cloud_id, ни profile_id), затем по именам из антика — профиль могли
    создать вручную. Если антик недоступен — считаем, что профиль есть (не мешаем)."""
    if acc.get("cloud_id") or acc.get("profile_id") or antik is None:
        return False
    return undetectable.norm_name(acc.get("name")) not in antik


def _need_proxy(conn, names, profiles) -> set:
    """Имена, которым НЕЛЬЗЯ ставить замену: профиля в антике нет (его придётся
    создавать), а прокси не задан — создание без прокси нам не годится, и без этой
    проверки аккаунт уходил в цикл «профиль не найден».
    Best-effort: если Undetectable недоступен — не блокируем (проверить нечем).
    profiles — /list из снимка антика (None — антик недоступен; пустой список — антик
    ответил, профилей нет)."""
    names = [n for n in names if n]
    if not names:
        return set()
    if profiles is None:
        return set()
    find = _index_profiles(profiles)
    need = set()
    for n in names:
        if find(n):
            continue                                   # профиль есть — прокси возьмётся с него
        acc = db.get_account(conn, n) or {}
        if not ((acc.get("proxy") or "").strip() or db.old_profile(acc).get("proxy")):
            need.add(n)                                # нет и от профиля, удалённого сорвавшейся заменой
        elif acc.get("cloud_id") or acc.get("profile_id"):
            continue
    return need


def _panel_names(conn, body) -> None:
    """Имена строк — как аккаунты записаны в панели (лишний пробел, регистр): вставленный
    список иначе не нашёл бы заявку или завёл бы вторую запись того же аккаунта."""
    known = db.known_names(conn, [it.name for it in body.items])
    for it in body.items:
        it.name = known[(it.name or "").strip()]


@app.post("/api/fulfill")
def api_fulfill(body: FulfillBody, u: dict = Depends(require("admin", "issuer"))):
    """Выдать креды под заявки (ставит action=replace, воркер пересоздаст и войдёт)."""
    done, missing, need_proxy, taken = [], [], [], []
    antik = worker.antik_snapshot()        # сеть — до транзакции; один /list на всю выдачу
    with db.connect() as conn:
        _panel_names(conn, body)
        blocked = _need_proxy(conn, [(it.name or "").strip() for it in body.items], antik.profiles)
        db.lock_writes(conn)
        idx = db.LoginIndex(conn, antik)   # один снимок логинов; осколки (профиль удалён) не держат
        for it in body.items:
            name = (it.name or "").strip()
            pwd = (it.password or "").strip()
            login = bot._vk_login_form((it.login or "").strip())
            if not (name and login and pwd):     # без полных кредов — не ставим replace
                missing.append(name or "(без имени)")
                continue
            if name in blocked:                  # профиля нет и прокси не задан
                need_proxy.append(name)
                continue
            try:
                ok = db.fulfill_request(conn, name, login, pwd, idx=idx)
            except db.LoginTakenError as exc:    # логин уже у другого аккаунта — не выдаём
                taken.append(_taken_line(name, exc))
                continue
            (done if ok else missing).append(name)
    return {"done": done, "missing": missing, "need_proxy": need_proxy, "taken": taken}


@app.post("/api/replace")
def api_replace(body: FulfillBody, u: dict = Depends(require("admin", "issuer"))):
    """Пакетная замена: вставили список `имя логин:пароль` — все встают в очередь
    на пересоздание+вход СРАЗУ, даже без предварительной заявки от сотрудника."""
    return replace_items(body)


def replace_items(body: FulfillBody, allow=None) -> dict:
    """Пакетная замена (см. api_replace). allow(аккаунт|None) -> bool — кого можно
    трогать; проверяется под блокировкой записи, рядом с самой записью (агент: только
    упавшие и не занятые). Отказанные — в refused."""
    done, bad, need_proxy, taken, refused = [], [], [], [], []
    antik = worker.antik_snapshot()        # сеть — до транзакции; один /list на всю выдачу
    with db.connect() as conn:
        _panel_names(conn, body)
        blocked = _need_proxy(conn, [(it.name or "").strip() for it in body.items], antik.profiles)
        db.lock_writes(conn)
        idx = db.LoginIndex(conn, antik)   # один снимок логинов; осколки (профиль удалён) не держат
        for it in body.items:
            name = (it.name or "").strip()
            pwd = (it.password or "").strip()
            login = bot._vk_login_form((it.login or "").strip())
            proxy = re.sub(r"\s+", "", it.proxy or "")
            if allow is not None and not allow(db.get_account(conn, name)):
                refused.append(name or "(без имени)")
            elif not (name and login and pwd) or (proxy and not _valid_proxy(proxy)):
                bad.append(name or "(без имени)")
            elif name in blocked and not proxy:  # профиля нет и прокси не задан
                need_proxy.append(name)
            else:
                try:
                    db.queue_replacement(conn, name, login, pwd, idx=idx)
                except db.LoginTakenError as exc:  # логин уже у другого аккаунта — не выдаём
                    taken.append(_taken_line(name, exc))
                    continue
                if proxy:                # строка уже есть; профиль создастся с этим прокси
                    db.set_proxy(conn, name, proxy)
                    db.log_event(conn, name, "proxy", "назначен прокси")
                done.append(name)
    return {"done": done, "bad": bad, "need_proxy": need_proxy, "taken": taken, "refused": refused}


def _taken_line(name: str, exc) -> str:
    """Строка отчёта: кому не выдали и у кого этот логин уже стоит."""
    return f"{name}: логин {exc.login} уже выдан — {', '.join(exc.owners)}"


@app.post("/api/draft")
def api_draft(body: FulfillBody, u: dict = Depends(require("admin", "issuer"))):
    """Авто-сохранение ЧЕРНОВИКА кредов под пендинг-заявки (без запуска выдачи).
    Чтобы введённое одним выдающим видели все и оно не терялось при закрытии
    вкладки. Пишет только в заявки (db.save_draft фильтрует request='requested')."""
    saved = []
    with db.connect() as conn:
        for it in body.items:
            name = (it.name or "").strip()
            if name and db.save_draft(conn, name, (it.login or "").strip(),
                                      (it.password or "").strip(), clear=it.clear):
                saved.append(name)
    return {"saved": saved}


@app.get("/api/status")
def api_status(u: dict = Depends(require("admin", "issuer"))):
    """Сводка: счётчики по статусам, выдано за сегодня/неделю, проблемы по типам,
    нагрузка по сотрудникам."""
    from collections import Counter
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    today0 = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
    week0 = (now - timedelta(days=7)).isoformat(timespec="seconds")
    with db.connect() as conn:
        accs = db.list_accounts(conn)
        names = db.list_names(conn)
        issued_today = db.count_fulfilled_since(conn, today0)   # «выдано» = креды вписаны (fulfilled_at)
        issued_week = db.count_fulfilled_since(conn, week0)
        load = db.load_by_requester(conn)
        reasons_all = db.reasons_since(conn)                    # разбивка замен по причине (всего)
        requested_today = db.count_requested_since(conn, today0)
        requested_week = db.count_requested_since(conn, week0)
        by_folder = db.replacements_folders(conn)      # замены с папкой — клиенты
    by = Counter(a.get("status") or "—" for a in accs)
    pending = sum(1 for a in accs if (a.get("action") or "").strip())
    prob = Counter(a.get("status") for a in accs if bot._status_class(a.get("status")) == "problem")
    load_by_person = [
        {"name": names.get(str(r["chat"])) or r.get("by_") or ("id " + str(r["chat"])),
         "count": r["count"]}
        for r in load[:8]]
    return {
        "total": len(accs),
        "pending_actions": pending,
        "issued_today": issued_today,
        "issued_week": issued_week,
        "problems_by_type": [{"status": s, "label": bot.status_label(s), "count": n}
                             for s, n in prob.most_common()],
        "load_by_person": load_by_person,
        "by_status": [{"status": s, "label": bot.status_label(s), "count": n}
                      for s, n in by.most_common()],
        "requested_today": requested_today,
        "requested_week": requested_week,
        # топ причин; свободные «Другое» схлопываем в один бакет, иначе список
        # растёт с каждым уникальным текстом
        "reasons": _reasons_view(reasons_all),
        # по КЛИЕНТАМ (чьи аккаунты меняем) — клиента определяет папка, а не заявитель
        "clients": _clients_view(by_folder, today0, week0),
    }


# Служебные слова в названиях папок: «Горилла 2 пачка», «Альва 3 папка»,
# «Пачка 3 Эссенс ВК» — всё это один клиент в разных пачках.
_FOLDER_NOISE = {"пачка", "пачки", "пачку", "папка", "папки", "вк", "vk", "pack"}


def _client_of(folder: str) -> str:
    """Имя клиента из названия папки: убираем номер пачки и служебные слова.

    «Рилликс 2» → «Рилликс», «Альва 3 папка» → «Альва», «Пачка 3 Эссенс ВК» →
    «Эссенс». Номер в папке — это ПАЧКА, а клиент во всех своих пачках один."""
    toks = [t for t in re.split(r"[\s_·—–-]+", (folder or "").strip()) if t]
    keep = [t for t in toks
            if not t.isdigit() and t.lower().strip(".") not in _FOLDER_NOISE]
    return " ".join(keep)


def _clients_view(rows: list[dict], today0: str, week0: str, top: int = 20) -> list[dict]:
    """Замены по клиентам: всего / за неделю / сегодня / доведено до входа.
    Сортировка по неделе — сверху те, кем занимаемся сейчас."""
    agg: dict = {}
    for r in rows:
        c = _client_of(r.get("folder")) or "без папки"
        d = agg.setdefault(c, {"client": c, "total": 0, "week": 0, "today": 0, "done": 0})
        d["total"] += 1
        at = r.get("requested_at") or ""
        if at >= week0:
            d["week"] += 1
        if at >= today0:
            d["today"] += 1
        if r.get("result") in ("logged_in", "already_logged_in"):
            d["done"] += 1
    out = sorted(agg.values(), key=lambda x: (-x["week"], -x["total"], x["client"]))
    return out[:top]


def _reasons_view(rows: list[dict], top: int = 10) -> list[dict]:
    """Разбивка по причинам для статистики: коды — как есть, все `other:*` — одной
    строкой «Другое», результат ограничен top."""
    coded, other = {}, 0
    for r in rows:
        code = (r["reason"] or "").strip()
        if code.startswith("other:"):
            other += r["count"]
        else:
            coded[code] = coded.get(code, 0) + r["count"]
    out = [{"reason": c, "label": bot.reason_label(c) or "— без причины", "count": n}
           for c, n in coded.items()]
    if other:
        out.append({"reason": "other", "label": bot.REASON_LABELS["other"], "count": other})
    out.sort(key=lambda x: -x["count"])
    return out[:top]


# С какого дня профили VK заполняет панель. Заявки до него заполняли руками, отметок о
# них нет — не заставляем их все «открыться» заново
VK_FILL_SINCE = "2026-12-19"


def _vk_fill(it: dict, edit: dict | None) -> str:
    """Заполнен ли профиль VK у выданного аккаунта: ok | run (в очереди или правится) |
    wait (не правили или вышло не всё) | "" — не относится (не выдан, старая заявка).
    Правка до последней заявки — про прежнюю страницу, её не считаем."""
    asked = it.get("requested_at") or ""
    if it.get("cls") != "ok" or asked < VK_FILL_SINCE:
        return ""
    if not edit or (edit.get("created_at") or "") < asked:
        return "wait"
    st = edit.get("status")
    return "ok" if st == "ok" else "run" if st in db.VK_EDIT_LIVE else "wait"


@app.get("/api/accounts")
def api_accounts(u: dict = Depends(require("admin", "issuer"))):
    """Все аккаунты со статусами — для вкладки «Аккаунты» и очереди проблем.
    Поиск/фильтр делает фронтенд (набор небольшой)."""
    with db.connect() as conn:
        known = [r[0] for r in conn.execute("SELECT name FROM accounts")]
    folders = _board_folders(known)                 # облачные папки сразу
    # базу читаем ПОСЛЕ антика: иначе за время его ответа статусы успевают устареть
    with db.connect() as conn:
        accs = db.list_accounts(conn)
        names = db.list_names(conn)
        req = db.latest_requests(conn)
        synced = db.setting_updated_at(conn, worker.ORPHAN_SETTING_KEY)
        # правка профилей VK — только админу: ему же и запускать её
        edits = db.vk_edit_latest(conn) if u["role"] == "admin" else {}
    items = [_acc_view(a, names, req, folders) for a in accs]
    for it in items:
        if it["name"] in edits:
            it["vk_edit"] = _vk_edit_view(edits[it["name"]])
        if u["role"] == "admin":
            it["fill"] = _vk_fill(it, edits.get(it["name"]))
    # antik_at — когда панель последний раз сверялась с антиком (папки, удалённые профили)
    return {"items": items, "antik_at": synced}


# Одна сверка за раз: /list большого облака идёт десятки секунд, а нетерпеливые нажатия
# подряд только заняли бы антик одинаковыми запросами.
_antik_sync_lock = threading.Lock()


class AntikSyncBody(BaseModel):
    confirm: list[str] = []         # аккаунты без профиля, чьи логины оператор освобождает


def _antik_sync_refusal(info: dict) -> str:
    """Почему сверка по кнопке ничего не изменила — словами для оператора."""
    reason = info.get("reason")
    if reason == "suspicious":
        return (f"Антик не показал профили у {info.get('found')} из {info.get('candidates')} "
                "аккаунтов. Так бывает, когда он ещё не дочитал облако, поэтому ничего не "
                "меняем — попробуйте через пару минут. Если профили действительно удалили "
                "пачкой, снимите эти аккаунты через «🗑 Убрать из очереди» в боте.")
    if reason == "empty":
        return "Антик вернул пустой список профилей — сверка отменена."
    return "Антик не отвечает — сверить не удалось. Попробуйте через минуту."


@app.post("/api/antik/sync")
def api_antik_sync(body: AntikSyncBody | None = None,
                   u: dict = Depends(require("admin", "issuer"))):
    """Сверка с антиком по кнопке (сама она идёт раз в несколько часов, bot._orphan_scan):
    папки в панели ← папки живых профилей, плюс аккаунты, чей профиль в антике удалён.
    Такой аккаунт перестаёт держать свой логин — без сверки повторная выдача этого логина
    упиралась в «логин уже занят» до следующего фонового прогона.

    В два шага, чтобы один неполный /list не освободил логины живых аккаунтов: первый
    вызов только показывает, у кого профиля нет (pending); второй — с confirm=[имена] —
    отмечает тех из них, кого нет и в новом, свежем /list. Итого два ответа антика и
    человек, который видел имена. Пустой или подозрительно короткий /list не меняет
    ничего. О новых отметках админам уходит то же сообщение, что от фоновой сверки."""
    if not _antik_sync_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Сверка уже идёт — подождите.")
    try:
        confirm = {n for n in (body.confirm if body else []) if n}
        admins = bot._admin_all() if confirm else set()    # читает роли — до транзакции сверки
        # первый шаг сверки: сразу правим имена с лишними пробелами и слитным номером
        tidied = antik_names.tidy(limit=antik_names.TIDY_BY_HAND) if not confirm else {}
        info: dict = {}
        res = bot._orphan_scan(info, only=confirm, notify=admins)
        if res is None:
            return {"ok": False, "reason": info.get("reason") or "unavailable",
                    "message": _antik_sync_refusal(info)}
        marked, new = res
        seen = time.monotonic()
        _folder_moves.update({n: (seen, cur) for n, _old, cur in info.get("moved") or []})
        return {"ok": True, "profiles": info.get("profiles") or 0,
                "moved": [{"name": n, "old": old, "new": cur}
                          for n, old, cur in info.get("moved") or []],
                "orphans": sorted(marked),                 # логин не держат (отмечены)
                "pending": info.get("pending") or [],      # профиля нет, ждут подтверждения
                "freed": sorted(new),                      # отмечены этим вызовом
                "names": {k: (info.get("names") or {}).get(k) or []      # имя в антике другое
                          for k in ("rename", "skipped")},
                # имена, исправленные сейчас: одно и то же имя в антике и в панели — одна строка
                "tidied": [{"name": old, "new": new} for new, old in
                           {n: o for o, n in tidied.get("panel", []) + tidied.get("antik", [])}.items()],
                "antik_at": db._now()}
    finally:
        _antik_sync_lock.release()


class AntikNamePair(BaseModel):
    name: str
    new: str


class AntikNamesBody(BaseModel):
    names: list[str] = []            # показать, что поменяется у этих аккаунтов
    take: list[AntikNamePair] = []   # поменять: пары, которые человек увидел


@app.post("/api/antik/names")
def api_antik_names(body: AntikNamesBody, u: dict = Depends(require("admin", "issuer"))):
    """«Взять имя из антика» (antik_names): сначала показ, потом те же пары — на запись."""
    try:
        profiles = undetectable.list_profiles()               # сеть — до транзакции
    except Exception:
        profiles = []
    if not profiles:
        raise HTTPException(status_code=503, detail="Антик не ответил — попробуйте через минуту.")
    with db.connect() as conn:
        if body.take:
            return antik_names.take(conn, profiles, [(x.name, x.new) for x in body.take],
                                    by=u.get("name") or u.get("username") or "")
        return antik_names.plan(conn, profiles, body.names)


@app.get("/api/account_log")
def api_account_log(name: str = "", u: dict = Depends(require("admin", "issuer"))):
    """Пошаговый лог событий аккаунта (для дровера «что происходило с аккаунтом»)."""
    name = (name or "").strip()
    with db.connect() as conn:
        items = db.account_log(conn, name)
    for it in items:                      # человекочитаемый ярлык для смен статуса
        if it.get("kind") == "status":
            it["label"] = bot.status_label(it.get("detail"))
    return {"name": name, "items": items}


@app.get("/api/account_shots")
def api_account_shots(name: str = "", u: dict = Depends(require("admin", "issuer"))):
    """Скриншоты входа этого аккаунта (logs/<имя>_XX_*.png), новые сверху. Только имена
    файлов — сама картинка отдаётся /api/shot. Пусто, если папки/файлов нет."""
    name = (name or "").strip()
    if not name or not LOGS_DIR.exists():
        return {"shots": []}
    shots = []
    prefix = name + "_"
    try:
        for f in LOGS_DIR.iterdir():
            if f.is_file() and f.name.startswith(prefix) and f.name.lower().endswith(".png"):
                shots.append({"file": f.name, "ts": int(f.stat().st_mtime),
                              "step": f.name[len(prefix):-4].replace("_", " ")})
    except Exception:
        return {"shots": []}
    shots.sort(key=lambda s: s["file"])   # по номеру шага: 01 → 01b → 03 → 05
    return {"shots": shots}


@app.get("/api/shot")
def api_shot(file: str = "", u: dict = Depends(require("admin", "issuer"))):
    """Отдаёт один PNG-скриншот из logs/. Защита от обхода пути: берём только basename,
    разрешаем лишь *.png внутри LOGS_DIR."""
    base = os.path.basename((file or "").strip())        # срезаем любые каталоги/..
    if not base.lower().endswith(".png"):
        raise HTTPException(status_code=400, detail="Только .png")
    path = (LOGS_DIR / base).resolve()
    if path.parent != LOGS_DIR.resolve() or not path.is_file():
        raise HTTPException(status_code=404, detail="Скриншот не найден")
    return FileResponse(str(path), media_type="image/png")


@app.get("/api/replacements")
def api_replacements(name: str = "", u: dict = Depends(require("admin", "issuer"))):
    """История замен профиля — по одной записи на замену (для карточки аккаунта)."""
    name = (name or "").strip()
    with db.connect() as conn:
        acc = db.get_account(conn, name)
        items = db.replacements_for(conn, name)
        names = db.list_names(conn)
    return {
        "name": name,
        "account": _acc_view(acc, names) if acc else None,
        "items": [{
            "requested_by": r.get("requested_by") or "",
            "requested_at": r.get("requested_at") or "",
            "fulfilled_at": r.get("fulfilled_at") or "",
            "finished_at": r.get("finished_at") or "",
            "result": r.get("result") or "",
            "result_label": bot.status_label(r.get("result")) if r.get("result") else "",
        } for r in items],
    }


@app.post("/api/retry")
def api_retry(body: NamesBody, u: dict = Depends(require("admin", "issuer"))):
    """Повторить вход для упавших: сброс в 'created' + обнуление попыток (как
    retry_failed.py). Разрешаем только для проблемных статусов, чтобы не сбить
    аккаунт в работе."""
    retried, skipped, no_profile = [], [], []
    antik = _antik_names(body.names)
    with db.connect() as conn:
        for n in body.names:
            n = (n or "").strip()
            if not n:
                continue
            acc = db.get_account(conn, n)
            if not acc or bot._status_class(acc.get("status")) != "problem":
                skipped.append(n)
                continue
            if db.resume_action(conn, n):      # замена не закончена — повторяем её, а не вход
                retried.append(n)
                continue
            # без профиля повторять ВХОД бессмысленно — нужен «Заменить» (создать
            # профиль). Иначе аккаунт снова уходит в очередь на вход и цикл повторяется.
            if _no_profile(acc, antik):
                no_profile.append(n)
                continue
            db.set_status(conn, n, "created")
            db.reset_attempts(conn, n)
            retried.append(n)
    return {"retried": retried, "skipped": skipped, "no_profile": no_profile}


# Потолок на файл кук: их набор — это десятки килобайт; мегабайт означает «не тот
# файл», и лучше отказать, чем принять мусор.
COOKIES_MAX_BYTES = 2 * 1024 * 1024


_DUP_DOWNLOAD = re.compile(r"\s*\(\d+\)$")


def _clean_stem(fname: str) -> str:
    """Имя файла без расширения и без « (1)», который браузер дописывает к повторно
    скачанному файлу: иначе хвост «_netscape» не срезался бы, пароль читался бы как
    «pw_netscape (1)», и файл отклонялся."""
    return _DUP_DOWNLOAD.sub("", os.path.splitext(fname)[0].strip()).strip()


def _password_from_stem(stem: str) -> str:
    """Пароль из имени файла вида «<логин>_<пароль>_netscape» (или «..._N_<пароль>...»).
    Берём часть между первым «_» и хвостом «_netscape»; если хвоста нет — всё после
    первого «_». Пустая строка, если разделить нечем. Пароль может содержать «_»,
    поэтому режем именно по краям, а не по всем разделителям."""
    s = stem
    for tail in ("_netscape", "_Netscape", "_NETSCAPE"):
        if s.endswith(tail):
            s = s[: -len(tail)]
            break
    i = s.find("_")
    return s[i + 1:].strip() if i >= 0 else ""


@app.post("/api/cookies/load")
async def api_cookies_load(files: list[UploadFile] = File(...),
                           u: dict = Depends(require("admin", "issuer"))):
    """Единая загрузка куков — формат каждого файла определяем сами:
      * есть обратный апостроф (`) → выгрузка «строка на аккаунт», сопоставляем
        ПО ЛОГИНУ (телефон/почта);
      * иначе → Netscape cookies.txt, аккаунт берём из ИМЕНИ ФАЙЛА.
    Куки только ПИШЕМ в базу — в профиль они попадут при входе (login_account
    кладёт их перед стартом). Раньше их досылали по сети прямо здесь, и 30+ файлов
    вешали панель. Отчёт: сохранено, не найдено по логину, без remixsid.

    Здесь только чтение файлов; разбор и база — в отдельном потоке: занятая ботом база
    иначе останавливала бы панель у всех, а не только у загружающего."""
    blobs = [(os.path.basename(f.filename or ""), await f.read(COOKIES_MAX_BYTES + 1)) for f in files]
    return await run_in_threadpool(_cookies_load, blobs, u)


def _cookies_load(files: list[tuple[str, bytes]], u: dict) -> dict:
    from core import cookie_convert
    saved, unmatched, no_auth, errors = [], [], [], []
    # Один логин стоял у нескольких аккаунтов → куки легли во все (дубль данных).
    # Структурой {login, accounts:[{name, folder, status, label, pending}]} — окно рисует
    # папку/статус каждой копии. Один логин = одна запись, даже если пришёл из двух файлов.
    multi_detail = []
    multi_by_key: dict[str, dict] = {}
    meta: dict[str, dict] = {}   # имя → строка аккаунта (папка/статус для отчёта)
    seen = 0
    who = u.get("username") or u["chat_id"]
    # Снимок антика — до базы: строки, чей
    # профиль удалён в антике (осколки), идут в запасную корзину — куки получают, только
    # если логин больше ни у кого не нашёлся, и тогда отчёт говорит «профиля нет».
    antik = worker.antik_snapshot()
    no_profile = []          # куки легли в строку без профиля в антике — войти по ним нельзя
    old_account = []         # куки легли в заявку, но это куки заменяемого аккаунта
    gone_names: set[str] = set()
    with db.connect() as conn:
        # логин → список кандидатов [(имя, profile_id, пароль)]: один логин бывает
        # у нескольких аккаунтов (дубли в данных), тогда выбираем по паролю.
        # Удалённые аккаунты и осколки (профиль удалён в антике) кладём отдельно и берём
        # ТОЛЬКО если логин не нашёлся среди живых: иначе старая строка с тем же логином
        # давала бы ложный «дубль» и отказ живому, а куки для аккаунта, который вернут
        # через action=create, не терялись бы. Строки, ждущие выдачи, НАМЕРЕННО среди живых (в отличие от
        # db._holds_login): куки как раз грузят под такие аккаунты до входа, и совпадение
        # их логина с живым — реальный конфликт данных, его показывает отчёт «multi».
        by_login: dict[str, list] = {}
        deleted_by_login: dict[str, list] = {}
        for a in db.list_accounts(conn):
            meta[a["name"]] = a
            # профиля нет: удалённая строка (если её не восстанавливают — action пуст) или
            # осколок; восстанавливаемая через action=create строка — живая, куки ей нужны.
            # Считаем и для строк без логина: им куки приходят файлом по имени аккаунта.
            gone = db.is_removed(a) or antik.is_orphan(a)
            if gone:
                gone_names.add(a["name"])
            k = cookie_convert._login_key(a.get("vk_login") or "")
            if not k:
                continue
            bucket = deleted_by_login if gone else by_login
            bucket.setdefault(k, []).append(
                (a["name"], a.get("profile_id"), (a.get("vk_password") or "").strip()))

        def resolve(login_key, password):
            """Список [(name, pid), ...] кому писать куки | None если аккаунт не найден
            | 'AMBIG' если логин у нескольких и пароль не совпал ни с кем.

            Один VK-логин бывает заведён в НЕСКОЛЬКИХ пачках (одинаковые логин+пароль,
            разные имена) — это один и тот же VK-аккаунт, и куки валидны для всех копий.
            Поэтому при неуникальном логине пишем во ВСЕ копии, чей пароль совпал с
            паролем из файла (а не требуем переименовывать файл). Если пароль не совпал
            ни с одной копией — это реальный конфликт, оставляем 'AMBIG'."""
            cand = by_login.get(login_key) or deleted_by_login.get(login_key)
            if not cand:
                return None
            if len(cand) == 1:
                return [(cand[0][0], cand[0][1])]
            if password:                              # логин не уникален → берём всех по паролю
                pw = [c for c in cand if c[2] == password.strip()]
                if pw:
                    return [(c[0], c[1]) for c in pw]
            return "AMBIG"

        def brief(nm):
            """Аккаунт для отчёта: имя, папка, статус и ждёт ли он выдачи — чтобы окно
            показало «уже работает в Вегас 7 · вошёл», а не просто «дубль»."""
            a = meta.get(nm) or {}
            st = a.get("status") or ""
            return {"name": nm, "folder": a.get("folder") or "",
                    "folder_guess": bool(a.get("folder_guess")),   # папка угадана, не факт
                    "status": st, "label": bot.status_label(st) if st else "",
                    "cls": bot._status_class(st),                  # ok / wait / problem / deleted
                    "pending": (a.get("request") or "") == "requested" or st == "requested",
                    # нет живого профиля: «deleted» — аккаунт снят с учёта; «orphan» —
                    # числится рабочим, но профиль удалён в антике (куки пригодятся после
                    # пересоздания). Причины и советы у них разные — отчёт их различает.
                    "gone": ("deleted" if db.is_removed(a) else
                             "orphan" if nm in gone_names else "")}

        def note_multi(login, targets):
            names = [nm for nm, _ in targets]
            key = cookie_convert._login_key(login) or login
            entry = multi_by_key.get(key)
            if entry is None:
                entry = multi_by_key[key] = {"login": login, "accounts": []}
                multi_detail.append(entry)
            have = {a["name"] for a in entry["accounts"]}
            entry["accounts"] += [brief(nm) for nm in names if nm not in have]

        def store(name, pid, cookies, note, login=None):
            db.set_cookies(conn, name, json.dumps(cookies, ensure_ascii=False), login=login)
            db.log_event(conn, name, "cookies", f"{note} ({len(cookies)} шт) — {who}")
            if name not in saved:
                saved.append(name)
            # куки, которые в профиль не пойдут (db.cookies_usable): логин заменяемого
            # аккаунта или неизвестно чьи (файл по имени в заявке без нового логина) —
            # отчёт говорит об этом прямо
            if not db.cookies_usable(db.get_account(conn, name) or {}):
                if name not in old_account:
                    old_account.append(name)
            elif name in old_account:
                old_account.remove(name)
            if name in gone_names and name not in no_profile:
                no_profile.append(name)
            if not cookie_convert.has_auth_cookie(cookies):
                if name not in no_auth:
                    no_auth.append(name)
            elif name in no_auth:                    # более поздний файл принёс сессию
                no_auth.remove(name)

        for fname, blob in files:
            if len(blob) > COOKIES_MAX_BYTES:
                errors.append(f"{fname}: файл слишком большой")
                seen += 1
                continue
            text = blob.decode("utf-8-sig", errors="replace")
            if "`" in text:                          # выгрузка «строка на аккаунт» → по логину
                try:
                    rows = cookie_convert.parse_vktalker(text)
                except cookie_convert.CookieConvertError as exc:
                    errors.append(f"{fname}: {exc}")
                    seen += 1
                    continue
                for r in rows:
                    seen += 1
                    hit = resolve(r["login_key"], r.get("password"))
                    if hit is None:
                        unmatched.append(r["login"]); continue
                    if hit == "AMBIG":
                        errors.append(f"{r['login']}: логин у нескольких аккаунтов, пароль не совпал — пропущен"); continue
                    for nm, pid in hit:                # один VK-логин в нескольких пачках — пишем во все
                        store(nm, pid, r["cookies"], "импорт куков", login=r["login"])
                    if len(hit) > 1:                   # показываем дубль явно, а не просто «N из M»
                        note_multi(r["login"], hit)
            else:                                    # Netscape cookies.txt → по имени файла
                seen += 1
                stem = _clean_stem(fname)
                acc = db.get_account(conn, stem) if stem else None
                # имя файла = «<логин>_<пароль>_netscape» у экспортёров: берём логин
                # из начала и пароль из середины, различаем дубли логина паролем.
                targets = None
                file_login = None
                if acc:
                    targets = [(acc["name"], acc.get("profile_id"))]
                elif stem:
                    file_login = stem.split("_", 1)[0]
                    login_key = cookie_convert._login_key(stem.split("_", 1)[0])
                    password = _password_from_stem(stem)
                    hit = resolve(login_key, password)
                    if hit is None:
                        errors.append(f"{stem}: аккаунт не найден (ни по имени, ни по логину)"); continue
                    if hit == "AMBIG":
                        errors.append(f"{stem}: логин у нескольких аккаунтов, пароль не совпал — переименуйте файл в имя аккаунта"); continue
                    targets = hit                     # один VK-логин в нескольких пачках — все копии
                if not targets:
                    errors.append(f"{stem or fname}: аккаунт не найден"); continue
                try:
                    cookies = cookie_convert.parse(text)
                except cookie_convert.CookieConvertError as exc:
                    errors.append(f"{stem}: {exc}"); continue
                for nm, pid in targets:
                    store(nm, pid, cookies, "загружены куки", login=file_login)
                if len(targets) > 1:
                    note_multi(stem.split("_", 1)[0], targets)
    return {"ok": True, "seen": seen, "saved": saved, "unmatched": unmatched,
            "no_auth": no_auth, "errors": errors, "multi_detail": multi_detail,
            "no_profile": no_profile, "old_account": old_account,
            # папка/статус/вид строк без профиля: отчёт показывает, ЧЕЙ это логин
            # (обычно удалённая пачка) и что с ним делать
            "no_profile_detail": [brief(nm) for nm in no_profile]}


class CookiesSetBody(BaseModel):
    name: str
    text: str = ""            # содержимое cookies.txt (Netscape); пусто = сброс кук


@app.post("/api/cookies/set")
def api_cookies_set(body: CookiesSetBody, u: dict = Depends(require("admin", "issuer"))):
    """Куки ОДНОГО аккаунта из вставленного текста/файла (имя аккаунта задаётся явно,
    имя файла не важно). Пустой текст — снять куки. Возвращает число кук и есть ли
    среди них remixsid (без неё профиль откроется гостем)."""
    from core import cookie_convert
    name = (body.name or "").strip()
    text = (body.text or "").strip()
    with db.connect() as conn:
        if not db.get_account(conn, name):
            raise HTTPException(status_code=404, detail="Нет такого аккаунта")
        if not text:
            db.set_cookies(conn, name, None)
            db.log_event(conn, name, "cookies", f"куки сняты — {u.get('username') or u['chat_id']}")
            return {"ok": True, "count": 0, "cleared": True, "has_auth": False}
        try:
            cookies = cookie_convert.parse(text)
        except cookie_convert.CookieConvertError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        db.set_cookies(conn, name, json.dumps(cookies, ensure_ascii=False))
        db.log_event(conn, name, "cookies",
                     f"загружены куки ({len(cookies)} шт) — {u.get('username') or u['chat_id']}")
        # в профиль куки попадут при входе (login_account кладёт их перед стартом) —
        # если они от текущего логина аккаунта (db.cookies_usable)
        usable = db.cookies_usable(db.get_account(conn, name) or {})
    return {"ok": True, "count": len(cookies),
            "has_auth": cookie_convert.has_auth_cookie(cookies), "usable": usable}


def _login_schedule_state(conn) -> dict:
    from datetime import datetime, timezone
    state = login_schedule.describe(login_schedule.load(conn), datetime.now(timezone.utc))
    state["queued"] = len(db.accounts_needing_login(conn))
    return state


@app.get("/api/login_schedule")
def api_login_schedule(u: dict = Depends(require("admin", "issuer"))):
    """Темп и окно входов + сколько аккаунтов сейчас ждут входа. Выдающему — чтобы
    понимал, почему очередь стоит (ночное окно) и сколько ей ещё идти."""
    with db.connect() as conn:
        return _login_schedule_state(conn)


@app.post("/api/login_schedule")
def api_login_schedule_set(body: LoginScheduleBody, u: dict = Depends(require("admin", "issuer"))):
    """Меняет темп и окно. Бот перечитывает настройки на каждом тике — рестарт не нужен.

    Выдающему тоже можно: он ведёт очередь и первым видит, когда входы пора
    придержать или ускорить. Кто и когда менял — в settings.updated_by/updated_at."""
    with db.connect() as conn:
        try:
            login_schedule.save(conn, body.model_dump() if hasattr(body, "model_dump") else body.dict(),
                                by=u.get("username") or str(u["chat_id"]))
        except login_schedule.ScheduleError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return _login_schedule_state(conn)


@app.post("/api/pause")
def api_pause(body: NamesBody, u: dict = Depends(require("admin", "issuer"))):
    """«Стоп»: остановить попытки входа/пересоздания по аккаунту (status='paused',
    очередь действий очищается). paused — терминал для автоматики, пока не «Продолжить»."""
    paused, skipped = [], []
    with db.connect() as conn:
        for n in body.names:
            n = (n or "").strip()
            if n and db.pause_account(conn, n):
                paused.append(n)
            elif n:
                skipped.append(n)
    return {"paused": paused, "skipped": skipped}


@app.post("/api/resume")
def api_resume(body: NamesBody, u: dict = Depends(require("admin", "issuer"))):
    """«Продолжить»: снять паузу и вернуть аккаунт в очередь на вход (status='created',
    попытки обнуляются). Только из paused."""
    resumed, skipped, no_profile = [], [], []
    antik = _antik_names(body.names)
    with db.connect() as conn:
        for n in body.names:
            n = (n or "").strip()
            acc = db.get_account(conn, n) if n else None
            if acc and (acc.get("status") == "paused"):
                if db.resume_action(conn, n):  # остановили незаконченную замену — в неё и вернём
                    resumed.append(n)
                    continue
                if _no_profile(acc, antik):    # входить некуда — нужен «Заменить»
                    no_profile.append(n)
                    continue
                db.set_status(conn, n, "created")
                db.reset_attempts(conn, n)
                resumed.append(n)
            elif n:
                skipped.append(n)
    return {"resumed": resumed, "skipped": skipped, "no_profile": no_profile}


@app.post("/api/vkid")
def api_vkid(body: VkIdBody, u: dict = Depends(require("admin", "issuer"))):
    """Сохранить id страницы VK. Вписывает выдающий — автоматически мы его ниоткуда
    не получаем; заявителю он приезжает вместе с кредами и копируется последним."""
    saved = []
    with db.connect() as conn:
        for it in body.items:
            n = (it.name or "").strip()
            if not n or not db.get_account(conn, n):
                continue
            # хвост режем: в поле попадают вставки вида «id123456789 | Имя»
            db.set_vk_id(conn, n, " ".join((it.vk_id or "").split())[:64])
            saved.append(n)
    return {"saved": saved}


@app.post("/api/done")
def api_done(body: NamesBody, u: dict = Depends(require("admin", "issuer"))):
    """«Готово вручную»: оператор сам довёл аккаунт до входа (решил капчу, ввёл код),
    и строка должна встать в общий ряд, а не висеть в проблемах.

    Ставим тот же статус, что и успешный автоматический вход, — тогда аккаунт
    выглядит и считается как все остальные, заявителю уходит «замена готова», а
    журнал замен закрывается. Незавершённую команду снимаем: иначе воркер следом
    пересоздал бы живой профиль. Отдельный статус не заводим намеренно — он потянул
    бы за собой правки во всех местах, где статусы группируются и подсвечиваются;
    ручной характер фиксируем в журнале аккаунта."""
    who = u.get("username") or str(u.get("chat_id"))
    done, skipped = [], []
    with db.connect() as conn:
        for n in body.names:
            n = (n or "").strip()
            acc = db.get_account(conn, n) if n else None
            if not acc or bot._status_class(acc.get("status")) == "ok":
                if n:
                    skipped.append(n)          # нет такого / и так готов
                continue
            db.clear_action(conn, n)
            db.set_status(conn, n, "logged_in")
            db.log_event(conn, n, "manual", f"отмечен готовым вручную ({who})")
            done.append(n)
    return {"done": done, "skipped": skipped}


@app.post("/api/request/delete")
def api_request_delete(body: NamesBody, u: dict = Depends(require("admin", "issuer"))):
    """Удалить заявку с доски при ЛЮБОМ статусе: мусорные (без профиля) — целиком,
    реальные — снять с доски (аккаунт и профиль остаются, видны на «Аккаунтах»)."""
    deleted, cancelled = [], []
    with db.connect() as conn:
        for n in body.names:
            r = db.remove_from_board(conn, n)
            if r == "deleted":
                deleted.append(n)
            elif r == "unlinked":
                cancelled.append(n)
    return {"deleted": deleted, "cancelled": cancelled}


def _own_names(conn, u: dict, names) -> list[str]:
    """Имена, которые этот пользователь вправе трогать: админ и выдающий — любые,
    сотрудник — только свои заявки (requested_chat)."""
    out = []
    for n in names:
        n = (n or "").strip()
        if not n:
            continue
        if u["role"] in ("admin", "issuer"):
            out.append(n)
            continue
        a = db.get_account(conn, n)
        if a and str(a.get("requested_chat") or "") == str(u["chat_id"]):
            out.append(n)
    return out


@app.post("/api/cancel")
def api_cancel(body: NamesBody, u: dict = Depends(require("admin", "issuer", "user"))):
    """Отменить пендинг-заявку на замену (снимает request, ставит cancelled).
    Сотруднику — только свои: ему это нужно, когда опечатался в имени."""
    cancelled = []
    with db.connect() as conn:
        for n in _own_names(conn, u, body.names):
            if db.cancel_request(conn, n):
                cancelled.append(n)
    return {"cancelled": cancelled}


@app.post("/api/request/typo")
def api_request_typo(body: NamesBody, u: dict = Depends(require("admin", "issuer", "user"))):
    """Заявитель признал имя опечаткой. Строку с таким именем УБИРАЕМ, а не отменяем:
    отменённая заявка осталась бы в «Аккаунтах» навсегда, а профиля за ней нет и
    не будет. Если профиль всё же есть (имя совпало с чужим реальным) — только
    отмена, профиль не трогаем."""
    removed, cancelled = [], []
    with db.connect() as conn:
        for n in _own_names(conn, u, body.names):
            res = db.delete_request(conn, n)
            (removed if res == "deleted" else cancelled if res == "cancelled" else []).append(n)
    return {"removed": removed, "cancelled": cancelled}


@app.post("/api/request/new_profiles")
def api_request_new_profiles(body: NamesBody,
                             u: dict = Depends(require("admin", "issuer", "user"))):
    """Заявитель подтвердил: этих профилей в антике нет, это новые аккаунты.
    Пометка нужна ворклисту — подсказать выдающему, что новому профилю надо дать
    прокси и папку, у замены они снимаются со старого, а тут снимать не с чего."""
    with db.connect() as conn:
        marked = db.set_new_profile(conn, _own_names(conn, u, body.names), True)
    return {"marked": marked}


# --- профили в Undetectable: статус (папка/прокси) и назначение папки ---------
# Веб на том же VPS, что и Local API Undetectable. Все вызовы обёрнуты: если
# программа недоступна — отдаём мягкую деградацию, а не 500 (выдача не должна падать).

@app.get("/api/folders")
def api_folders(u: dict = Depends(require("admin", "issuer"))):
    """Список облачных папок Undetectable (для выбора при назначении)."""
    try:
        folders = undetectable.list_folders()          # {имя: число}, "" = без папки
    except Exception as exc:
        return {"folders": [], "error": str(exc)}
    return {"folders": sorted(n for n in folders if n)}


def _profile_proxy_str(info: dict):
    """Прокси профиля Undetectable → строка host:port[:login:pass] (как в панели) или
    '' если прокси нет. Терпим к формату: строка со схемой (http://…) или словарь."""
    p = info.get("proxy")
    if not p:
        return ""
    if isinstance(p, dict):
        host = p.get("host") or p.get("ip") or p.get("server") or ""
        port = p.get("port") or ""
        user = p.get("username") or p.get("login") or p.get("user") or ""
        pw = p.get("password") or p.get("pass") or ""
        if not (host and port):
            return ""
        s = f"{host}:{port}"
        return s + (f":{user}:{pw}" if (user or pw) else "")
    s = str(p).strip()
    if "://" in s:                       # срезаем схему http:// / socks5://
        s = s.split("://", 1)[1]
    return s


@app.post("/api/profiles/status")
def api_profiles_status(body: NamesBody, u: dict = Depends(require("admin", "issuer"))):
    """По каждому имени: есть ли профиль в Undetectable, его папка и прокси профиля
    (строка host:port:login:pass, '' если нет, null если не удалось прочитать).
    exists=None означает «не смогли проверить» (Undetectable недоступен)."""
    names = [(n or "").strip() for n in body.names if (n or "").strip()]
    try:
        profiles = undetectable.list_profiles()
    except Exception as exc:
        return {"items": {n: {"exists": None} for n in names}, "error": str(exc)}
    find = _index_profiles(profiles)                # терпимо к пробелам/дубль-индексу
    items = {}
    for n in names:
        p = find(n)
        if not p:
            items[n] = {"exists": False, "folder": None, "proxy": None}
            continue
        proxy = None                                    # null = не удалось прочитать
        try:
            proxy = _profile_proxy_str(undetectable.get_profile_info(str(p.get("id"))) or {})
        except Exception:
            proxy = None
        items[n] = {"exists": True, "folder": undetectable._folder_of(p) or None, "proxy": proxy}
    return {"items": items}


@app.post("/api/profiles/assign_folder")
def api_assign_folder(body: FolderBody, u: dict = Depends(require("admin", "issuer"))):
    """Назначает аккаунтам облачную папку. Всегда пишем выбор в БД (применится при
    создании профиля, даже если профиля ещё нет), и, если живой профиль есть, сразу
    переносим его в эту папку (to_cloud). Так работает и для «нет профиля»."""
    group = (body.group or "").strip()
    if not group:
        raise HTTPException(status_code=400, detail="Не указана папка.")
    return assign_folder(body.names, group)


def assign_folder(names, group: str, allow_unlock: bool = True) -> dict:
    """Папка в БД и перенос живых профилей. allow_unlock — снять замок залоченного:
    только когда папку назначает человек (агенту — нельзя)."""
    assigned, failed = [], []
    with db.connect() as conn:                             # сначала БД — коротко
        for n in names:
            n = (n or "").strip()
            if not n:
                continue
            db.set_folder(conn, n, group)                  # выбор папки — в БД всегда
            db.log_event(conn, n, "folder", "папка: " + group)
            assigned.append(n)
    reasons, unlocked, texts = {}, [], {}
    failed = _move_to_folder(assigned, group, reasons, unlocked,   # сеть — уже без транзакции
                             allow_unlock=allow_unlock, texts=texts)
    texts = {n: redact.clean(t)[:200] for n, t in texts.items() if n in failed}
    if failed:
        # выбор записан, а профиль в антике не переехал: помечаем, чтобы сверка папок его
        # не откатила и пересоздание положило профиль в выбранную папку
        with db.connect() as conn:
            for n in failed:
                db.log_event(conn, n, "folder", f"{db.FOLDER_UNMOVED}: {group}"
                             + (f" — {texts[n]}" if texts.get(n) else ""))
    if unlocked:
        with db.connect() as conn:
            for n in unlocked:
                db.log_event(conn, n, "note", "снят замок профиля (Locked) для переноса в папку")
    return {"assigned": assigned, "failed": failed, "group": group,
            "reasons": {n: reasons.get(n, "error") for n in failed}, "unlocked": unlocked,
            "texts": texts}


def _move_to_folder(names, group: str, reasons: dict | None = None,
                    unlocked: list | None = None, allow_unlock: bool = False,
                    texts: dict | None = None) -> list[str]:
    """Переносит живые профили в облачную папку (группу антика) с проверкой — см.
    undetectable.move_to_group (allow_unlock — залоченные, сняв замок: только ручное
    назначение, где оператор видит, у кого снят замок). Вызывать ТОЛЬКО вне
    `with db.connect()`: сетевой вызов внутри транзакции держит блокировку записи.
    Возвращает имена, чей профиль не переехал (папка в БД записана и применится при
    пересоздании профиля); reasons/unlocked — причины и с кого сняли замок."""
    if not names:
        return []
    failed = undetectable.move_to_group(names, group, reasons=reasons, unlocked=unlocked,
                                        allow_unlock=allow_unlock, texts=texts)
    moved = time.monotonic()                      # доска покажет новую папку сразу
    _folder_moves.update({n: (moved, group) for n in names if n not in failed})
    return failed


# Антик отказывает и на пару секунд (занят, профиль ещё синхронизируется): человек нажимал
# «Повторить», и прокси вставал. Повторяем сами. Срок общий на пачку: ответ ждут панель и
# ИИ-агент, а один запрос к зависшему антику и так тянется до 90 с
PROXY_RETRY_PAUSES = (2, 4, 6)
PROXY_RETRY_BUDGET = 30


# Свой файл: сайт — отдельный процесс, bot.log ведёт бот, а вывод print на сервере никуда
# не пишется (причины отказов по прокси так и терялись, 2026-12)
LOG_FILE = ROOT / "logs" / "webapp.log"


def _wlog(text: str) -> None:
    """Строка в logs\\webapp.log; больше 1 МБ — прежний файл в .1. Сбой записи не мешает."""
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > 1_000_000:
            LOG_FILE.replace(LOG_FILE.with_suffix(".log.1"))
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + " ".join(text.split()) + "\n")
    except OSError:
        pass


def _proxy_error(name: str, exc: Exception) -> None:
    """Причина, по которой прокси не встал, — в logs\\webapp.log (без логинов и паролей)."""
    _wlog(f"[proxy] {name}: на профиль не встал: {redact.clean(str(exc))[:300]}")


def _apply_profile_proxies(pairs, ptype: str) -> tuple[list[str], bool]:
    """Ставит прокси [(имя, прокси)] на живые профили в антике. Только вне транзакции
    (см. выше). Раньше ошибку глотали молча, и панель писала «сохранён», хотя профиль
    ходил через прежний прокси, — теперь отдаём, у кого не вышло. Не вышло сразу —
    повторяем с паузами PROXY_RETRY_PAUSES, пока не вышел PROXY_RETRY_BUDGET.
    Возвращает (имена, у кого прокси на профиль не встал; антик не ответил на /list).
    Профиля нет — это не ошибка: прокси из базы возьмёт создание профиля. Не ответил
    /list — не знаем, есть ли профиль, поэтому считаем «не встал» у всех."""
    if not pairs:
        return [], False
    start, pauses = time.monotonic(), list(PROXY_RETRY_PAUSES)

    def wait() -> bool:
        """Пауза перед повтором; False — повторов или времени больше нет."""
        if not pauses or time.monotonic() - start + pauses[0] > PROXY_RETRY_BUDGET:
            return False
        time.sleep(pauses.pop(0))
        return True

    while True:
        try:
            find = _index_profiles(undetectable.list_profiles())  # один /list на всю пачку
            break
        except Exception as exc:
            # антик не запущен — за секунды не поднимется, ждать нечего
            if getattr(exc, "not_sent", False) or not wait():
                _proxy_error("список профилей", exc)
                return [n for n, _ in pairs], True
    bad, todo = [], list(pairs)
    while True:
        errors = {}
        for name, proxy in todo:
            p = find(name)
            if not p:
                continue
            plain = _proxy_plain(proxy)        # в базе бывают login:pass@host и со схемой
            if not _valid_proxy(plain):        # не ставим мусор вида http://http://…
                bad.append(name)               # и не повторяем: сам он не исправится
                continue
            try:
                undetectable.update_profile(str(p.get("id")), {"proxy": f"{ptype}://{plain}"})
            except Exception as exc:
                errors[name] = exc
        if not errors or not wait():
            break
        # за паузу прокси могли сменить — ставим тот, что в базе сейчас, а не прежний
        with db.connect() as conn:
            now = {n: ((db.get_account(conn, n) or {}).get("proxy") or "").strip() for n in errors}
        todo = [(n, now[n] or p) for n, p in todo if n in errors]
    for name, exc in errors.items():
        _proxy_error(name, exc)
    failed = {*bad, *errors}
    return [n for n, _ in pairs if n in failed], False


@app.post("/api/profiles/reapply_proxy")
def api_reapply_proxy(body: NamesBody, u: dict = Depends(require("admin", "issuer"))):
    """«Повторить»: ставит на живой профиль тот прокси, что СЕЙЧАС записан в базе. Базу
    не трогает — иначе повтор из окна, открытого давно, вернул бы прокси, который с тех
    пор успели сменить. noproxy — в базе прокси нет, ставить нечего."""
    ptype = os.environ.get("VK_PROXY_TYPE", "http")
    pairs, noproxy = [], []
    with db.connect() as conn:
        for n in dict.fromkeys((x or "").strip() for x in body.names):
            if not n:
                continue
            p = ((db.get_account(conn, n) or {}).get("proxy") or "").strip()
            (pairs.append((n, p)) if p else noproxy.append(n))
    profile_failed, antik_down = _apply_profile_proxies(pairs, ptype)
    return {"applied": [n for n, _ in pairs if n not in profile_failed], "noproxy": noproxy,
            "profile_failed": profile_failed, "antik_down": antik_down}


def _pack_key(name: str):
    """«Тот же аккаунт в другой пачке» = имя A.B.C с одинаковыми A (номер аккаунта)
    и C (подаккаунт), но другим B (папка). Ключ = (A, C); B игнорируем. Прокси у
    таких повторяется. Возвращает (A, C) или None, если имя не в этом формате."""
    tok = (name or "").strip().split()[0] if (name or "").strip() else ""
    parts = tok.split(".")
    if len(parts) >= 3 and parts[0].strip() and parts[2].strip():
        return (parts[0].strip(), parts[2].strip())
    return None


def _folder_key(name: str):
    """Номер папки = СРЕДНЯЯ цифра B в имени A.B.C (аккаунты с одинаковым B лежат в
    одной облачной папке). Возвращает B или None, если имя не в этом формате."""
    tok = (name or "").strip().split()[0] if (name or "").strip() else ""
    parts = tok.split(".")
    if len(parts) >= 2 and parts[1].strip():
        return parts[1].strip()
    return None


@app.post("/api/folder_autofill")
def api_folder_autofill(body: NamesBody, u: dict = Depends(require("admin", "issuer"))):
    """Угадывает папку у аккаунтов БЕЗ папки, беря её у «соседей» по пачке — тех, у
    кого та же средняя цифра B и уже известна облачная папка (из живых профилей или
    из ранее заданной папки в БД). Ставит флаг folder_guess (проверить). Пишет в БД
    и, если профиль живой, переносит его в эту папку (best-effort)."""
    try:
        profiles = undetectable.list_profiles()
    except Exception:
        profiles = []
    by_b: dict = {}                                # B → папка (от первого, у кого есть)
    for p in profiles:
        if not isinstance(p, dict):
            continue
        b = _folder_key(str(p.get("name")))
        f = undetectable._folder_of(p)
        if b and f:
            by_b.setdefault(b, f)
    filled, nofound, to_apply = [], [], []
    with db.connect() as conn:
        accs = db.list_accounts(conn)
        for a in accs:                            # подтверждённые папки в БД — тоже источник
            if a.get("folder_guess"):             # догадку источником НЕ берём (не плодим ошибку)
                continue
            b = _folder_key(a.get("name"))
            f = (a.get("folder") or "").strip()
            if b and f:
                by_b.setdefault(b, f)
        acc_by_name = {a["name"]: a for a in accs}
        names = [n.strip() for n in body.names if n and n.strip()] or list(acc_by_name)
        for n in names:
            a = acc_by_name.get(n)
            if not a or (a.get("folder") or "").strip():   # нет такого / папка уже есть
                if not a:
                    nofound.append(n)
                continue
            src = by_b.get(_folder_key(n))
            if not src:
                nofound.append(n)
                continue
            db.set_folder(conn, n, src, guess=True)         # догадка → флаг «проверить»
            db.log_event(conn, n, "folder", "папка из пачки (B) — проверить")
            filled.append(n)
            to_apply.append((n, src))
    by_group: dict[str, list] = {}                         # сеть — после коммита,
    for n, src in to_apply:                                 # один перенос на группу
        by_group.setdefault(src, []).append(n)
    move_failed = []
    for src, group_names in by_group.items():
        move_failed += _move_to_folder(group_names, src)
    return {"filled": filled, "nofound": nofound, "move_failed": move_failed}


@app.post("/api/proxy_autofill")
def api_proxy_autofill(body: NamesBody, u: dict = Depends(require("admin", "issuer"))):
    """Заполняет прокси у аккаунтов БЕЗ прокси, беря его у аккаунта с тем же номером
    (A) и подаккаунтом (C), но в ДРУГОЙ пачке (B). Ставит флаг «проверить» (guess).
    Применяет к профилю + пишет в БД."""
    ptype = os.environ.get("VK_PROXY_TYPE", "http")
    filled, nofound, to_apply = [], [], []
    with db.connect() as conn:
        accs = db.list_accounts(conn)
        by_pack: dict = {}                         # (A,C) → прокси (от первого, у кого есть)
        for a in accs:
            if a.get("proxy_guess"):               # догадку источником НЕ берём
                continue
            k = _pack_key(a.get("name"))
            p = (a.get("proxy") or "").strip()
            if k and p:
                by_pack.setdefault(k, p)
        acc_by_name = {a["name"]: a for a in accs}
        names = [n.strip() for n in body.names if n and n.strip()] or list(acc_by_name)
        for n in names:
            a = acc_by_name.get(n)
            if not a or (a.get("proxy") or "").strip():   # нет такого / уже есть прокси
                if not a:
                    nofound.append(n)
                continue
            src = by_pack.get(_pack_key(n))
            if not src:
                nofound.append(n)
                continue
            db.set_proxy(conn, n, src, guess=True)         # догадка → флаг «проверить»
            db.log_event(conn, n, "proxy", "прокси из пачки (другой A.C) — проверить")
            filled.append(n)
            to_apply.append((n, src))
    profile_failed, antik_down = _apply_profile_proxies(to_apply, ptype)   # сеть — после коммита
    return {"filled": filled, "nofound": nofound,
            "profile_failed": profile_failed, "antik_down": antik_down}


@app.post("/api/profiles/set_proxy")
def api_set_proxy(body: ProxyBody, u: dict = Depends(require("admin", "issuer"))):
    """Назначает прокси профилям пачкой: применяет к профилю Undetectable И пишет в
    БД (применится и при пересоздании). Если профиль не нашли — прокси всё равно
    сохраняем в БД. proxy — строка host:port:login:pass. profile_failed — у кого
    профиль есть, а прокси на него не встал (в БД записан); antik_down — антик не
    ответил, и на профили не ставили вовсе."""
    out, to_apply = save_proxies(body)
    # и к живому профилю — без транзакции; у кого не встал, панель скажет и даст повторить
    out["profile_failed"], out["antik_down"] = _apply_profile_proxies(to_apply, _proxy_type())
    return out


def _proxy_type() -> str:
    return os.environ.get("VK_PROXY_TYPE", "http")


def save_proxies(body: ProxyBody) -> tuple[dict, list]:
    """Первая половина назначения прокси: проверки и запись в БД, без антика — отвечает
    сразу. (итог с предупреждениями, [(имя, прокси)] для живых профилей)."""
    bad, failed, good = _split_proxy_items(body.items)
    done, to_apply = [], []
    with db.connect() as conn:
        shared = _proxy_shared(conn, good)
        olds, guessed = _old_proxies(conn, body.items, good)    # до записи: что стояло
        changes = _proxy_changes(olds, good)
        for c in changes:                                   # целиком — чтобы панель могла вернуть
            c["prev"] = _proxy_plain(olds[c["name"]])
            c["guess"] = c["name"] in guessed
        keep_guess = {(it.name or "").strip() for it in body.items if it.guess}
        for name, proxy in good:
            db.set_proxy(conn, name, proxy, guess=name in keep_guess)   # в БД — всегда
            db.log_event(conn, name, "proxy", "назначен прокси")
            done.append(name)
            to_apply.append((name, proxy))
    return {"done": done, "failed": failed, "bad": bad, "shared": shared,
            "changes": changes}, to_apply


def _split_proxy_items(items):
    """Строки назначения прокси → (bad, failed, good). Прокси в неверном формате не
    сохраняем (bad), остальные — да: здесь прокси назначают построчно, и одна опечатка
    не должна терять всю вставленную пачку. failed — нет имени или прокси."""
    bad, failed, good = [], [], []
    for it in items:
        # пробелов в прокси не бывает: «ip : порт» из чата — те же данные, а не ошибка
        n, p = (it.name or "").strip(), re.sub(r"\s+", "", it.proxy or "")
        if p and not _valid_proxy(p):
            bad.append(n or "(без имени)")
        elif not (n and p):
            failed.append(n or "(без имени)")
        else:
            good.append((n, p))
    # имя повторилось — запишется последняя строка; по ней же считаем «было → станет»
    return bad, failed, list(dict(good).items())


def _old_proxies(conn, items, good):
    """Прежний прокси каждого аккаунта из good: из БД, а если там пусто — тот, что
    панель показывала в поле (shown: прокси с профиля в антике, в БД его может не быть).
    shown приходит от клиента, поэтому берём его, только если в нём читается ip:порт.
    Возвращает ({имя: прокси}, имена, чей прокси в БД — догадка из пачки)."""
    shown = {}
    for it in items:
        s = (it.shown or "").strip()
        if s and len(s) <= 300 and re.fullmatch(r"[\w.-]+:\d{1,5}", _proxy_key(s)):
            shown.setdefault((it.name or "").strip(), s)
    olds, guessed = {}, set()
    for name, _ in good:
        acc = db.get_account(conn, name) or {}
        old = (acc.get("proxy") or "").strip()
        if old and acc.get("proxy_guess"):
            guessed.add(name)
        olds[name] = old or shown.get(name, "")
    return olds, guessed


@app.post("/api/profiles/set_proxy/preview")
def api_set_proxy_preview(body: ProxyBody, u: dict = Depends(require("admin", "issuer"))):
    """Проверка назначения прокси ДО записи, ничего не пишет и антик не трогает:
    bad — неверный формат; changes — у аккаунта уже стоит другой прокси (было → станет);
    shared — такой прокси уже стоит у других аккаунтов."""
    bad, _failed, good = _split_proxy_items(body.items)
    with db.connect() as conn:
        olds, _guessed = _old_proxies(conn, body.items, good)
        return {"bad": bad, "changes": _proxy_changes(olds, good),
                "shared": _proxy_shared(conn, good)}


@app.post("/api/handoff")
def api_handoff(body: NamesBody, u: dict = Depends(require("admin", "issuer"))):
    """Записать креды аккаунтов в их профили (сохранённые пароли) — чтобы человек
    открыл профиль и вошёл вручную (после капчи/2fa). done — записали, bad — нет
    кредов/профиля."""
    done, bad, creds = [], [], []
    with db.connect() as conn:                              # только чтение — быстро закрываем
        for n in body.names:
            n = (n or "").strip()
            acc = db.get_account(conn, n) if n else None
            if not acc or not (acc.get("vk_login") and acc.get("vk_password")):
                bad.append(n or "(без имени)")
                continue
            creds.append((n, acc["vk_login"], acc["vk_password"]))
    for n, login, password in creds:                        # сеть — вне транзакции
        try:
            pid = undetectable.resolve_profile_id(n)
            undetectable.set_saved_password(pid, login, password)
            done.append(n)
        except Exception:
            bad.append(n)
    if done:                                                # и отдельной короткой записью — в лог
        with db.connect() as conn:
            for n in done:
                db.log_event(conn, n, "handoff", "креды сохранены в профиль — вход вручную")
    return {"done": done, "bad": bad}


@app.post("/api/employee_folders")
def api_employee_folders(body: NamesBody, u: dict = Depends(require("admin", "issuer"))):
    """«Папки сотрудника» — уникальные облачные папки, в которых уже лежат его
    аккаунты (по списку имён). Дешевле status: без getinfo, одним /list.
    Пустой список — если аккаунты локальные или Undetectable недоступен."""
    names = {(n or "").strip() for n in body.names if (n or "").strip()}
    try:
        profiles = undetectable.list_profiles()
    except Exception as exc:
        return {"folders": [], "error": str(exc)}
    folders = set()
    for p in profiles:
        if isinstance(p, dict) and str(p.get("name")) in names:
            f = undetectable._folder_of(p)
            if f:
                folders.add(f)
    return {"folders": sorted(folders)}


def _roster_items(conn) -> list[dict]:
    """Сотрудники по ролям: таблица roles + файл/переменная TELEGRAM_USERS."""
    roles = db.list_roles(conn)
    names = db.list_names(conn)
    items = []
    for cid in sorted(bot.user_ids()):              # заведённые файлом/переменной
        subj = str(cid)
        items.append({"chat": subj, "name": names.get(subj) or ("id " + subj)})
    for r in roles:
        if r["role"] != "user":
            continue
        subj = str(r["chat_id"])
        if subj.startswith("@"):                    # роль выдана по @username
            uname = subj[1:]
            chat = db.get_contact_chat_id(conn, uname) or subj
            name = names.get(str(chat)) or subj
        else:
            chat = subj
            name = names.get(subj) or ("id " + subj)
        items.append({"chat": str(chat), "name": name})
    return _dedupe_by_chat(items)


def _dedupe_by_chat(items: list[dict]) -> list[dict]:
    """Один человек — одна строка (роль могли выдать и на @username, и на chat_id)."""
    seen, uniq = set(), []
    for it in items:
        if it["chat"] in seen:
            continue
        seen.add(it["chat"])
        uniq.append(it)
    return uniq


@app.get("/api/tg/owners")
def api_tg_owners(u: dict = Depends(require("admin", "issuer"))):
    """Ники сотрудников — ИЗ НАЗВАНИЙ ПАПОК, как и всё остальное в системе.

    Роли для этого не годятся: на проде их почти нет, человек опознаётся папкой
    («Рилликс 4» → «рилликс»). Папки берём из двух мест: живые из Undetectable и
    записанные в БД — второе работает, даже когда антик недоступен.
    """
    folders = set()
    try:
        profiles = undetectable.list_profiles(timeout=5)
    except Exception:                          # антик молчит — прошлый список доски и папки из БД
        profiles = _list_last[1] if _list_last else []
    for p in profiles:
        if isinstance(p, dict):
            f = undetectable._folder_of(p)
            if f:
                folders.add(f)
    with db.connect() as conn:
        for a in db.list_accounts(conn):
            f = (a.get("folder") or "").strip()
            if f:
                folders.add(f)
        # ники, которые уже привязаны к человеку: у остальных сотрудник войдёт и
        # не увидит своей пачки, поэтому помечаем их в списке
        bound = {db.tg_norm_owner(db.get_nick(conn, str(r["chat_id"])))
                 for r in db.list_roles(conn)}
        bound.discard(None)
        # у кого группы уже есть и чей ник привязан — тоже сотрудники, даже если папки с
        # ровно таким названием нет («[Рилликс] ТГ 1» даёт другое имя, чем «рилликс»)
        named = bound | {g["owner"] for g in db.tg_groups(conn) if g.get("owner")}
    items = {n: {"owner": n, "name": n, "bound": n in bound} for n in named}
    for f in folders:
        key = db.tg_norm_owner(_client_of(f))
        if key:                       # имя из папки — с заглавными, как его привыкли видеть
            items[key] = {"owner": key, "name": _client_of(f), "bound": key in bound}
    return {"items": sorted(items.values(), key=lambda x: x["name"].lower())}


@app.get("/api/employees_roster")
def api_employees_roster(u: dict = Depends(require("admin", "issuer"))):
    """Все сотрудники (роль user) — чтобы показать их в списке, даже без заявок.
    Возвращает [{chat, name}]: chat — стабильный ключ группировки (chat_id, если
    известен), name — отображаемое имя (из ТГ-профиля или @username).

    Роль приходит из ДВУХ мест: таблица roles и файл/переменная TELEGRAM_USERS.
    Раньше здесь читалась только таблица, и сотрудники, заведённые файлом, в списке
    не появлялись вовсе — а именно так они и заведены на проде."""
    with db.connect() as conn:
        items = _roster_items(conn)
        # ники — и тем, у кого роли сотрудника нет, но заявки на них есть: список на
        # странице собирается из заявок, и без ника им писалось «ник не задан»
        chats = {it["chat"] for it in items} | {str(r[0]) for r in conn.execute(
            "SELECT DISTINCT requested_chat FROM accounts WHERE COALESCE(requested_chat, '') != ''")}
        nicks = {c: n for c in chats if (n := _nick_of(conn, c))}
        return {"items": items, "nicks": nicks}


def _default_nick(conn, chat: str) -> str:
    """Ник по умолчанию для сотрудника — его @username (папки часто подписаны им)."""
    uns = db.usernames_for_chat_id(conn, str(chat))
    return uns[0] if uns else ""


@app.get("/api/nick")
def api_get_nick(chat: str = "", u: dict = Depends(require("admin", "issuer"))):
    """Текущий ник сотрудника в антике + дефолт (@username), чтобы показать в поле."""
    chat = (chat or "").strip()
    with db.connect() as conn:
        nick = db.get_nick(conn, chat)
        default = "" if nick else _default_nick(conn, chat)
    return {"chat": chat, "nick": nick or "", "default": default}


@app.post("/api/nick")
def api_set_nick(body: NickBody, u: dict = Depends(require("admin", "issuer"))):
    """Задать/сбросить ник сотрудника в антике (по нему матчим его папки)."""
    chat = (body.chat or "").strip()
    if not chat:
        raise HTTPException(status_code=400, detail="Не указан сотрудник.")
    with db.connect() as conn:
        db.set_nick(conn, chat, body.nick)
    return {"chat": chat, "nick": (body.nick or "").strip()}


class ChatBody(BaseModel):
    chat: str = ""


@app.post("/api/employee_all_profiles")
def api_employee_all_profiles(body: ChatBody, u: dict = Depends(require("admin", "issuer"))):
    """Все профили папок сотрудника: папки = группы антика, чьё имя содержит его ник.
    Возвращает имена профилей + их папку; креды/статус фронт подшивает из /api/accounts
    по имени. exists=None при недоступном Undetectable."""
    chat = (body.chat or "").strip()
    with db.connect() as conn:
        nick = db.get_nick(conn, chat) or _default_nick(conn, chat)
    if not nick:
        return {"nick": "", "folders": [], "rows": []}
    try:
        profiles = undetectable.list_profiles()
    except Exception as exc:
        return {"nick": nick, "folders": [], "rows": [], "error": str(exc)}
    nl = nick.lower().lstrip("@")
    folders, rows = set(), []
    for p in profiles:
        if not isinstance(p, dict):
            continue
        f = undetectable._folder_of(p)
        if f and nl in f.lower():                    # папка подписана ником сотрудника
            folders.add(f)
            rows.append({"name": str(p.get("name")), "folder": f})
    return {"nick": nick, "folders": sorted(folders), "rows": rows}


# --- доступы (роли) — только админ; та же логика, что в боте ------------------

def _owners() -> set:
    return {str(o) for o in bot.owner_ids()}


@app.get("/api/roles")
def api_roles(u: dict = Depends(require("admin"))):
    """Текущие доступы: защищённые владельцы + выданные роли (кроме владельцев)."""
    owners = _owners()
    dbr = bot._db_roles()
    items = []
    for r in ("admin", "issuer", "user"):
        for subj in sorted(dbr[r] - owners):
            items.append({"subject": subj, "display": bot._fmt_subject(subj),
                          "role": r, "role_title": bot.ROLE_TITLES[r]})
    return {"owners": sorted(owners), "items": items,
            "role_titles": bot.ROLE_TITLES}


@app.post("/api/roles/set")
def api_roles_set(body: RoleBody, u: dict = Depends(require("admin"))):
    """Выдать/сменить роль по @username или chat_id (защита владельцев внутри)."""
    subj_raw = (body.subject or "").strip()
    if not bot._looks_like_subject(subj_raw):
        raise HTTPException(status_code=400, detail="Впишите @username или chat_id.")
    if body.role not in ("admin", "issuer", "user"):
        raise HTTPException(status_code=400, detail="Неизвестная роль.")
    subj = bot._norm_subject(subj_raw)
    applied, protected = bot._apply_role_changes([(subj, body.role)], _owners())
    bot._roles_cache_clear()
    return {"applied": applied, "protected": protected}


class AgentKeyBody(BaseModel):
    label: str = ""
    id: int = 0


@app.get("/api/agent_keys")
def api_agent_keys(u: dict = Depends(require("admin"))):
    """Ключи ИИ-агентов (подключение /mcp): кто, когда выпустил, когда пользовался."""
    with db.connect() as conn:
        items = db.agent_keys(conn)
        names = db.list_names(conn)
    for it in items:
        it["created_by"] = names.get(str(it.get("created_by") or "")) or it.get("created_by") or ""
    return {"items": items}


@app.post("/api/agent_keys/new")
def api_agent_key_new(body: AgentKeyBody, u: dict = Depends(require("admin"))):
    """Новый ключ: показываем его ОДИН раз — в базе только отпечаток."""
    label = " ".join((body.label or "").split())[:60]
    if not label:
        raise HTTPException(status_code=400, detail="Назовите ключ, например «Grok».")
    with db.connect() as conn:
        kid, key = db.agent_key_create(conn, label, u.get("chat_id"))
    return {"id": kid, "key": key}


@app.post("/api/agent_keys/revoke")
def api_agent_key_revoke(body: AgentKeyBody, u: dict = Depends(require("admin"))):
    with db.connect() as conn:
        ok = db.agent_key_revoke(conn, body.id)
    if not ok:
        raise HTTPException(status_code=404, detail="Ключ не найден или уже отозван.")
    return {"ok": True}


@app.post("/api/roles/remove")
def api_roles_remove(body: RoleBody, u: dict = Depends(require("admin"))):
    """Снять доступ (полный отзыв обеих идентичностей)."""
    subj = bot._norm_subject(body.subject)
    if not subj:
        raise HTTPException(status_code=400, detail="Не указан пользователь.")
    applied, protected = bot._apply_role_changes([(subj, "off")], _owners())
    bot._roles_cache_clear()
    return {"applied": applied, "protected": protected}


# --- Телеграм: группы, клиенты, файлы -----------------------------------------
# Первый этап: сайт занимается только учётом и файлами. Сессии создаются вне сайта
# и приходят готовыми парами session+json. Выдача кода пока заглушка — её место
# займёт скрипт, когда интерфейс обкатается.

class TgGroupBody(BaseModel):
    number: int
    owner: str = ""         # НИК сотрудника (как в названиях папок); пусто = ничья
    title: str = ""         # название пачки, необязательное (для людей)


class TgOwnerBody(BaseModel):
    owner: str = ""


class TgTitleBody(BaseModel):
    title: str = ""


def _tg_group_view(g: dict) -> dict:
    return {"id": g["id"], "number": g["number"], "title": g.get("title") or "",
            "owner": g.get("owner") or "", "clients": g.get("clients", 0),
            "problems": g.get("problems", 0)}


def _tg_client_view(c: dict, busy=frozenset()) -> dict:
    """Аккаунт для страницы: итог проверки разобран, занятость фоновой задачей видна."""
    d = dict(c)
    try:
        d["tg_info"] = json.loads(d.get("tg_info") or "null")
    except ValueError:
        d["tg_info"] = None
    d["busy"] = d["id"] in busy
    return d


TG_BUSY = "По этим аккаунтам идёт фоновая задача — дождитесь её окончания или отмените."


def _tg_refuse_if_busy(conn, group_id: int | None = None, client_id: int | None = None) -> None:
    """Файлы аккаунта, над которым работает задача, нельзя двигать и удалять:
    сессия открыта скриптом, и перенос папки оставил бы половину файлов на месте."""
    busy = db.tg_busy_clients(conn, group_id)
    if client_id is not None:
        busy &= {int(client_id)}
    if busy:
        raise HTTPException(status_code=409, detail=TG_BUSY)


TG_IN_USE = ("С аккаунтом сейчас работают (запрос кода или проверка) — "
             "подождите минуту и повторите.")


def _tg_try_hold(sessions) -> list | None:
    """Занимает аккаунты на время работы с их файлами — теми же замками, что берут
    выдача кода (в памяти процесса) и скрипты (замок-файл, см. tg_lock). Вернёт,
    чем их отпустить, или None, если хоть один сейчас занят: не ждём, а отказываем."""
    held: list = []
    for session in sessions:
        mem = tg_code.lock_for(session)
        if not mem.acquire(blocking=False):
            _tg_release(held)
            return None
        held.append(mem.release)
        proc = tg_lock.session_lock(session)
        if not proc.acquire():
            _tg_release(held)
            return None
        held.append(proc.release)
    return held


def _tg_release(held: list) -> None:
    for release in reversed(held):
        try:
            release()
        except Exception:
            pass


@contextmanager
def _tg_hold(sessions):
    """Блок, в котором файлы этих аккаунтов наши. Заняты — ответ 409. Сбой диска
    (файл открыт кем-то мимо замков) — тоже понятный ответ, а не «500»."""
    held = _tg_try_hold(sessions)
    if held is None:
        raise HTTPException(status_code=409, detail=TG_IN_USE)
    try:
        yield
    except OSError as exc:
        raise HTTPException(status_code=409,
                            detail=f"Не удалось изменить файлы аккаунта: {exc}")
    finally:
        _tg_release(held)


def _tg_group_sessions(conn, g: dict) -> list[Path]:
    """Файлы сессий всех аккаунтов группы (у ничьей группы папки нет)."""
    if not g.get("owner"):
        return []
    return [tg_store.session_file(g["owner"], g["number"], c["name"], g.get("title") or "")
            for c in db.tg_clients(conn, g["id"])]


@app.get("/api/tg/groups")
def api_tg_groups(u: dict = Depends(require("admin", "issuer"))):
    with db.connect() as conn:
        return {"items": [_tg_group_view(g) for g in db.tg_groups(conn)]}


@app.post("/api/tg/groups")
def api_tg_group_add(body: TgGroupBody, u: dict = Depends(require("admin", "issuer"))):
    if body.number < 1:
        raise HTTPException(status_code=400, detail="Номер группы должен быть больше нуля")
    with db.connect() as conn:
        title = (body.title or "").strip()
        owner = db.tg_norm_owner(body.owner)
        try:
            gid = db.tg_add_group(conn, body.number, owner, title)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if owner:                           # папка появляется только у назначенной группы
            try:
                tg_store.ensure_group(owner, body.number, title)
            except tg_store.TgStoreError as exc:
                db.tg_delete_group(conn, gid)      # без папки запись бессмысленна
                raise HTTPException(status_code=400, detail=str(exc))
        return {"ok": True, "id": gid}


@app.post("/api/tg/groups/{group_id}/title")
def api_tg_group_title(group_id: int, body: TgTitleBody,
                       u: dict = Depends(require("admin", "issuer"))):
    """Переименование пачки: сначала папка, потом запись — если папку переименовать
    не вышло, база не должна врать про диск."""
    with db.connect() as conn:
        g = db.tg_get_group(conn, group_id)
        if not g:
            raise HTTPException(status_code=404, detail="Группа не найдена")
        _tg_refuse_if_busy(conn, group_id)
        with _tg_hold(_tg_group_sessions(conn, g)):
            try:
                tg_store.rename_group(g.get("owner"), g["number"],
                                      g.get("title") or "", body.title)
            except tg_store.TgStoreError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            db.tg_set_title(conn, group_id, body.title)
        return {"ok": True}


@app.post("/api/tg/groups/{group_id}/assign")
def api_tg_group_assign(group_id: int, body: TgOwnerBody,
                        u: dict = Depends(require("admin", "issuer"))):
    """Назначает или меняет сотрудника. Папку двигаем ПОСЛЕ проверки в БД: если
    номер у нового занят, до диска дело не дойдёт."""
    with db.connect() as conn:
        g = db.tg_get_group(conn, group_id)
        if not g:
            raise HTTPException(status_code=404, detail="Группа не найдена")
        old = g.get("owner")
        new = db.tg_norm_owner(body.owner)
        if (old or "") == (new or ""):
            return {"ok": True, "unchanged": True}
        if not new and db.tg_clients(conn, group_id):
            # файлы лежат в папке сотрудника: без него группа осталась бы без файлов
            raise HTTPException(status_code=409, detail=(
                "В группе есть аккаунты, их файлы лежат в папке сотрудника. Передайте "
                "группу другому сотруднику или сначала удалите аккаунты."))
        _tg_refuse_if_busy(conn, group_id)
        with _tg_hold(_tg_group_sessions(conn, g)):
            try:
                db.tg_assign_group(conn, group_id, new)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            if new:
                try:
                    names = [] if old else [c["name"] for c in db.tg_clients(conn, group_id)]
                    if not names:
                        tg_store.move_group(old, new, g["number"], g.get("title") or "")
                    # сотрудника раньше можно было снять с полной группы: файлы остались у него
                    elif not tg_store.adopt_group(new, g["number"], names, g.get("title") or ""):
                        raise tg_store.TgStoreError(
                            "файлы аккаунтов этой группы остались в папке прежнего сотрудника — "
                            "сначала верните группу ему, потом передайте дальше")
                except (tg_store.TgStoreError, OSError) as exc:
                    db.tg_assign_group(conn, group_id, old)  # откат: БД не должна врать про диск
                    raise HTTPException(status_code=400, detail=str(exc))
        return {"ok": True}


@app.delete("/api/tg/groups/{group_id}")
def api_tg_group_delete(group_id: int, u: dict = Depends(require("admin", "issuer"))):
    with db.connect() as conn:
        g = db.tg_get_group(conn, group_id)
        if not g:
            raise HTTPException(status_code=404, detail="Группа не найдена")
        _tg_refuse_if_busy(conn, group_id)
        with _tg_hold(_tg_group_sessions(conn, g)):
            tg_store.delete_group(g.get("owner"), g["number"], g.get("title") or "")
            db.tg_delete_group(conn, group_id)
        return {"ok": True}


@app.get("/api/tg/clients")
def api_tg_clients(group_id: int, u: dict = Depends(require("admin", "issuer"))):
    with db.connect() as conn:
        g = db.tg_get_group(conn, group_id)
        if not g:
            raise HTTPException(status_code=404, detail="Группа не найдена")
        busy = db.tg_busy_clients(conn, group_id)
        return {"items": [_tg_client_view(c, busy) for c in db.tg_clients(conn, group_id)]}


@app.post("/api/tg/upload")
async def api_tg_upload(group_id: int = Form(...), files: list[UploadFile] = File(...),
                        u: dict = Depends(require("admin", "issuer"))):
    """Загрузка готовых сессий пачкой.

    Имя клиента берём ИЗ ИМЕНИ ФАЙЛА («1.2.3 Иван.session» → клиент «1.2.3 Иван»),
    поэтому админу ничего печатать не нужно — он просто кидает сюда пары файлов.
    Номер группы в имени обязан совпасть с номером выбранной группы: иначе аккаунт
    уехал бы не тому сотруднику, а это молчаливая ошибка.
    Диск и база — в отдельном потоке (см. api_cookies_load).
    """
    kinds = (tg_store.SESSION_EXT, tg_store.JSON_EXT)
    blobs = []
    for f in files:                              # чужие файлы не читаем — по ним только ошибка
        fname = os.path.basename(f.filename or "")
        ok = os.path.splitext(fname)[1].lower() in kinds
        blobs.append((fname, await f.read() if ok else b""))
    return await run_in_threadpool(_tg_upload, group_id, blobs)


def _tg_upload(group_id: int, files: list[tuple[str, bytes]]) -> dict:
    with db.connect() as conn:
        g = db.tg_get_group(conn, group_id)
        if not g:
            raise HTTPException(status_code=404, detail="Группа не найдена")
        if not g.get("owner"):
            raise HTTPException(status_code=400,
                                detail="У группы нет сотрудника — сначала назначьте")
        picked: dict[str, dict[str, bytes]] = {}
        errors: list[str] = []
        for fname, blob in files:
            stem, ext = os.path.splitext(fname)
            kind = {tg_store.SESSION_EXT: "session", tg_store.JSON_EXT: "json"}.get(ext.lower())
            if not kind:
                errors.append(f"{fname}: не .session и не .json")
                continue
            try:
                name, number = tg_store.parse_name(stem)
            except tg_store.TgStoreError as exc:
                errors.append(f"{fname}: {exc}")
                continue
            if number != g["number"]:
                errors.append(f"{fname}: это группа {number}, а выбрана {g['number']}")
                continue
            picked.setdefault(name, {})[kind] = blob
        saved = 0
        # Аккаунт, над которым идёт фоновая задача, не перезаписываем: файл сессии
        # сейчас открыт скриптом. Остальные из той же пачки загружаются как обычно.
        busy_ids = db.tg_busy_clients(conn, group_id)
        known = db.tg_clients(conn, group_id)
        busy_names = {c["name"].casefold() for c in known if c["id"] in busy_ids}
        checked = {c["name"].casefold(): c.get("check_state") for c in known}
        for name, blobs in picked.items():
            if name.casefold() in busy_names:
                errors.append(f"{name}: идёт фоновая задача — файлы не заменены")
                continue
            # И тот, по которому прямо сейчас берут код или идёт проверка в другом
            # процессе: сессия открыта, заменить файл под ней нельзя.
            try:
                held = _tg_try_hold([tg_store.session_file(
                    g["owner"], g["number"], name, g.get("title") or "")])
            except tg_store.TgStoreError as exc:      # в имени запрещённый символ
                errors.append(f"{name}: {exc}")
                continue
            if held is None:
                errors.append(f"{name}: с аккаунтом сейчас работают — файлы не заменены")
                continue
            try:
                status, error = tg_store.save_client_files(
                    g["owner"], g["number"], name, blobs, g.get("title") or "")
            except tg_store.TgStoreError as exc:
                errors.append(f"{name}: {exc}")
                continue
            except OSError as exc:
                errors.append(f"{name}: не удалось записать файлы ({exc})")
                continue
            finally:
                _tg_release(held)
            # Заменили файл сессии — итог прошлой проверки к нему уже не относится.
            # Заменили только JSON — не относится тот итог, что был про JSON или связь
            # (прокси берётся из JSON); «жива» и «не действует» — про сессию, они в силе.
            stale = "session" in blobs or checked.get(name.casefold()) in ("config", "network")
            db.tg_upsert_client(conn, group_id, name, status, error, reset_check=stale)
            saved += 1
            if status != "ready":
                errors.append(f"{name}: {error}")
        return {"ok": True, "saved": saved, "errors": errors}


@app.delete("/api/tg/clients/{client_id}")
def api_tg_client_delete(client_id: int, u: dict = Depends(require("admin", "issuer"))):
    with db.connect() as conn:
        c = db.tg_get_client(conn, client_id)
        if not c:
            raise HTTPException(status_code=404, detail="Клиент не найден")
        _tg_refuse_if_busy(conn, client_id=client_id)
        session = (tg_store.session_file(c["group_owner"], c["group_number"], c["name"],
                                         c.get("group_title") or "")
                   if c.get("group_owner") else None)
        with _tg_hold([session] if session else []):
            tg_store.delete_client(c["group_owner"], c["group_number"], c["name"],
                                   c.get("group_title") or "")
            db.tg_delete_client(conn, client_id)
        return {"ok": True}


class TgClientsOwnerBody(BaseModel):
    ids: list[int] = []
    owner: str = ""


def _tg_group_for(conn, number: int, owner: str) -> tuple[int, bool]:
    """Группа сотрудника с этим номером: (id, только что создана)."""
    g = db.tg_find_group(conn, number, owner)
    return (g["id"], False) if g else (db.tg_add_group(conn, number, owner), True)


def _tg_drop_if_empty(conn, group_id: int) -> None:
    """Группа, созданная под перенос или загрузку, в которую ничего не легло."""
    if not db.tg_clients(conn, group_id):
        db.tg_delete_group(conn, group_id)


@app.post("/api/tg/clients/assign")
def api_tg_clients_assign(body: TgClientsOwnerBody,
                          u: dict = Depends(require("admin", "issuer"))):
    """Передаёт отдельные аккаунты сотруднику: файлы — в его папку, запись — в его
    группу с тем же номером (нет такой — создаём). Код входа с этого момента берёт он."""
    owner = db.tg_norm_owner(body.owner)
    if not owner:
        raise HTTPException(status_code=400, detail="Не выбран сотрудник")
    try:
        tg_store.employee_dir(owner)
    except tg_store.TgStoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    moved, same, errors, made = [], 0, [], set()
    with db.connect() as conn:
        busy = db.tg_busy_clients(conn)
        for cid in dict.fromkeys(body.ids):
            c = db.tg_get_client(conn, cid)
            if not c:
                errors.append("аккаунт уже удалён — обновите страницу")
                continue
            name = c["name"]
            if c["group_owner"] == owner:
                same += 1
                continue
            if not c["group_owner"]:
                errors.append(f"{name}: у его группы нет сотрудника — назначьте группе")
                continue
            if cid in busy:
                errors.append(f"{name}: идёт фоновая задача")
                continue
            gid, new = _tg_group_for(conn, c["group_number"], owner)
            if new:
                made.add(gid)
            if any(x["name"].casefold() == name.casefold() for x in db.tg_clients(conn, gid)):
                errors.append(f"{name}: у сотрудника уже есть аккаунт с таким наименованием")
                continue
            g = db.tg_get_group(conn, gid)
            src = tg_store.client_dir(c["group_owner"], c["group_number"], name,
                                      c.get("group_title") or "")
            dst = tg_store.client_dir(owner, g["number"], name, g.get("title") or "")
            try:
                with _tg_hold([tg_store.file_path(src, "session")]):
                    tg_store.move_client(src, dst)
                    try:
                        db.tg_move_client(conn, cid, gid)
                    except Exception:
                        tg_store.move_client(dst, src)     # база не должна врать про диск
                        raise
            except HTTPException as exc:
                errors.append(f"{name}: {exc.detail}")
                continue
            except tg_store.TgStoreError as exc:
                errors.append(f"{name}: {exc}")
                continue
            moved.append(name)
        for gid in made:
            _tg_drop_if_empty(conn, gid)
    return {"ok": True, "moved": moved, "same": same, "errors": errors}


# --- Телеграм: папки антика -----------------------------------------------------
# Профили Telegram лежат в папках антика, файлы сессий — у сайта. Здесь папка антика
# показывается как группа: строка — профиль, а его сессия, проверки и задачи берутся
# у аккаунта сайта с тем же наименованием (tg_folders).

TG_ANTIK_DOWN = "Антик не ответил — список профилей не получен. Попробуйте ещё раз"
TG_MOVE_MAX = 200


class TgFoldersBody(BaseModel):
    add: list[str] = []
    remove: list[str] = []          # убрать и не показывать
    forget: list[str] = []          # папки больше нет — забыть правку


class TgMoveBody(BaseModel):
    ids: list[str] = []             # id профилей антика
    folder: str = ""
    new: bool = False               # папки ещё нет: такая уже есть — отказ


def _tg_antik_list() -> tuple[float, list] | None:
    """Недавний /list или None. Пустой — тоже сбой: так антик отвечает, пока загружается."""
    last = _recent_list()
    return last if last and last[1] else None


def _tg_folder_profiles(last) -> dict[str, list[dict]]:
    """Профили по папкам. Перенос из панели виден сразу, хотя /list мог устареть."""
    started, profiles = last
    out: dict[str, list[dict]] = {}
    for p in profiles:
        if not isinstance(p, dict):
            continue
        move = _folder_moves.get(str(p.get("name") or ""))
        folder = move[1] if move and move[0] >= started else undetectable._folder_of(p)
        out.setdefault(folder, []).append(p)
    return out


@app.get("/api/tg/antik/folders")
def api_tg_antik_folders(u: dict = Depends(require("admin", "issuer"))):
    """Все папки антика: сколько в них профилей и какие показывает раздел. Добавленная
    вручную папка, которой в антике больше нет, остаётся в списке с count=0 — её видно и
    можно убрать. ok=False — антик молчит: тогда только добавленные, без чисел."""
    last = _tg_antik_list()
    have = {n: len(ps) for n, ps in _tg_folder_profiles(last).items()} if last else {}
    with db.connect() as conn:
        shown = tg_folders.shown(conn, have)
    names = sorted({*have, *shown}, key=lambda n: (n == "", n.lower()))
    return {"ok": bool(last), "items": [
        {"name": n, "count": have.get(n, 0) if last else None, "shown": n in shown,
         "hint": tg_folders.looks_tg(n)} for n in names]}


@app.post("/api/tg/antik/folders")
def api_tg_antik_folders_set(body: TgFoldersBody,
                             u: dict = Depends(require("admin", "issuer"))):
    with db.connect() as conn:
        tg_folders.change(conn, body.add, body.remove, body.forget, by=str(u["chat_id"]))
    return {"ok": True}


@app.get("/api/tg/antik/profiles")
def api_tg_antik_profiles(folder: str = "", u: dict = Depends(require("admin", "issuer"))):
    """Аккаунты папки антика. У профиля с файлами на сайте — тот же вид и тот же id, что
    в группе (поэтому работают все действия раздела); без файлов — status «none»."""
    last = _tg_antik_list()
    if not last:
        raise HTTPException(status_code=503, detail=TG_ANTIK_DOWN)
    profiles = _tg_folder_profiles(last).get(folder, [])
    with db.connect() as conn:
        clients = db.tg_all_clients(conn)
        busy = db.tg_busy_clients(conn)
        vk = {undetectable.norm_name(a["name"]) for a in db.list_accounts(conn)}
    items = []
    for r in tg_folders.rows(profiles, clients, folder, vk):
        p, c = r["profile"], r["client"]
        pid = str(p.get("id"))
        d = _tg_client_view(c, busy) if c else {
            "id": "p:" + pid, "status": "none", "error": r["error"], "busy": False}
        d.update(name=str(p.get("name") or ""), pid=pid, vk=r["vk"],
                 opened=str(p.get("status") or "").lower())
        items.append(d)
    return {"items": items}


@app.post("/api/tg/antik/move")
def api_tg_antik_move(body: TgMoveBody, u: dict = Depends(require("admin", "issuer"))):
    """Переносит профили в другую папку антика. Замок с профиля не снимаем: Telegram в
    нём может быть открыт у человека. Профиль, который ведёт и раздел VK, переносим его
    же путём — иначе сверка папок вернула бы профиль обратно."""
    folder = " ".join(body.folder.split()) if body.new else body.folder
    if not folder.strip():
        raise HTTPException(status_code=400, detail="Не указана папка")
    if not body.ids or len(body.ids) > TG_MOVE_MAX:
        raise HTTPException(status_code=400, detail=(
            f"За раз можно перенести до {TG_MOVE_MAX} профилей" if body.ids else "Не выбраны профили"))
    try:
        profiles = [p for p in undetectable.list_profiles() if isinstance(p, dict)]
    except Exception:
        raise HTTPException(status_code=503, detail=TG_ANTIK_DOWN) from None
    if not profiles:
        raise HTTPException(status_code=503, detail=TG_ANTIK_DOWN)
    if body.new:
        have = {undetectable._folder_of(p) for p in profiles} | set(undetectable.list_group_names())
        if folder.casefold() in {" ".join(n.split()).casefold() for n in have}:
            raise HTTPException(status_code=409, detail=f"Папка «{folder}» в антике уже есть")
    ids = set(body.ids)
    picked = [p for p in profiles if str(p.get("id")) in ids]
    norm = lambda p: undetectable.norm_name(p.get("name"))   # noqa: E731
    total: dict[str, int] = {}
    for p in profiles:
        total[norm(p)] = total.get(norm(p), 0) + 1
    # перенос идёт по наименованию: из одноимённых переехал бы не тот — не трогаем их
    twins = [str(p.get("name") or "") for p in picked if total[norm(p)] > 1]
    names = [str(p.get("name") or "") for p in picked if total[norm(p)] == 1]
    with db.connect() as conn:
        vk = {undetectable.norm_name(a["name"]): a["name"] for a in db.list_accounts(conn)}
    in_vk = {n: vk[undetectable.norm_name(n)] for n in names if undetectable.norm_name(n) in vk}
    reasons, texts = {}, {}
    failed = _move_to_folder([n for n in names if n not in in_vk], folder, reasons, texts=texts)
    if in_vk:
        r = assign_folder(list(in_vk.values()), folder, allow_unlock=False)
        failed += r["failed"]
        reasons.update(r["reasons"])
        texts.update(r["texts"])
        moved_at = time.monotonic()                # имя в антике и в панели может различаться
        _folder_moves.update({n: (moved_at, folder) for n, a in in_vk.items()
                              if a not in r["failed"]})
    moved = len(names) - len(failed)
    if moved > 0:                                  # иначе аккаунты пропали бы из раздела
        with db.connect() as conn:
            tg_folders.change(conn, add=[folder], by=str(u["chat_id"]))
    return {"ok": True, "moved": moved, "gone": len(ids) - len(picked), "folder": folder,
            "failed": [{"name": n, "reason": reasons.get(n, "error"),
                        "text": redact.clean(texts[n])[:200] if texts.get(n) else ""}
                       for n in failed] + [{"name": n, "reason": "dups", "text": ""} for n in twins]}


@app.post("/api/tg/antik/upload")
async def api_tg_antik_upload(folder: str = Form(""), owner: str = Form(...),
                              files: list[UploadFile] = File(...),
                              u: dict = Depends(require("admin", "issuer"))):
    """Файлы сессий для профилей папки антика. Группу выбирать не нужно: номер — из
    наименования, сотрудник — из запроса; нет такой группы — создаётся."""
    kinds = (tg_store.SESSION_EXT, tg_store.JSON_EXT)
    blobs = []
    for f in files:
        fname = os.path.basename(f.filename or "")
        ok = os.path.splitext(fname)[1].lower() in kinds
        blobs.append((fname, await f.read() if ok else b""))
    return await run_in_threadpool(_tg_antik_upload, folder, owner, blobs)


def _tg_antik_upload(folder: str, owner: str, files: list[tuple[str, bytes]]) -> dict:
    who = db.tg_norm_owner(owner)
    if not who:
        raise HTTPException(status_code=400, detail="Не выбран сотрудник")
    try:
        tg_store.employee_dir(who)
    except tg_store.TgStoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    last = _tg_antik_list()
    if not last:
        raise HTTPException(status_code=503, detail=TG_ANTIK_DOWN)
    here = {undetectable.norm_name(p.get("name"))
            for p in _tg_folder_profiles(last).get(folder, [])}
    errors, groups, made = [], {}, set()
    with db.connect() as conn:
        known = tg_folders.by_name(db.tg_all_clients(conn))
        for fname, blob in files:
            stem, ext = os.path.splitext(fname)
            if ext.lower() not in (tg_store.SESSION_EXT, tg_store.JSON_EXT):
                errors.append(f"{fname}: не .session и не .json")
                continue
            key = undetectable.norm_name(stem)
            if key not in here:
                errors.append(f"{fname}: в этой папке нет профиля с таким наименованием")
                continue
            same = known.get(key) or []
            client = tg_folders.pick(same, folder)
            if same and not client:
                errors.append(f"{fname}: такой аккаунт есть у нескольких сотрудников — "
                              "загрузите файлы в нужную группу")
                continue
            if client:                     # замена файлов: аккаунт остаётся у своего сотрудника
                groups.setdefault(client["group_id"], []).append((client["name"] + ext, blob))
                continue
            try:
                name, number = tg_store.parse_name(undetectable.clean_name(stem))
            except tg_store.TgStoreError as exc:
                errors.append(f"{fname}: {exc}")
                continue
            gid, new = _tg_group_for(conn, number, who)
            if new:
                made.add(gid)
            groups.setdefault(gid, []).append((name + ext, blob))
    saved = 0
    for gid, blobs in groups.items():
        try:
            r = _tg_upload(gid, blobs)
        except HTTPException as exc:
            errors.append(str(exc.detail))
            continue
        saved += r["saved"]
        errors += r["errors"]
    if made:
        with db.connect() as conn:
            for gid in made:
                _tg_drop_if_empty(conn, gid)
    return {"ok": True, "saved": saved, "errors": errors}


@app.get("/api/tg/my")
def api_tg_my(u: dict = Depends(require("admin", "issuer", "user"))):
    """Свои группы и аккаунты — по НИКУ того, кто спрашивает.

    Ник берём так же, как для ВК-папок (_nick_of): из таблицы nicks, иначе
    @username. Не проставлен — человек не увидит ничего, и это честнее, чем
    показать ему чужое."""
    with db.connect() as conn:
        nick = _nick_of(conn, u["chat_id"])
        if not db.tg_norm_owner(nick):          # пустой ник для tg_groups значил бы «все группы»
            return {"groups": []}
        out = []
        for g in db.tg_groups(conn, nick):
            out.append({"id": g["id"], "number": g["number"],
                        "title": g.get("title") or "",
                        "items": [_tg_client_view(c) for c in db.tg_clients(conn, g["id"])]})
        return {"groups": out}


# Код и вход по номеру ждут Telegram минутами. В общем пуле сайта (40 потоков) десяток-
# другой таких запросов останавливал бы панель у всех — у них свои потоки.
_tg_slow = ThreadPoolExecutor(max_workers=32, thread_name_prefix="tg-slow")


async def _in_tg_slow(fn, *args):
    return await asyncio.get_running_loop().run_in_executor(_tg_slow, fn, *args)


@app.post("/api/tg/code/{client_id}")
async def api_tg_code(client_id: int, u: dict = Depends(require("admin", "issuer", "user"))):
    return await _in_tg_slow(_tg_code, client_id, u)


def _tg_code(client_id: int, u: dict) -> dict:
    """Код подтверждения из Telegram — вызовом ops/get_code.py.

    Соединение с БД закрываем ДО запуска скрипта: он идёт в сеть минуты (сроки — в настройках раздела),
    и открытая транзакция всё это время держала бы единственный слот писателя
    SQLite (см. tests/test_db_locking.py).
    """
    with db.connect() as conn:
        c = db.tg_get_client(conn, client_id)
        if not c:
            raise HTTPException(status_code=404, detail="Аккаунт не найден")
        if u["role"] == "user" and (c.get("group_owner") or "") != _nick_of(conn, u["chat_id"]):
            raise HTTPException(status_code=403, detail="Это не ваш аккаунт")
        if c.get("status") != "ready":
            raise HTTPException(status_code=400,
                                detail=c.get("error") or "Файлы аккаунта не готовы")
        if not c.get("group_owner"):
            raise HTTPException(status_code=400, detail=(
                "У группы нет сотрудника — назначьте его, потом запросите код."))
        session = tg_store.session_file(c["group_owner"], c["group_number"],
                                        c["name"], c.get("group_title") or "")
    try:
        values = tg_settings.current()
        code = tg_code.request_code(session, tg_store.file_path(session.parent, "json"),
                                    timeout=values["connect_timeout"],
                                    wait=values["code_wait"],
                                    max_age=values["code_max_age"])
    except tg_code.CodeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    # В журнал пишем ФАКТ запроса, но не сам код: он одноразовый, а вопрос
    # «кто и когда брал код» разбирать придётся.
    with db.connect() as conn:
        db.log_event(conn, c["name"], "tg_code", "код запросил " + str(u["chat_id"]))
    return {"ok": True, "code": code}


# --- Телеграм: паузы, таймауты, сроки кода и список устройств -----------------------
# Действуют со следующего аккаунта: очередь и запрос кода читают их перед каждым
# запуском скрипта, перезапуск сайта не нужен.

class TgSettingsBody(BaseModel):
    values: dict


class TgDevicesBody(BaseModel):
    device: list[str] = []
    app_version: list[str] = []
    sdk: list[str] = []
    lang_pack: list[str] = []
    system_lang_pack: list[str] = []


def _tg_settings_state(conn) -> dict:
    out = {"values": tg_settings.load(conn), "defaults": tg_settings.defaults(),
           "limits": tg_settings.limits(), "devices_error": ""}
    try:
        out["devices"], out["devices_custom"] = tg_settings.read_pool()
    except tg_config.ConfigError as exc:
        # Список испорчен (свой правили руками; встроенный — сбой выкладки). Показываем
        # встроенный, чтобы было что править, и говорим прямо, какой из двух не читается:
        # пересоздание и создание сессий сейчас откажут.
        out["devices_custom"] = tg_settings.pool_path() is not None
        out["devices_error"] = str(exc)
        try:
            out["devices"] = tg_config.load_pool()
        except tg_config.ConfigError:
            out["devices"] = {key: [] for key in tg_config.POOL_KEYS}
    return out


def _capital(text: str) -> str:
    return text[:1].upper() + text[1:]


@app.get("/api/tg/settings")
def api_tg_settings(u: dict = Depends(require("admin", "issuer"))):
    with db.connect() as conn:
        return _tg_settings_state(conn)


@app.post("/api/tg/settings")
def api_tg_settings_set(body: TgSettingsBody, u: dict = Depends(require("admin", "issuer"))):
    by = u.get("username") or str(u["chat_id"])
    with db.connect() as conn:
        try:
            tg_settings.save(conn, body.values, by=by)
        except tg_settings.SettingsError as exc:
            raise HTTPException(status_code=400, detail=_capital(str(exc)))
        return _tg_settings_state(conn)


@app.post("/api/tg/devices")
def api_tg_devices_set(body: TgDevicesBody, u: dict = Depends(require("admin", "issuer"))):
    """Свой список устройств для новых сессий (создание и пересоздание)."""
    data = body.model_dump() if hasattr(body, "model_dump") else body.dict()
    try:
        tg_settings.save_pool(data)
    except tg_config.ConfigError as exc:
        raise HTTPException(status_code=400, detail=_capital(str(exc)))
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Список не записан: {exc}")
    with db.connect() as conn:
        db.set_setting(conn, "tg_devices", "custom", by=u.get("username") or str(u["chat_id"]))
        return _tg_settings_state(conn)


@app.delete("/api/tg/devices")
def api_tg_devices_reset(u: dict = Depends(require("admin", "issuer"))):
    """Убирает свой список — снова действует встроенный."""
    try:
        tg_settings.reset_pool()
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Список не убран: {exc}")
    with db.connect() as conn:
        db.set_setting(conn, "tg_devices", "builtin", by=u.get("username") or str(u["chat_id"]))
        return _tg_settings_state(conn)


# --- Телеграм: создание сессии входом по номеру -----------------------------------
# Три запроса страницы: «запросить код» — «вот код» (— «вот пароль 2FA»). Между ними
# живёт скрипт ops/tg_create.py, его ведёт tg_login. Файлы появляются в группе только
# после ответа скрипта «ok»: до этого в хранилище аккаунтов ничего не лежит.

class TgCreateBody(BaseModel):
    group_id: int
    name: str
    phone: str
    proxy: str
    password: str | None = None       # пароль 2FA, если известен заранее


class TgCreateReply(BaseModel):
    code: str | None = None
    password: str | None = None


TG_INFO_KEYS = ("user_id", "username", "first_name", "last_name", "premium")


def _tg_login_kept(login) -> str:
    return (f"Файлы сессии сохранены на сервере в папке {login.folder} — их можно "
            "загрузить в группу через «Загрузить аккаунты».")


def _tg_login_step(token: str, answer: dict, login=None) -> dict:
    """Ответ скрипта входа → ответ странице. Ошибка скрипта — HTTP 400 с его текстом."""
    status = answer.get("status")
    if status in ("need_code", "need_password"):
        return {"ok": True, "token": token, "step": status[5:],
                "via": answer.get("via") or "", "attempts": answer.get("attempts"),
                "error": answer.get("error") or ""}
    text = str(answer.get("message") or "Войти не удалось")
    if answer.get("kept") and login is not None:
        text += ". " + _tg_login_kept(login)
    raise HTTPException(status_code=400, detail=text)


def _tg_login_install(login, answer: dict, u: dict) -> dict:
    """Скрипт вошёл в аккаунт — кладём готовую пару в группу и заводим аккаунт."""
    info = {k: answer.get(k) for k in TG_INFO_KEYS}
    placed = None
    try:
        blobs = tg_login.files(login)
        with db.connect() as conn:
            g = db.tg_get_group(conn, login.group_id)
            if not g or not g.get("owner"):
                raise tg_login.LoginError("группу удалили или у неё больше нет сотрудника")
            if any(c["name"].casefold() == login.name.casefold()
                   for c in db.tg_clients(conn, g["id"])):
                raise tg_login.LoginError("аккаунт с таким наименованием успели загрузить")
            title = g.get("title") or ""
            where = (g["owner"], g["number"], login.name, title)
            held = _tg_try_hold([tg_store.session_file(*where)])
            if held is None:
                raise tg_login.LoginError("с файлами этого аккаунта сейчас работают")
            try:
                if any(tg_store.client_files(tg_store.client_dir(*where)).values()):
                    raise tg_login.LoginError("файлы с таким наименованием успели "
                                              "положить в папку группы")
                status, error = tg_store.save_client_files(
                    g["owner"], g["number"], login.name, blobs, title)
                placed = where
            finally:
                _tg_release(held)
            cid = db.tg_upsert_client(conn, g["id"], login.name, status, error,
                                      reset_check=True)
            if status == "ready":
                db.tg_set_check(conn, cid, "alive", "", info)
            # В журнал — кто создал; номер телефона и пароль туда не попадают.
            db.log_event(conn, login.name, "tg_create", "сессию создал " + str(u["chat_id"]))
    except Exception as exc:        # и сбой базы тоже: вошедшую сессию терять нельзя
        if placed:
            # Файлы легли в группу, а запись об аккаунте — нет. Такую папку сайт не
            # показывал бы и не дал бы создать заново; пара цела в рабочей папке.
            try:
                tg_store.delete_client(*placed)
            except (tg_store.TgStoreError, OSError):
                pass
        tg_login.close(login, keep=True)
        raise HTTPException(status_code=500, detail=(
            f"Сессия создана, но положить её в группу не удалось: {exc}. "
            + _tg_login_kept(login))) from None
    tg_login.close(login)
    return {"ok": True, "step": "done", "client_id": cid, "name": login.name, "info": info,
            "has_password": bool(answer.get("has_password")),
            "status": status, "error": error}


@app.post("/api/tg/create")
async def api_tg_create(body: TgCreateBody, u: dict = Depends(require("admin", "issuer"))):
    return await _in_tg_slow(_tg_create, body, u)


def _tg_create(body: TgCreateBody, u: dict) -> dict:
    """Начинает вход по номеру: проверяет всё, что можно проверить без Telegram, и
    только потом просит код — он одноразовый, и тратить его на опечатку незачем."""
    with db.connect() as conn:
        g = db.tg_get_group(conn, body.group_id)
        if not g:
            raise HTTPException(status_code=404, detail="Группа не найдена")
        if not g.get("owner"):
            raise HTTPException(status_code=400,
                                detail="У группы нет сотрудника — сначала назначьте")
        try:
            name, number = tg_store.parse_name(body.name)
            folder = tg_store.client_dir(g["owner"], g["number"], name, g.get("title") or "")
        except tg_store.TgStoreError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if number != g["number"]:
            raise HTTPException(status_code=400, detail=(
                f"В наименовании группа {number}, а выбрана {g['number']}"))
        taken = any(c["name"].casefold() == name.casefold()
                    for c in db.tg_clients(conn, g["id"]))
        # Новая сессия не ложится поверх существующей: ни той, что в базе, ни файлов,
        # которые положили в папку руками.
        if taken or any(tg_store.client_files(folder).values()):
            raise HTTPException(status_code=400, detail=(
                "Аккаунт с таким наименованием уже есть в группе. Чтобы заменить его "
                "сессию, пересоздайте её или сначала удалите аккаунт"))
    try:
        phone = tg_config.clean_phone(body.phone)
    except tg_config.ConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc).capitalize())
    proxy = re.sub(r"\s+", "", body.proxy or "")       # «ip : порт» из чата — тот же прокси
    try:
        tg_config.parse_proxy(proxy)
    except tg_config.ConfigError as exc:
        raise HTTPException(status_code=400, detail=f"Прокси: {exc}")
    try:
        token, answer = tg_login.start(g["id"], name, phone, proxy, body.password or "",
                                       u["chat_id"],
                                       timeout=tg_settings.current()["connect_timeout"],
                                       pool=tg_settings.pool_path())
    except tg_login.LoginError as exc:
        raise HTTPException(status_code=409, detail=str(exc).capitalize())
    return _tg_login_step(token, answer)


@app.post("/api/tg/create/{token}")
async def api_tg_create_reply(token: str, body: TgCreateReply,
                              u: dict = Depends(require("admin", "issuer"))):
    return await _in_tg_slow(_tg_create_reply, token, body, u)


def _tg_create_reply(token: str, body: TgCreateReply, u: dict) -> dict:
    """Код или пароль 2FA для начатого входа. Запрос ждёт, пока скрипт войдёт в
    аккаунт и подержит новую сессию на связи, — до полуминуты."""
    if (body.code is None) == (body.password is None):
        raise HTTPException(status_code=400, detail="Нужен код или пароль")
    payload = {"code": body.code} if body.code is not None else {"password": body.password}
    try:
        answer, login = tg_login.reply(token, payload, u["chat_id"])
    except tg_login.LoginError as exc:
        raise HTTPException(status_code=409, detail=str(exc).capitalize())
    if answer.get("status") == "ok":
        return _tg_login_install(login, answer, u)
    return _tg_login_step(token, answer, login)


@app.delete("/api/tg/create/{token}")
def api_tg_create_cancel(token: str, u: dict = Depends(require("admin", "issuer"))):
    try:
        tg_login.cancel(token, u["chat_id"])
    except tg_login.LoginError as exc:
        raise HTTPException(status_code=409, detail=str(exc).capitalize())
    return {"ok": True}


# --- Телеграм: фоновые задачи ---------------------------------------------------
# Сайт только ставит задачу и показывает её ход; исполняет tg_jobs.runner. Доступ —
# админ и выдающие: сотруднику остаётся одно действие, «получить код».

class TgJobBody(BaseModel):
    kind: str
    group_id: int | None = None       # вся группа…
    client_ids: list[int] = []        # …или конкретные аккаунты


TG_JOB_MAX = 500      # потолок на одну задачу: дальше это уже ошибка, а не пачка


def _tg_job_view(job: dict) -> dict:
    kind = tg_jobs.KINDS.get(job["kind"])
    return {"id": job["id"], "kind": job["kind"],
            "title": kind.title if kind else job["kind"],
            "status": job["status"], "cancelling": bool(job.get("cancel")),
            "total": job.get("total", 0), "counts": job.get("counts", {}),
            "spam": job.get("spam", 0), "single": job.get("single"),
            "created_at": job.get("created_at"), "started_at": job.get("started_at"),
            "finished_at": job.get("finished_at")}


@app.post("/api/tg/jobs")
def api_tg_job_add(body: TgJobBody, u: dict = Depends(require("admin", "issuer"))):
    """Ставит задачу в очередь. В неё попадают только готовые и свободные аккаунты;
    сколько осталось за бортом и почему — в ответе, чтобы это не прошло молча."""
    kind = tg_jobs.KINDS.get(body.kind)
    if not kind or body.kind in tg_jobs.PAYLOAD:     # задача с заданием — своим запросом
        raise HTTPException(status_code=400, detail="Неизвестный вид задачи")
    with db.connect() as conn:
        if body.client_ids:
            found = [db.tg_get_client(conn, i) for i in dict.fromkeys(body.client_ids)]
            clients = [c for c in found if c]
        elif body.group_id is not None:
            if not db.tg_get_group(conn, body.group_id):
                raise HTTPException(status_code=404, detail="Группа не найдена")
            clients = db.tg_clients(conn, body.group_id)
        else:
            raise HTTPException(status_code=400, detail="Не выбраны аккаунты")
        busy = db.tg_busy_clients(conn)
        not_ready = [c for c in clients if c.get("status") != "ready"]
        in_work = [c for c in clients if c.get("status") == "ready" and c["id"] in busy]
        take = [c for c in clients if c.get("status") == "ready" and c["id"] not in busy]
        # Изменяющая задача не берёт аккаунты, которые по последней проверке не работают.
        unfit = [c for c in take if kind.changing and c.get("check_state") in tg_jobs.UNFIT_STATES]
        take = [c for c in take if c not in unfit]
        if not take:
            why = ("все выбранные аккаунты уже в очереди" if in_work else
                   "выбранные аккаунты по последней проверке не работают" if unfit else
                   "у выбранных аккаунтов не готовы файлы" if not_ready else "аккаунтов нет")
            raise HTTPException(status_code=400, detail="Нечего запускать: " + why)
        if len(take) > TG_JOB_MAX:
            raise HTTPException(status_code=400,
                                detail=f"Слишком много аккаунтов в одной задаче (больше {TG_JOB_MAX})")
        job_id = db.tg_job_create(conn, body.kind, [(c["id"], c["name"]) for c in take],
                                  by=str(u["chat_id"]))
    tg_jobs.runner.wake()
    return {"ok": True, "id": job_id, "total": len(take), "skipped_not_ready": len(not_ready),
            "skipped_busy": len(in_work), "skipped_unfit": len(unfit)}


TG_SETUP_COMMON = ("drop_avatars", "privacy", "bio", "folders")   # шаги без своих данных
TG_AVATARS_MAX = 200
TG_AVATARS_BYTES = 64 * 1024 * 1024    # на всю пачку: файлы читаются в память


def _tg_setup_plan(text: str, avatars: int) -> dict:
    """Разбирает и проверяет план настройки, присланный страницей. Всё, что можно
    отвергнуть до постановки задачи, отвергается здесь: кривой username или пустой
    пароль не должны дойти до аккаунтов и всплыть на пятом из двадцати."""
    bad = lambda why: HTTPException(status_code=400, detail=why)   # noqa: E731
    try:
        plan = json.loads(text)
    except ValueError:
        raise bad("План настройки не разобран") from None
    if not isinstance(plan, dict) or not isinstance(plan.get("items"), list) \
            or not isinstance(plan.get("steps") or {}, dict) \
            or not isinstance(plan.get("spare_usernames") or [], list) \
            or not isinstance(plan.get("password") or "", str):
        raise bad("План настройки не разобран")
    steps = {k: True for k in TG_SETUP_COMMON if (plan.get("steps") or {}).get(k)}
    out: dict = {"steps": steps, "items": [], "spare": [], "password": None, "hint": ""}

    if plan.get("password") not in (None, ""):
        why = tg_config.password_problem(plan["password"])
        if why:
            raise bad("Новый пароль 2FA не годится: " + why)
        hint = str(plan.get("hint") or "").strip()
        if len(hint) > 255:
            raise bad("Подсказка к паролю длиннее 255 знаков")
        if plan["password"].lower() in hint.lower():
            raise bad("Подсказка к паролю 2FA содержит сам пароль")
        out["password"], out["hint"] = plan["password"], hint
        steps["password"] = True

    seen_ids, seen_names = set(), {}
    def username(value, where: str) -> str:
        name = tg_config.clean_username(value)
        why = tg_config.username_problem(name)
        if why:
            raise bad(f"Username «{name}» ({where}) не годится: {why}")
        if name.lower() in seen_names:
            raise bad(f"Username «{name}» назначен дважды: {seen_names[name.lower()]} и {where}")
        seen_names[name.lower()] = where
        return name

    for n, row in enumerate(plan["items"], 1):
        if not isinstance(row, dict):
            raise bad("План настройки не разобран")
        try:
            cid = int(row.get("client_id"))
        except (TypeError, ValueError):
            raise bad("План настройки не разобран") from None
        if cid in seen_ids:
            raise bad("Один и тот же аккаунт указан в плане дважды")
        seen_ids.add(cid)
        item: dict = {"client_id": cid}
        if str(row.get("name") or "").strip():
            why = tg_config.name_problem(row["name"])
            if why:
                raise bad(f"Строка {n}: {why}")
            item["name"] = " ".join(tg_config.split_name(row["name"])).strip()
        if str(row.get("username") or "").strip():
            item["username"] = username(row["username"], f"строка {n}")
        if row.get("avatar") is not None:
            try:
                idx = int(row["avatar"])
            except (TypeError, ValueError):
                raise bad("План настройки не разобран") from None
            if not 0 <= idx < avatars:
                raise bad(f"Строка {n}: такого файла аватара нет")
            item["avatar"] = idx
        out["items"].append(item)
    if not out["items"]:
        raise bad("Не выбраны аккаунты")
    for value in plan.get("spare_usernames") or []:
        if str(value or "").strip():
            out["spare"].append(username(value, "запас"))
    if not steps and not any(len(i) > 1 for i in out["items"]):
        raise bad("Не выбрано ни одного действия")
    if not steps:
        idle = sum(1 for i in out["items"] if len(i) == 1)
        if idle:
            raise bad(f"{idle} из выбранных аккаунтов ничего не назначено — "
                      "добавьте строк или уберите лишние аккаунты")
    return out


@app.post("/api/tg/jobs/setup")
async def api_tg_job_setup(plan: str = Form(...), avatars: list[UploadFile] = File(default=[]),
                           u: dict = Depends(require("admin", "issuer"))):
    """Ставит задачу «настройка аккаунтов»: кому какое имя, username и аватар, плюс
    общие шаги (приватность, пароль 2FA, «о себе», папки). План страница собирает
    сама и показывает человеку до отправки — здесь он проверяется целиком.

    Пароль 2FA в базу не попадает: он остаётся в памяти сайта до конца задачи.
    """
    if len(avatars) > TG_AVATARS_MAX:
        raise HTTPException(status_code=400,
                            detail=f"Слишком много аватарок (больше {TG_AVATARS_MAX})")
    blobs: list[tuple[str, bytes]] = []
    total = 0
    for f in avatars:
        fname = os.path.basename(f.filename or "")
        blob = await f.read()
        total += len(blob)
        if total > TG_AVATARS_BYTES:
            raise HTTPException(status_code=400, detail="Аватарки вместе больше 64 МБ")
        kind = tg_config.image_kind(blob)
        if not kind or os.path.splitext(fname)[1].lower() not in tg_config.AVATAR_EXTS:
            raise HTTPException(status_code=400, detail=f"{fname}: это не картинка .jpg или .png")
        if len(blob) > tg_config.AVATAR_MAX_BYTES:
            raise HTTPException(status_code=400, detail=f"{fname}: файл больше 10 МБ")
        blobs.append((kind, blob))
    return await run_in_threadpool(_tg_job_setup, plan, blobs, u)


class TgSendBody(BaseModel):
    client_ids: list[int]
    tasks: list[dict]


@app.post("/api/tg/jobs/send")
def api_tg_job_send(body: TgSendBody, u: dict = Depends(require("admin", "issuer"))):
    """Ставит задачу рассылки. tasks — список {"bot": "...", "text": "..."}."""
    if not body.client_ids:
        raise HTTPException(status_code=400, detail="Не выбраны аккаунты")
    clean = []
    for t in body.tasks:
        if not isinstance(t, dict):
            continue
        bot = str(t.get("bot") or "").strip().lstrip("@")
        text = str(t.get("text") or "").strip()
        if bot and text:
            clean.append({"bot": bot, "text": text})
    if not clean:
        raise HTTPException(status_code=400, detail="Список сообщений пуст")

    with db.connect() as conn:
        found = [db.tg_get_client(conn, i) for i in dict.fromkeys(body.client_ids)]
        clients = [c for c in found if c]
        busy = db.tg_busy_clients(conn)
        not_ready = [c for c in clients if c.get("status") != "ready"]
        in_work = [c for c in clients if c.get("status") == "ready" and c["id"] in busy]
        take = [c for c in clients if c.get("status") == "ready" and c["id"] not in busy]
        if not take:
            why = ("все выбранные аккаунты уже в очереди" if in_work else
                   "у выбранных аккаунтов не готовы файлы" if not_ready else "аккаунтов нет")
            raise HTTPException(status_code=400, detail="Нечего запускать: " + why)
        if len(take) > TG_JOB_MAX:
            raise HTTPException(status_code=400,
                                detail=f"Слишком много аккаунтов в одной задаче (больше {TG_JOB_MAX})")
        job_id = db.tg_job_create(conn, "send",
                                  [(c["id"], c["name"]) for c in take],
                                  params={"tasks": clean},
                                  by=str(u["chat_id"]))
    tg_jobs.runner.wake()
    return {"ok": True, "id": job_id, "total": len(take),
            "skipped_not_ready": len(not_ready), "skipped_busy": len(in_work)}


def _tg_job_setup(plan: str, blobs: list[tuple[str, bytes]], u: dict) -> dict:
    spec = _tg_setup_plan(plan, len(blobs))
    if spec["password"] and not tg_jobs.runner.owns:
        # Пароль живёт в памяти процесса-исполнителя; из этого он до него не дойдёт,
        # и задача пропустила бы все аккаунты.
        raise HTTPException(status_code=409, detail=(
            "Эта копия сайта не исполняет очередь задач, поэтому пароль 2FA до "
            "исполнителя не дойдёт. Поставьте задачу с основного сайта или повторите "
            "через минуту, если сайт только что запустился."))
    if len(spec["items"]) > TG_JOB_MAX:
        raise HTTPException(status_code=400,
                            detail=f"Слишком много аккаунтов в одной задаче (больше {TG_JOB_MAX})")
    with db.connect() as conn:
        busy = db.tg_busy_clients(conn)
        take, not_ready, in_work, unfit = [], 0, 0, 0
        for item in spec["items"]:
            c = db.tg_get_client(conn, item["client_id"])
            if not c or c.get("status") != "ready":
                not_ready += 1
            elif c["id"] in busy:
                in_work += 1
            elif c.get("check_state") in tg_jobs.UNFIT_STATES:
                unfit += 1          # по последней проверке не работает — не трогаем
            else:
                take.append((c, item))
        if not take:
            why = ("все выбранные аккаунты уже в очереди" if in_work else
                   "выбранные аккаунты по последней проверке не работают" if unfit else
                   "у выбранных аккаунтов не готовы файлы")
            raise HTTPException(status_code=400, detail="Нечего запускать: " + why)
        with tg_jobs.staging:
            token, folder = "", None
            used = sorted({item["avatar"] for _c, item in take if "avatar" in item})
            try:
                names = {}
                if used:
                    token, folder = tg_jobs.new_files_dir()
                    for idx in used:
                        names[idx] = f"{idx:03d}{blobs[idx][0]}"
                        (folder / names[idx]).write_bytes(blobs[idx][1])
                params = {"steps": spec["steps"], "spare_usernames": spec["spare"]}
                if token:
                    params["files"] = token
                if spec["password"]:
                    params["secret"] = tg_jobs.put_secret(
                        {"password": spec["password"], "hint": spec["hint"]})
                rows = []
                for c, item in take:
                    mine = {k: item[k] for k in ("name", "username") if k in item}
                    if "avatar" in item:
                        mine["avatar"] = names[item["avatar"]]
                    rows.append((c["id"], c["name"], mine))
                job_id = db.tg_job_create(conn, "setup", rows, params, by=str(u["chat_id"]))
            except OSError as exc:
                if folder:
                    shutil.rmtree(folder, ignore_errors=True)
                raise HTTPException(status_code=500,
                                    detail=f"Не удалось сохранить аватарки: {exc}") from None
            except Exception:
                if folder:
                    shutil.rmtree(folder, ignore_errors=True)
                raise
    tg_jobs.runner.wake()
    return {"ok": True, "id": job_id, "total": len(take), "skipped_not_ready": not_ready,
            "skipped_busy": in_work, "skipped_unfit": unfit}


@app.get("/api/tg/jobs")
def api_tg_jobs(u: dict = Depends(require("admin", "issuer"))):
    with db.connect() as conn:
        items = [_tg_job_view(j) for j in db.tg_jobs_recent(conn)]
    return {"items": items,
            "active": any(j["status"] in db.TG_JOB_ACTIVE for j in items)}


@app.get("/api/tg/jobs/{job_id}")
def api_tg_job(job_id: int, u: dict = Depends(require("admin", "issuer"))):
    with db.connect() as conn:
        job = db.tg_job_get(conn, job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Задача не найдена")
        rows = db.tg_job_items(conn, job_id)
    return {"job": _tg_job_view(job),
            "items": [{"client_id": r["client_id"], "name": r["name"], "status": r["status"],
                       "result": r["result"], "finished_at": r["finished_at"]} for r in rows]}


@app.post("/api/tg/jobs/{job_id}/cancel")
def api_tg_job_cancel(job_id: int, u: dict = Depends(require("admin", "issuer"))):
    """Отмена. Идущая задача остановится после текущего аккаунта — операцию над
    аккаунтом посередине не обрываем."""
    with db.connect() as conn:
        if not db.tg_job_get(conn, job_id):
            raise HTTPException(status_code=404, detail="Задача не найдена")
        state = db.tg_job_cancel(conn, job_id)
        if state == "cancelled":
            # Отменённая в очереди задача до исполнителя не дойдёт — её пароль 2FA и
            # аватарки убираем сразу, а не «когда-нибудь после следующей задачи».
            try:
                tg_jobs.sweep(conn)
            except Exception:
                pass
    if not state:
        raise HTTPException(status_code=400, detail="Задача уже завершена")
    tg_jobs.runner.wake()
    return {"ok": True, "status": state}


# --- Правка профилей VK -----------------------------------------------------------
# Имя, пол, дата рождения, город, фото. Только админ. Сайт ставит очередь, исполняет
# vk_edit.runner — по одному аккаунту (или по два, см. vk_edit.parallel), с паузами.

VK_EDIT_MAX = 300
VK_EDIT_BYTES = 200 * 1024 * 1024


def _vk_edit_human(t) -> str:
    """Старые итоги правки хранят сырой текст Playwright («сбой: TimeoutError: … Call log …»)
    — показываем словами. Новые скрипт пишет уже так (ops/vk_edit.human_error)."""
    t = str(t or "")
    m = re.search(r"сбой: (\w*Timeout\w*):[^;]*", t)
    while m:
        who = re.search(r'name="([^"]{1,40})', m.group(0))
        t = t[:m.start()] + "VK не ответил вовремя" + \
            (f": «{who.group(1)}» не нажимается" if who else "") + t[m.end():]
        m = re.search(r"сбой: (\w*Timeout\w*):[^;]*", t)
    # остальной сырой текст Playwright — коротко; свои сообщения скрипта — без приставки
    t = re.sub(r"сбой: (\w+): [^;]*?(Locator\.|Page\.|Call log)[^;]*", r"сбой скрипта (\1)", t)
    t = re.sub(r"сбой: RuntimeError: ", "", t)
    return t.replace("кнопка «Сохранить» не нажимается — VK не принял введённое",
                     "VK не дал сохранить — кнопка «Сохранить» неактивна")


def _vk_edit_view(e: dict | None) -> dict | None:
    if not e:
        return None
    r = e.get("result") or {}
    p = e.get("params") or {}
    # что ставили в тот раз — окно правки показывает это у неотмеченных строк
    want = {"fio": " ".join(x for x in (p.get("first"), p.get("last")) if x),
            "sex": {"m": "м", "f": "ж"}.get(p.get("sex") or "", ""),
            "bday": p.get("bday") or "", "city": p.get("city") or "",
            "photo": p.get("photo_label") or os.path.basename(str(p.get("photo") or "")),
            "private": "закрытый" if p.get("private") else ""}
    return {"status": e["status"],
            "want": {k: v for k, v in want.items() if v},
            "at": e.get("finished_at") or e.get("started_at") or e.get("created_at") or "",
            "steps": vk_edit.steps_of(e.get("params") or {}),
            "done": r.get("done") or [], "pending": r.get("pending") or [],
            "same": r.get("same") or [],
            # язык VK был не русский и его переключили перед правкой
            "lang": r.get("lang") is not None,
            "failed": {k: _vk_edit_human(v) for k, v in (r.get("failed") or {}).items()},
            "message": _vk_edit_human(r.get("message")),
            "stage": r.get("stage") or "",
            # профиль не закрылся в антике — показываем отдельно от причин по полям
            "warn": r.get("warn") or ""}


@app.post("/api/vk/edit")
async def api_vk_edit(plan: str = Form(...), photos: list[UploadFile] = File(default=[]),
                      u: dict = Depends(require("admin"))):
    """Ставит правку профилей в очередь. plan — JSON {items: [{name, fio, sex, bday,
    city, photo}]}, photo — имя одного из присланных файлов. Пустое поле — не менять."""
    if len(photos) > vk_edit.PHOTOS_MAX:
        raise HTTPException(status_code=400,
                            detail=f"Слишком много фото (больше {vk_edit.PHOTOS_MAX})")
    blobs: list[tuple[str, bytes]] = []
    total = 0
    for f in photos:
        fname = os.path.basename(f.filename or "")
        blob = await f.read()
        total += len(blob)
        if total > VK_EDIT_BYTES:
            raise HTTPException(status_code=400, detail="Фото вместе больше 200 МБ")
        if not tg_config.image_kind(blob) or \
                os.path.splitext(fname)[1].lower() not in vk_edit.PHOTO_EXT:
            raise HTTPException(status_code=400, detail=f"{fname}: это не картинка .jpg или .png")
        if len(blob) > vk_edit.PHOTO_MAX:
            raise HTTPException(status_code=400, detail=f"{fname}: файл больше 10 МБ")
        blobs.append((fname, blob))
    return await run_in_threadpool(_vk_edit_add, plan, blobs, u)


def _vk_folder_photos(items: list[dict], have: set[str]) -> list[tuple[str, bytes]]:
    """Фото из папки на сервере (photo_ref в плане): берём с диска сами, браузер
    их не пересылает — так и сотни фото уходят одним запросом без предела загрузки."""
    refs: dict[str, str] = {}
    for raw in items:
        ref = str(raw.get("photo_ref") or "").strip()
        label = os.path.basename(str(raw.get("photo") or "").strip())
        if ref and label and label not in have:
            refs[label] = ref
    if not refs:
        return []
    root = _vk_photos_root()
    out = []
    for label, ref in refs.items():
        path = vk_edit.photo_by_ref(root, ref) if root else None
        if not path or os.path.splitext(label)[1].lower() not in vk_edit.PHOTO_EXT:
            raise HTTPException(status_code=400, detail=f"Фото из папки не найдено: {label}")
        if path.stat().st_size > vk_edit.PHOTO_MAX:
            raise HTTPException(status_code=400, detail=f"{label}: файл больше 10 МБ")
        blob = path.read_bytes()
        if not tg_config.image_kind(blob):
            raise HTTPException(status_code=400, detail=f"{label}: это не картинка .jpg или .png")
        out.append((label, blob))
    return out


def _vk_edit_add(plan: str, blobs: list[tuple[str, bytes]], u: dict, allow=None,
                 replace=None) -> dict:
    """allow(аккаунт) -> причина отказа ("" — можно): проверяется под блокировкой
    записи вместе с постановкой в очередь (агент: только вошедшие и не занятые).
    replace(conn, имена) -> освобождённые имена: снять с очереди прежние правки тех, кто
    прошёл все проверки, кроме «уже в очереди», — в той же записи; кому новая не
    встанет, у того прежняя и останется."""
    try:
        items = json.loads(plan)["items"]
        assert isinstance(items, list) and all(isinstance(x, dict) for x in items)
    except Exception:
        raise HTTPException(status_code=400, detail="План правки не по формату")
    blobs = blobs + _vk_folder_photos(items, {f for f, _ in blobs})
    fnames = [f for f, _ in blobs]
    if len(set(fnames)) != len(fnames):
        raise HTTPException(status_code=400, detail="Два фото с одинаковым именем файла")
    rows, errors, seen = [], [], set()
    for raw in items:
        name = str(raw.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        try:
            rows.append((name, vk_edit.plan_item(raw, set(fnames))))
        except ValueError as exc:
            errors.append(f"{name}: {exc}")
    if errors:
        raise HTTPException(status_code=400, detail="\n".join(errors[:10]))
    if len(rows) > VK_EDIT_MAX:
        raise HTTPException(status_code=400,
                            detail=f"Слишком много аккаунтов за раз (больше {VK_EDIT_MAX})")
    skipped, take = [], []
    with db.connect() as conn:
        if allow is not None or replace is not None:
            db.lock_writes(conn)            # состояние аккаунтов не сменится до записи очереди
        busy = db.vk_edit_busy(conn)
        verdict = []                        # (имя, что поменять, причина пропуска | "" | "busy")
        for name, params in rows:
            acc = db.get_account(conn, name)
            why = allow(acc) if allow is not None and acc else ""
            if not acc or (acc.get("status") or "") == "deleted":
                why = "нет в панели"
            elif not why and not vk_edit.norm_vk_id(acc.get("vk_id") or ""):
                why = "нет ID ВК — не с чем сверить страницу"
            verdict.append((name, params, why or ("busy" if name in busy else "")))
        wait = [n for n, _, w in verdict if w == "busy"]
        freed = set(replace(conn, wait)) if replace is not None and wait else set()
        for name, params, why in verdict:
            if why == "busy" and name not in freed:
                why = "правка уже в очереди"
            if why and why != "busy":
                skipped.append({"name": name, "why": why})
            else:
                take.append((name, params))
        if not take:
            raise HTTPException(status_code=400, detail="Нечего ставить: " + "; ".join(
                f"{s['name']} — {s['why']}" for s in skipped[:5]))
        batch = uuid.uuid4().hex[:12]
        used = {p["photo"] for _, p in take if p.get("photo")}
        saved: dict[str, str] = {}
        if used:
            folder = vk_edit.files_root() / batch
            folder.mkdir(parents=True, exist_ok=True)
            for fname, blob in blobs:
                if fname not in used:
                    continue
                # на диске — по номеру: «Anna.jpg» и «anna.jpg» на Windows один файл
                ext = os.path.splitext(vk_edit.safe_file_name(fname))[1]
                safe = f"{len(saved) + 1:03d}{ext}"
                (folder / safe).write_bytes(blob)
                saved[fname] = safe
        # photo_label — как фото звали в окне: на диске оно под номером, а показываем имя
        take = [(n, {**p, "photo": saved[p["photo"]], "photo_label": p["photo"]}
                 if p.get("photo") else p) for n, p in take]
        db.vk_edit_add(conn, batch, take, by=str(u["chat_id"]))
    vk_edit.runner.wake()
    return {"queued": len(take), "skipped": skipped}


@app.post("/api/vk/edit/cancel")
def api_vk_edit_cancel(body: NamesBody, u: dict = Depends(require("admin"))):
    """Снять с очереди ещё не начатые правки этих аккаунтов. Идущая доделается."""
    with db.connect() as conn:
        gone = db.vk_edit_cancel(conn, [n for n in body.names if n])
    return {"cancelled": gone}


class VkEditSettingsBody(BaseModel):
    dir: str = ""
    cities: str = ""


def _vk_photos_root() -> Path | None:
    with db.connect() as conn:
        raw = (db.get_setting(conn, vk_edit.PHOTOS_SETTING, "") or "").strip()
    return Path(raw) if raw else None


@app.get("/api/vk/edit/settings")
def api_vk_edit_settings(u: dict = Depends(require("admin"))):
    """Что ставит «Имя и фото из заявки»: папка с фото на сервере и город.
    saved — настройки уже сохраняли (иначе окно спросит их при первом нажатии)."""
    with db.connect() as conn:
        cities = db.get_setting(conn, vk_edit.CITY_SETTING, "") or ""
        saved = bool(db.setting_updated_at(conn, vk_edit.PHOTOS_SETTING)
                     or db.setting_updated_at(conn, vk_edit.CITY_SETTING))
    root = _vk_photos_root()
    return {"dir": str(root) if root else "", "dir_ok": bool(root and root.is_dir()),
            "cities": cities, "saved": saved}


@app.post("/api/vk/edit/settings")
def api_vk_edit_settings_set(body: VkEditSettingsBody, u: dict = Depends(require("admin"))):
    raw = body.dir.strip().strip('"').strip()
    if raw.startswith(("\\\\", "//")):
        raise HTTPException(status_code=400, detail="Нужна папка на самом сервере, не сетевой адрес")
    if raw and not Path(raw).is_dir():
        raise HTTPException(status_code=400, detail=f"На сервере нет такой папки: {raw}")
    cities = "\n".join(x.rstrip() for x in body.cities.strip().splitlines() if x.strip())
    try:
        rules = vk_edit.parse_city_rules(cities)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Города: " + str(exc))
    with db.connect() as conn:
        db.set_setting(conn, vk_edit.PHOTOS_SETTING, raw, by=str(u["chat_id"]))
        db.set_setting(conn, vk_edit.CITY_SETTING, cities, by=str(u["chat_id"]))
    return {"dir": raw, "cities": cities, "rules": len(rules)}


@app.post("/api/vk/photos/match")
def api_vk_photos_match(body: NamesBody, u: dict = Depends(require("admin"))):
    """Что взять каждому аккаунту по его папке в антике: фото из папки сотрудника
    ({ref, label, slot} | {why}) и город из таблицы настроек ({city} | {city_why})."""
    root = _vk_photos_root()
    lost = bool(root and not root.is_dir())      # папку переименовали — город всё равно подберём
    people = vk_edit.photo_people(root) if root and not lost else []
    with db.connect() as conn:
        try:
            rules = vk_edit.parse_city_rules(db.get_setting(conn, vk_edit.CITY_SETTING, "") or "")
        except ValueError:
            rules = []
        items = {}
        for name in body.names[:VK_EDIT_MAX]:
            acc = db.get_account(conn, name)
            if not acc:
                items[name] = {"why": "аккаунта нет в панели", "city_why": "аккаунта нет в панели"}
                continue
            if acc.get("folder_guess"):
                # папку угадали по пачке: по догадке чужое фото и город не берём
                why = "папка аккаунта угадана по пачке — проверьте её в заявке"
                items[name] = {"why": why, "city_why": why}
                continue
            folder = acc.get("folder") or ""
            it = {}
            if lost:
                it = {"why": f"папка с фото не найдена на сервере: {root}"}
            elif root:
                got = vk_edit.match_photo(people, name, folder)
                if got.get("photo"):
                    it = {"ref": vk_edit.photo_ref(root, got["photo"]), "slot": got["slot"],
                          "label": f"{got['person']} — {got['slot']}{got['photo'].suffix.lower()}"}
                else:
                    it = {"why": got["why"]}
            if rules:
                city, why = vk_edit.match_city(rules, folder)
                it.update({"city": city} if city else {"city_why": why})
            items[name] = it
    return {"dir": str(root) if root else "", "cities": bool(rules), "items": items}


@app.get("/api/vk/photos/file")
def api_vk_photos_file(ref: str, u: dict = Depends(require("admin"))):
    root = _vk_photos_root()
    path = vk_edit.photo_by_ref(root, ref) if root else None
    if not path:
        raise HTTPException(status_code=404, detail="Фото не найдено")
    if path.stat().st_size > vk_edit.PHOTO_MAX:
        raise HTTPException(status_code=400, detail=f"{path.name}: файл больше 10 МБ")
    with open(path, "rb") as fh:
        kind = tg_config.image_kind(fh.read(16))
    if not kind:
        raise HTTPException(status_code=400, detail=f"{path.name}: это не картинка .jpg или .png")
    return FileResponse(str(path), media_type="image/jpeg" if kind == ".jpg" else "image/png")


# --- статика (фронтенд Mini App) ----------------------------------------------

@app.get("/")
def index():
    # без no-cache браузер показывал прежнюю страницу и после обновления сайта (до Ctrl+F5)
    return FileResponse(WEBAPP_DIR / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    # браузеры просят его в корне сами, не глядя на <link rel="icon">
    return FileResponse(WEBAPP_DIR / "favicon.ico", media_type="image/x-icon",
                        headers={"Cache-Control": "public, max-age=86400"})


from panel import agent_mcp  # noqa: E402  — подключение ИИ-агента по MCP (/mcp)

app.include_router(agent_mcp.router)

if WEBAPP_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(WEBAPP_DIR)), name="static")
