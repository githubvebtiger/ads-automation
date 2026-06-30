"""Веб-приложение (Telegram Mini App) поверх той же БД, что и бот.

Бот остаётся «мотором» (фоновый воркер + пуш-уведомления). Здесь — удобный
интерфейс для людей: сотрудник запрашивает замену, выдающий вписывает креды,
админ видит всё. Действия пишутся в ту же SQLite — воркер бота их подхватывает.

Аутентификация — подпись Telegram initData (см. webauth). Отдельных логинов нет:
личность подтверждает Telegram, роль берём из той же системы ролей, что и бот.

Запуск (за Cloudflare Tunnel, наружу порты не открываем):
    uvicorn webapp:app --host 127.0.0.1 --port 8080
"""

import os

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from pathlib import Path

import bot
import db
import webauth

WEBAPP_DIR = Path(__file__).parent / "webapp"
INIT_MAX_AGE = int(os.environ.get("VK_WEBAPP_INIT_MAX_AGE", "86400"))

app = FastAPI(title="ads-automation webapp")

_token_cache = {"v": None}


def _bot_token() -> str:
    if _token_cache["v"] is None:
        _token_cache["v"] = bot.load_token()
    return _token_cache["v"]


def current_user(x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data")) -> dict:
    """Зависимость: проверяет подпись Telegram и возвращает {chat_id, username, role}."""
    data = webauth.verify_init_data(x_telegram_init_data, _bot_token(), INIT_MAX_AGE)
    if not data or not data.get("user"):
        raise HTTPException(status_code=401, detail="Недействительные данные Telegram.")
    user = data["user"]
    chat_id = user.get("id")
    username = user.get("username")
    bot._remember_contact(chat_id, username)          # @username → chat_id (для уведомлений)
    role = bot._role(chat_id, username)
    return {"chat_id": chat_id, "username": username, "role": role}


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


class FulfillItem(BaseModel):
    name: str
    login: str
    password: str


class FulfillBody(BaseModel):
    items: list[FulfillItem]


def _acc_view(a: dict) -> dict:
    st = a.get("status")
    return {"name": a.get("name"), "status": st, "label": bot.status_label(st)}


@app.get("/api/me")
def api_me(u: dict = Depends(current_user)):
    return u


@app.get("/api/board")
def api_board(u: dict = Depends(current_user)):
    """Заявки текущего пользователя (его «доска»)."""
    with db.connect() as conn:
        accs = db.accounts_for_requester(conn, str(u["chat_id"]))
    return {"items": [_acc_view(a) for a in accs]}


@app.get("/api/pending")
def api_pending(u: dict = Depends(require("admin", "issuer"))):
    """Заявки, ожидающие выдачи кредов."""
    with db.connect() as conn:
        reqs = db.pending_requests(conn)
    return {"items": [{"name": r["name"], "requested_by": r.get("requested_by") or "—"}
                      for r in reqs]}


@app.post("/api/request")
def api_request(body: RequestBody, u: dict = Depends(require("admin", "issuer", "user"))):
    """Создать заявки на замену по именам профилей."""
    names = bot.parse_request_names(body.names)
    if not names:
        raise HTTPException(status_code=400, detail="Не разобрал имена профилей.")
    who = u["username"] or str(u["chat_id"])
    created = 0
    with db.connect() as conn:
        for n in names:
            if db.request_replacement(conn, n, requested_by=who,
                                      requested_chat=str(u["chat_id"])):
                created += 1
    return {"created": created, "names": names}


@app.post("/api/fulfill")
def api_fulfill(body: FulfillBody, u: dict = Depends(require("admin", "issuer"))):
    """Выдать креды под заявки (ставит action=replace, воркер пересоздаст и войдёт)."""
    done, missing = [], []
    with db.connect() as conn:
        for it in body.items:
            login = bot._vk_login_form(it.login.strip())
            if db.fulfill_request(conn, it.name.strip(), login, it.password.strip()):
                done.append(it.name)
            else:
                missing.append(it.name)
    return {"done": done, "missing": missing}


@app.get("/api/status")
def api_status(u: dict = Depends(require("admin", "issuer"))):
    """Сводка по всем аккаунтам (счётчики по статусам)."""
    from collections import Counter
    with db.connect() as conn:
        accs = db.list_accounts(conn)
    by = Counter(a.get("status") or "—" for a in accs)
    pending = sum(1 for a in accs if (a.get("action") or "").strip())
    return {
        "total": len(accs),
        "pending_actions": pending,
        "by_status": [{"status": s, "label": bot.status_label(s), "count": n}
                      for s, n in by.most_common()],
    }


# --- статика (фронтенд Mini App) ----------------------------------------------

@app.get("/")
def index():
    return FileResponse(WEBAPP_DIR / "index.html")


if WEBAPP_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(WEBAPP_DIR)), name="static")
