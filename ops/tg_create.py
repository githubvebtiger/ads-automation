#!/usr/bin/env python3
"""Создание сессии Telegram входом по номеру телефона: новый файл .session и JSON
к нему со случайным отпечатком устройства. Перенос модуля telegram-session-creator
программы Clone на сайт.

Скрипт ведёт диалог: код подтверждения (и пароль 2FA, если он нужен) вводит человек
на сайте, пока скрипт держит соединение. Общение — строками JSON:

    stdin, первая строка — задание:
        {"phone": "+79001234567", "proxy": "хост:порт:логин:пароль",
         "dir": "C:\\...\\tg-create\\<ключ>", "name": "1.2.3 Иван", "password": "…"}
    stdout:  {"status":"need_code","via":"в приложение","attempts":3}
    stdin:   {"code":"12345"}            или {"cancel":true}
    stdout:  {"status":"need_password"}  — если на аккаунте 2FA, а пароль не дали
    stdin:   {"password":"…"}
    stdout:  {"status":"ok","state":"alive","user_id":1,"username":"ivan",…}
             {"status":"error","state":"…","message":"…"}

Всё секретное (пароль 2FA, код) идёт только через stdin: командную строку видно в
диспетчере задач, а пароль, начинающийся с «-», исходный модуль принимал за ключ.

Что исправлено против исходного модуля:

* JSON пишется ДО входа, а не после паузы в 15–20 секунд: сессии без JSON не бывает
  ни в какой момент, остановка посреди работы ничего не оставляет «наполовину»;
* прокси обязателен — без него вход шёл бы с адреса сервера;
* языки приложения и системы согласованы (ru → ru-RU);
* пароль 2FA можно ввести по ходу, не тратя второй код;
* неверный код не обрывает вход: три попытки.

Файлы создаются в рабочей папке задания, а не в хранилище аккаунтов: на место их
кладёт сайт, и только после ответа «ok». После успешного входа в папке появляется
метка `authorized` — такую папку сайт не удаляет, даже если сам упал посередине.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import sys
import threading
from pathlib import Path

import tg_common
from tg_common import ScriptError

from tg import tg_config  # noqa: E402  (путь к корню проекта добавляет tg_common)
from tg import tg_store  # noqa: E402

INPUT_WAIT = 300.0            # сколько ждём код или пароль от человека, секунд
PASSWORD_TIMEOUT = 120.0      # расчёт проверки пароля бывает долгим
CODE_TRIES = 3
PASSWORD_TRIES = 3
SHORT_PAUSE = (1.0, 3.0)      # между шагами входа
SETTLE = (15.0, 20.0)         # сколько новая сессия остаётся на связи после входа
MARK = "authorized"           # метка в рабочей папке: сессия вошла в аккаунт

VIA = {
    "SentCodeTypeApp": "в приложение Telegram на другом устройстве",
    "SentCodeTypeSms": "по SMS", "SentCodeTypeSmsWord": "по SMS",
    "SentCodeTypeSmsPhrase": "по SMS", "SentCodeTypeFirebaseSms": "по SMS",
    "SentCodeTypeFragmentSms": "в Fragment", "SentCodeTypeCall": "звонком",
    "SentCodeTypeFlashCall": "звонком", "SentCodeTypeMissedCall": "звонком",
    "SentCodeTypeEmailCode": "на почту, привязанную к аккаунту",
}


def _named(exc: BaseException, *names: str) -> bool:
    return bool({cls.__name__ for cls in type(exc).__mro__} & set(names))


class Account:
    """Все запросы к Telegram — здесь; тесты подменяют этот класс целиком."""

    def __init__(self, client, timeout: float = tg_common.CONNECT_TIMEOUT):
        self.client = client
        self.timeout = timeout

    async def connect(self) -> None:
        await tg_common.connect(self.client, self.timeout)

    async def send_code(self, phone: str) -> str:
        sent = await asyncio.wait_for(self.client.send_code_request(phone), self.timeout)
        return type(getattr(sent, "type", None)).__name__

    async def sign_in(self, phone: str, code: str) -> None:
        await asyncio.wait_for(self.client.sign_in(phone, code), self.timeout)

    async def sign_in_password(self, password: str) -> None:
        await asyncio.wait_for(self.client.sign_in(password=password), PASSWORD_TIMEOUT)

    async def me(self):
        return await tg_common.authorized_me(self.client, self.timeout)

    async def log_out(self) -> bool:
        try:
            return bool(await asyncio.wait_for(self.client.log_out(), self.timeout))
        except Exception:
            return False

    async def close(self) -> None:
        try:
            self.client.session.save()
        except Exception:
            pass
        await tg_common.disconnect(self.client)


def open_account(session_path: Path, cfg: dict, timeout: float) -> Account:
    return Account(tg_common.make_client(session_path, cfg, receive_updates=False), timeout)


# --- задание ---------------------------------------------------------------------

def read_task(text: str) -> dict:
    """Задание из первой строки stdin: разобрать и проверить ДО обращения к Telegram."""
    try:
        raw = json.loads(text)
    except ValueError:
        raise ScriptError("задание не разобрано: в stdin не JSON", "error") from None
    if not isinstance(raw, dict):
        raise ScriptError("задание должно быть объектом {…}", "error")
    try:
        phone = tg_config.clean_phone(raw.get("phone"))
    except tg_config.ConfigError as exc:
        raise ScriptError(str(exc), "config") from None
    proxy = str(raw.get("proxy") or "").strip()
    try:
        tg_config.parse_proxy(proxy)
    except tg_config.ConfigError as exc:
        raise ScriptError(f"прокси: {exc}", "config") from None
    try:
        name = tg_store.safe_part(str(raw.get("name") or ""))
    except tg_store.TgStoreError as exc:
        raise ScriptError(str(exc), "error") from None
    folder = str(raw.get("dir") or "").strip()
    if not folder:
        raise ScriptError("в задании нет рабочей папки", "error")
    password = raw.get("password")
    if password is not None and not isinstance(password, str):
        raise ScriptError("пароль 2FA должен быть строкой", "error")
    timeout = raw.get("timeout")
    if timeout is None:
        timeout = tg_common.CONNECT_TIMEOUT
    elif isinstance(timeout, bool) or not isinstance(timeout, (int, float)) \
            or not 5 <= timeout <= 600:
        raise ScriptError("таймаут подключения должен быть числом от 5 до 600 секунд",
                          "error")
    pool = raw.get("pool")
    if pool is not None and not isinstance(pool, str):
        raise ScriptError("путь к списку устройств должен быть строкой", "error")
    return {"phone": phone, "proxy": proxy, "name": name, "dir": Path(folder),
            "password": password or "", "timeout": float(timeout), "pool": pool or None}


def _clean_code(value) -> str:
    """Код, как его набрал человек: «12 345» и «12-345» — тоже код."""
    code = re.sub(r"[\s\-]", "", str(value if value is not None else ""))
    return code if re.fullmatch(r"\d{4,8}", code) else ""


# --- вход ------------------------------------------------------------------------

async def _code_stage(acc, phone: str, via: str, ask, sleep, rng) -> bool:
    """Ввод кода. Вернёт True, если Telegram после кода спросил пароль 2FA."""
    tries, error = CODE_TRIES, ""
    while True:
        prompt = {"status": "need_code", "via": via, "attempts": tries}
        if error:
            prompt["error"] = error
        code = _clean_code((await _reply(ask, prompt)).get("code"))
        if not code:
            error = "код — это 5–6 цифр из сообщения Telegram"      # попытку не тратим
            continue
        await sleep(rng.uniform(*SHORT_PAUSE))
        try:
            await acc.sign_in("+" + phone, code)
            return False
        except Exception as exc:
            if _named(exc, "SessionPasswordNeededError"):
                return True
            if _named(exc, "PhoneCodeExpiredError"):
                raise ScriptError("код устарел — запросите новый", "error") from None
            if not _named(exc, "PhoneCodeInvalidError"):
                raise
        tries -= 1
        if tries <= 0:
            raise ScriptError(f"код введён неверно {CODE_TRIES} раза — запросите новый",
                              "error")
        error = "неверный код"


async def _password_stage(acc, password: str, ask, sleep, rng) -> str:
    """Вход с паролем 2FA: сначала тот, что дали заранее, потом спрашиваем. Вернёт
    пароль, который подошёл."""
    tries, error = PASSWORD_TRIES, ""
    while True:
        if not password:
            prompt = {"status": "need_password", "attempts": tries}
            if error:
                prompt["error"] = error
            password = str((await _reply(ask, prompt)).get("password") or "")
            if not password:
                error = "пароль пустой"                              # попытку не тратим
                continue
        await sleep(rng.uniform(*SHORT_PAUSE))
        try:
            await acc.sign_in_password(password)
            return password
        except Exception as exc:
            if not _named(exc, "PasswordHashInvalidError"):
                raise
        tries -= 1
        if tries <= 0:
            raise ScriptError(f"пароль 2FA не подошёл {PASSWORD_TRIES} раза", "error")
        password, error = "", "пароль 2FA не подошёл"


async def _reply(ask, prompt: dict) -> dict:
    """Спрашивает человека и ждёт ответ. Нет ответа или «отмена» — ScriptError."""
    answer = await ask(prompt)
    if answer is None:
        raise ScriptError("ответ не получен вовремя — вход отменён", "cancelled")
    if answer.get("cancel"):
        raise ScriptError("вход отменён", "cancelled")
    return answer


async def create(task: dict, ask, timeout: float = tg_common.CONNECT_TIMEOUT,
                 sleep=asyncio.sleep, rng=random) -> dict:
    """Вход по номеру. Возвращает тело ответа. `ask(запрос)` — показать человеку
    запрос и дождаться ответа (словарь) либо None, если ответа нет."""
    folder, name, phone = task["dir"], task["name"], task["phone"]
    session_path, json_path = folder / (name + ".session"), folder / (name + ".json")
    fingerprint = tg_config.new_fingerprint(tg_config.load_given_pool(task.get("pool")), rng)
    raw = tg_config.new_account(phone, task["proxy"], fingerprint)
    folder.mkdir(parents=True, exist_ok=True)
    if session_path.exists() or json_path.exists():
        raise ScriptError("в рабочей папке уже лежат файлы сессии", "error")
    tg_config.write(json_path, raw)             # JSON раньше сессии
    cfg = tg_config.load(json_path)             # тем же разбором, каким его прочтут потом

    acc = open_account(session_path, cfg, timeout)
    signed = unsure = False
    try:
        await acc.connect()
        await sleep(rng.uniform(*SHORT_PAUSE))
        via = await acc.send_code("+" + phone)
        if via == "SentCodeTypeSetUpEmailRequired":
            raise ScriptError("Telegram требует сначала привязать к аккаунту почту — "
                              "сделайте это в приложении и повторите", "error")
        try:
            asked = await _code_stage(acc, phone, VIA.get(via, via), ask, sleep, rng)
            if asked:
                password = await _password_stage(acc, task["password"], ask, sleep, rng)
        except Exception as exc:
            # Сеть в этих шагах — только у самого входа: ответа нет, но он мог пройти.
            unsure = tg_common.explain(exc).state == "network"
            raise
        signed = True
        (folder / MARK).write_text("", encoding="utf-8")
        if asked:
            raw[tg_config.PASSWORD_KEYS[0]] = password
            tg_config.write(json_path, raw)
        me = await acc.me()
        await sleep(rng.uniform(*SETTLE))
        me = await acc.me()                     # пережила ли сессия первые секунды
        await acc.close()
        if not tg_store.session_key_ok(session_path):
            raise ScriptError("файл сессии не записался на диск", "error")
        return {"status": "ok", "state": "alive", "has_password": asked,
                **tg_common.profile(me)}
    except Exception as exc:
        err = tg_common.explain(exc)
        text, kept = str(err), False
        if not signed and unsure:
            await acc.close()
            kept = True
            text += " — вошла ли сессия в аккаунт, неизвестно"
        elif not signed:
            await acc.close()                   # в аккаунт не вошли — убирать нечего
        elif err.state in ("network", "flood"):
            # Вошли, но связь пропала: сессия, скорее всего, жива. Файлы оставляем.
            await acc.close()
            kept = True
        elif err.state == "dead":
            await acc.close()
            text = "Telegram сбросил новую сессию сразу после входа"
        elif await acc.log_out():
            pass                                # вышли сами — входа на аккаунте не осталось
        else:
            await acc.close()
            kept = True
        if kept:
            (folder / MARK).write_text("", encoding="utf-8")
        else:
            _wipe(folder, session_path, json_path)
        return {"status": "error", "state": err.state, "message": text,
                **({"kept": True} if kept else {}), **err.extra}


def _wipe(folder: Path, *files: Path) -> None:
    for path in (*files, files[0].with_name(files[0].name + "-journal"), folder / MARK):
        try:
            path.unlink()
        except OSError:
            pass


# --- провод до сайта --------------------------------------------------------------

class Wire:
    """Строки stdin — в очередь цикла событий. Читает отдельный поток: чтение stdin
    блокирует, а соединение с Telegram в это время должно жить."""

    def __init__(self, stream=None):
        self.loop = asyncio.get_running_loop()
        self.queue: asyncio.Queue = asyncio.Queue()
        self.stream = stream or sys.stdin.buffer
        threading.Thread(target=self._pump, name="stdin", daemon=True).start()

    def _put(self, item) -> None:
        try:
            self.loop.call_soon_threadsafe(self.queue.put_nowait, item)
        except RuntimeError:
            pass                                # цикл уже закрыт — отвечать некому

    def _pump(self) -> None:
        try:
            for line in iter(self.stream.readline, b""):
                self._put(line)
        finally:
            self._put(None)                     # сайт закрыл провод (или остановлен)

    async def ask(self, prompt: dict) -> dict | None:
        tg_common.emit(prompt)
        try:
            line = await asyncio.wait_for(self.queue.get(), INPUT_WAIT)
        except asyncio.TimeoutError:
            return None
        if line is None:
            return None
        try:
            data = json.loads(line.decode("utf-8", errors="replace"))
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}


async def _amain(task: dict) -> dict:
    return await create(task, Wire().ask, task["timeout"])


def main() -> int:
    try:
        # Байтами и в UTF-8: консоль Windows иначе читает stdin в своей кодировке.
        task = read_task(sys.stdin.buffer.readline().decode("utf-8", errors="replace"))
        answer = asyncio.run(_amain(task))
    except Exception as exc:        # до запроса кода дело не дошло
        err = tg_common.explain(exc)
        answer = {"status": "error", "state": err.state, "message": str(err), **err.extra}
    tg_common.emit(answer)
    sys.stdout.flush()
    # Поток чтения stdin может ещё ждать строку; обычный выход с ним спотыкается о
    # замок stdin. Всё записано и закрыто — выходим сразу.
    os._exit(0 if answer.get("status") == "ok" else 1)


if __name__ == "__main__":
    main()
