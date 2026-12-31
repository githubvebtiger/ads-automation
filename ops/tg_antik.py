#!/usr/bin/env python3
"""Вход в Telegram Web внутри профиля антика — без кода, по QR.

Сайт открывает web.telegram.org в профиле антика с тем же наименованием, что у
аккаунта, считывает QR-код со страницы и подтверждает его сохранённой сессией
аккаунта (как будто QR отсканировали телефоном). Для Telegram это новое устройство
«Telegram Web», прежняя сессия остаётся рабочей.

    python ops\\tg_antik.py --session "C:\\...\\1.2.3 Иван.session"

Профиль: есть ровно один с таким наименованием — входим в нём; нет — создаём новый
с прокси из JSON аккаунта; несколько — ничего не делаем (неясно, какой нужен).
Открытый сейчас профиль не трогаем: в нём может работать человек или вход в VK.
Пароль 2FA, если Telegram Web его спросит, берётся из JSON аккаунта.

Ответ — одна строка JSON в stdout:

    {"status":"ok","state":"alive","profile":"1.2.3 Иван","created":false,"already":false,...}
    {"status":"error","state":"busy","stage":"preflight","message":"профиль открыт…"}

stage=preflight — до подтверждения QR дело не дошло, в аккаунте ничего не менялось.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import time
from pathlib import Path

import tg_common
from tg import tg_config
import tg_qr
from tg_common import ScriptError

WEB = "https://web.telegram.org/k/"
QR = 'canvas[class*="qrCanvas"]'
CHATS = "#column-left .chatlist, .chatlist-container"
PASSWORD = 'input[type="password"]'
PASSWORD_BAD = 'input[type="password"].error'     # tweb так помечает неверный пароль
PAGE_WAIT = 60.0            # страница и QR
DONE_WAIT = 60.0            # после подтверждения — пока откроется список чатов
QR_TRIES = 3                # QR живёт ~30 с: просрочился — читаем новый
# Вся работа с браузером — не дольше этого: иначе сайт убьёт скрипт по своему таймауту
# (tg_jobs.KINDS["antik"]), и профиль останется открытым. До неё — подключение к
# Telegram и запуск профиля, после — его остановка; на всё вместе задача даёт больше.
BROWSER_BUDGET = 360.0
LATE_START = 60.0           # антик не ответил на запуск — столько ждём окно, чтобы закрыть

# Кто вошёл в Telegram Web этого профиля (tweb хранит это в localStorage).
_WEB_USER = """() => { for (const k of ["account1", "user_auth"]) { try {
  const a = JSON.parse(localStorage.getItem(k) || "{}");
  const id = a.userId || a.id; if (id) return String(id); } catch (e) {} } return null; }"""


def antik_proxy(cfg: dict) -> str:
    """Прокси из JSON аккаунта → строка для профиля антика (как у профилей VK)."""
    p = tg_config.parse_proxy(cfg["proxy_attach"])
    s = f"{p['proxy_type']}://{p['addr']}:{p['port']}"
    if p.get("username"):
        s += f":{p['username']}:{p.get('password') or ''}"
    return s


def pick_profile(undetectable, name: str) -> dict | None:
    """Профиль антика с этим наименованием: один — его; нет — None; несколько — ошибка."""
    norm = undetectable.norm_name
    same = [p for p in undetectable.list_profiles(timeout=60)
            if isinstance(p, dict) and norm(p.get("name") or "") == norm(name)]
    if len(same) > 1:
        raise ScriptError(f"в антике {len(same)} профиля с наименованием «{name}» — оставьте "
                          "один, иначе неясно, в каком входить", "error", stage="preflight")
    return same[0] if same else None


def login_token(text: str | None) -> bytes:
    """tg://login?token=… → байты токена для auth.acceptLoginToken."""
    if not text or "token=" not in text:
        raise ScriptError("на странице Telegram Web не удалось прочитать QR-код", "error",
                          stage="preflight")
    raw = text.split("token=", 1)[1].split("&", 1)[0]
    return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))


SCREENS = (("chats", CHATS), ("bad", PASSWORD_BAD), ("password", PASSWORD), ("qr", QR))


async def _screen(page, wait: float, want=("chats", "password", "qr")) -> str:
    """Что показывает Telegram Web из want: chats | password | qr | "" (не дождались).
    Ждём только нужные экраны: сразу после подтверждения QR старый код ещё на
    странице, а после ввода пароля ещё видно его поле — это не ответ."""
    end = time.monotonic() + wait
    while time.monotonic() < end:
        for name, sel in ((n, s) for n, s in SCREENS if n in want):
            try:
                if await page.locator(sel).first.is_visible():
                    return name
            except Exception:
                pass
        await asyncio.sleep(0.7)
    return ""


def _expired(exc: BaseException) -> bool:
    return "Expired" in type(exc).__name__ or "EXPIRED" in str(exc)


async def _accept(client, page, timeout: float, progress: dict) -> None:
    """Читает QR со страницы и подтверждает его сессией. Просроченный — следующий.

    progress["sent"] — подтверждение ушло в Telegram и могло пройти: после этого
    любая ошибка уже не «аккаунт не тронут» (stage=steps)."""
    from telethon import functions
    last = None
    for _ in range(QR_TRIES):
        await asyncio.sleep(1.5)                 # QR дорисовывается после появления
        png = await page.locator(QR).first.screenshot(timeout=15000)
        token = login_token(await asyncio.to_thread(tg_qr.decode, png))
        progress["sent"] = True
        try:
            await asyncio.wait_for(client(functions.auth.AcceptLoginTokenRequest(token=token)),
                                   timeout)
            return
        except Exception as exc:
            if not _expired(exc):
                # Ответ Telegram (флуд, бан…) или его нет: принят ли вход — неизвестно.
                if isinstance(exc, asyncio.TimeoutError):
                    err = ScriptError("QR отправлен, но Telegram не ответил вовремя — "
                                      "проверьте профиль вручную", "error")
                else:
                    err = tg_common.explain(exc)
                err.extra["stage"] = "steps"
                raise err from None
            progress["sent"] = False             # просроченный код Telegram не принял
            last = exc
            await asyncio.sleep(3)               # страница сама покажет новый код
    raise ScriptError("QR-код всё время успевал устареть — повторите позже", "error",
                      stage="preflight") from last


async def _web(page, client, me, password: str, timeout: float, progress: dict) -> bool:
    """Входит на открытой странице. Вернёт True, если вход уже был."""
    await page.goto(WEB, wait_until="domcontentloaded", timeout=PAGE_WAIT * 1000)
    screen = await _screen(page, PAGE_WAIT)
    if screen == "chats":
        who = await page.evaluate(_WEB_USER)
        if not who:
            raise ScriptError("в Telegram Web этого профиля уже кто-то вошёл, а кто — не "
                              "понять; проверьте профиль вручную", "error", stage="preflight")
        if who != str(me.id):
            raise ScriptError("в Telegram Web этого профиля уже вошёл другой аккаунт — "
                              "выйдите из него вручную", "error", stage="preflight")
        return True
    if screen == "password":
        # прошлый запуск подтвердил QR, а до пароля 2FA не дошёл — доводим вход. Чей он,
        # по экрану не понять: после входа требуем, чтобы Telegram Web назвал этот аккаунт
        progress["resumed"] = True
        await _password(page, password)
        return await _check_user(page, me, strict=True)
    if screen != "qr":
        raise ScriptError("Telegram Web не показал QR-код для входа", "error", stage="preflight")
    await _accept(client, page, timeout, progress)
    return await _after_accept(page, me, password)


def _browser_error(exc: BaseException, progress: dict, secret: str) -> ScriptError:
    """Сбой антика, браузера или подтверждения → ошибка задачи. До отправки QR в
    Telegram — «аккаунт не тронут» и state=error: про саму сессию мы ничего не узнали
    (таймаут страницы — не «нет связи с Telegram»). После — исход неизвестен."""
    if isinstance(exc, ScriptError):
        return exc
    sent = progress.get("sent")
    text = str(exc).strip().splitlines()[0][:160] if str(exc).strip() else ""
    if secret:
        text = text.replace(secret, "***")      # в ответах антика бывает строка прокси
    what = f"{type(exc).__name__}: {text}" if text else type(exc).__name__
    if isinstance(exc, asyncio.TimeoutError):
        what = "не дождались ответа"
    if sent:
        return ScriptError(f"QR отправлен в Telegram, но дальше сбой ({what}) — проверьте "
                           "профиль вручную", "error", stage="steps")
    if progress.get("resumed"):
        return ScriptError(f"Telegram Web ждал пароль 2FA от прошлого входа, довести не "
                           f"вышло ({what}) — проверьте профиль вручную", "error", stage="steps")
    return ScriptError(f"антик или Telegram Web: {what}", "error", stage="preflight")


async def _after_accept(page, me, password: str) -> bool:
    screen = await _screen(page, DONE_WAIT, ("chats", "password"))
    if screen == "password":
        await _password(page, password)
    elif screen != "chats":
        raise ScriptError("QR подтверждён, но Telegram Web не открыл чаты — проверьте "
                          "профиль вручную", "error", stage="steps")
    return await _check_user(page, me)


async def _password(page, password: str) -> None:
    """Пароль 2FA из JSON аккаунта → чаты."""
    if not password:
        raise ScriptError("Telegram Web просит пароль 2FA, а в JSON аккаунта его нет",
                          "need_2fa", stage="steps")
    await page.locator(PASSWORD).first.fill(password)
    await page.keyboard.press("Enter")
    screen = await _screen(page, DONE_WAIT, ("chats", "bad"))
    if screen == "chats":
        return
    if screen == "bad" or await _screen(page, 1, ("password",)) == "password":
        raise ScriptError("Telegram Web не принял пароль 2FA из JSON", "need_2fa",
                          stage="steps")
    raise ScriptError("пароль 2FA введён, но Telegram Web не открыл чаты — проверьте "
                      "профиль вручную", "error", stage="steps")


async def _check_user(page, me, strict: bool = False) -> bool:
    """Вошёл именно этот аккаунт. strict — Telegram Web обязан его назвать (вход,
    начатый не нами); иначе неизвестный пользователь не ошибка: QR подтвердили мы.
    Возвращает False — вход сделан этим запуском."""
    try:
        who = await page.evaluate(_WEB_USER)
    except Exception:
        who = None
    if (who or strict) and who != str(me.id):
        raise ScriptError("в Telegram Web этого профиля оказался другой аккаунт или не "
                          "понять какой — проверьте профиль вручную", "error", stage="steps")
    return False


async def run(session: Path, json_path: Path | None, timeout: float) -> dict:
    from core import undetectable
    json_path = json_path or session.with_suffix(".json")
    cfg = tg_common.load_config(session, json_path)
    name = session.stem
    _, password = tg_config.stored_password(tg_config.read(json_path))
    # Сначала сессия: для мёртвой незачем ни создавать профиль, ни открывать его.
    client = tg_common.make_client(session, cfg, receive_updates=False)
    try:
        await tg_common.connect(client, timeout)
        me = await tg_common.authorized_me(client, timeout)
        progress = {"sent": False}
        secret = tg_config.parse_proxy(cfg["proxy_attach"]).get("password") or ""
        try:
            pid, created, start = _open_profile(undetectable, name, cfg)
        except Exception as exc:
            raise _browser_error(exc, progress, secret) from None
        result = {**tg_common.profile(me), "profile": name, "created": created}
        try:
            try:
                result["already"] = await asyncio.wait_for(
                    _browse(undetectable.cdp_endpoint(start), client, me, password, timeout,
                            progress),
                    BROWSER_BUDGET)
            except Exception as exc:
                raise _browser_error(exc, progress, secret) from None
        finally:
            note = _close_profile(undetectable, pid)
        if note:
            result["note"] = note
        return result
    finally:
        await tg_common.disconnect(client)


def _open_profile(undetectable, name: str, cfg: dict) -> tuple[str, bool, dict]:
    """Находит или создаёт профиль и запускает его. Открытый — не трогаем."""
    found = pick_profile(undetectable, name)
    created = found is None
    if created:
        pid = undetectable.create_profile({"name": name, "os": "Windows", "browser": "Chrome",
                                           "proxy": antik_proxy(cfg)})
    else:
        pid = str(found.get("id"))
        if str(found.get("status") or "").lower() == "started" or undetectable.lost_browser(pid):
            raise _busy()
    try:
        start = undetectable.start_profile(pid, start_pages="", reuse_started=False)
    except undetectable.ProfileStartedError:
        raise _busy() from None                  # открыли между проверкой и запуском
    except undetectable.ProfileLockedError:
        raise ScriptError("профиль в антике заблокирован — он открыт где-то ещё",
                          "busy", stage="preflight") from None
    except undetectable.UndetectableTransportError as exc:
        # ответа нет, а окно могло открыться: оно наше — закрываем, иначе осталось бы висеть
        if not exc.not_sent:
            until = time.monotonic() + LATE_START
            while not undetectable.is_started(pid) and time.monotonic() < until:
                time.sleep(3)
            if undetectable.is_started(pid):
                _close_profile(undetectable, pid)
        raise
    undetectable.remember_browser(pid, start, name)
    return pid, created, start


def _busy() -> ScriptError:
    return ScriptError("профиль в антике сейчас открыт — закройте его и повторите",
                       "busy", stage="preflight")


async def _browse(endpoint: str, client, me, password, timeout, progress) -> bool:
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(endpoint, timeout=PAGE_WAIT * 1000)
        context = browser.contexts[0] if browser.contexts else await browser.new_context()
        page = await context.new_page()
        already = await _web(page, client, me, password, timeout, progress)
        await asyncio.sleep(3)                   # дать вкладке записать вход в профиль
        return already


def _close_profile(undetectable, pid: str) -> str:
    """Останавливает профиль. Сбой уборки не отменяет итог входа — он уходит в note."""
    try:
        stopped = undetectable.stop_profile_verified(pid)
    except Exception:
        stopped = False
    try:
        undetectable.release_lock(pid)      # дать сохраниться, зависший замок снять
    except Exception:
        pass
    return "" if stopped else "профиль не закрылся сам — закройте его в антике"


def main() -> int:
    parser = argparse.ArgumentParser(description="Вход в Telegram Web в профиле антика")
    parser.add_argument("--session", required=True, help="путь к файлу .session")
    parser.add_argument("--json", dest="json_path", help="путь к JSON (по умолчанию рядом)")
    parser.add_argument("--timeout", type=float, default=tg_common.CONNECT_TIMEOUT,
                        help="таймаут запроса к Telegram, секунд")
    args = parser.parse_args()
    lock = None
    try:
        session = tg_common.session_arg(args.session)
        lock = tg_common.hold_session(session)
        info = asyncio.run(run(session, Path(args.json_path) if args.json_path else None,
                               args.timeout))
    except Exception as exc:
        err = tg_common.explain(exc)
        if not err.extra.get("stage"):
            # Ошибка Telegram/антика без пометки — до подтверждения QR (после него свои)
            err.extra["stage"] = "preflight"
        return tg_common.fail(err)
    finally:
        if lock:
            lock.release()
    tg_common.emit({"status": "ok", "state": "alive", **info})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
