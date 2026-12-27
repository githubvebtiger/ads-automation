#!/usr/bin/env python3
"""Пересоздание сессии одного аккаунта Telegram: новый вход с новым отпечатком
устройства, код берётся из прежней сессии, прежняя после этого завершается.
Перенос модуля renew-sessions программы Clone на сайт.

    python ops\\tg_renew.py --session "C:\\...\\1.2.3 Иван.session"

Главное правило — НЕ ПОТЕРЯТЬ АККАУНТ. Исходный модуль мог удалить прежние файлы
до подключения и стирал их, даже когда выйти из прежней сессии не удалось. Здесь
прежняя сессия остаётся рабочей и на своём месте, пока новая не доказала, что жива.

До первого запроса кода (всё это — «аккаунт не тронут»):

1. JSON и прокси годны, в JSON есть номер телефона;
2. замок на сессию: вторым процессом её не открыть;
3. копия сессии и JSON в `_backup` рядом (tg_store.backup_client);
4. прежняя сессия жива (запрос «кто я»);
5. если на аккаунте включён пароль 2FA — пароль из JSON к нему подходит. Без этого
   новая сессия не войдёт, а код уже будет потрачен;
6. служебный чат Telegram (777000) в прежней сессии открывается — код придёт туда.

Дальше:

7. новый отпечаток устройства и JSON новой сессии пишутся в подпапку `_new` —
   ДО входа, а не после: сессии без JSON не бывает ни в какой момент;
8. новая сессия запрашивает код, прежняя читает его из 777000 (только сообщение
   новее запроса), новая входит (с паролем 2FA, если он есть);
9. новая сессия должна оказаться тем же аккаунтом и прожить паузу на связи;
10. файл новой сессии проверяется на диске, ставится метка готовности;
11. только теперь прежняя сессия завершается, и новая пара встаёт на место прежней
    (tg_store.finish_swap). Не удалось завершить прежнюю — её файл не стирается, а
    уезжает в `_old`, и об этом сказано в ответе.

Оборвись скрипт после п. 10 — новую пару поставит на место следующее обращение к
аккаунту. Оборвись после входа, но до п. 10 — следующий запуск найдёт вошедшую
сессию в `_new` и продолжит с неё, не запрашивая код второй раз.

Языки приложения и системы у новой сессии остаются прежними: человек, сменивший
компьютер, язык не меняет (исходный модуль выбирал их наугад и независимо друг от
друга). Ключи приложения (app_id, app_hash) тоже прежние — как в исходном модуле.

Ответ — одна строка JSON в stdout:

    {"status":"ok","state":"alive","renewed":true,"user_id":1,"username":"ivan",…}
    {"status":"error","state":"…","stage":"preflight","message":"…"}   аккаунт не тронут
    {"status":"error","state":"…","stage":"steps","message":"…"}       прежняя сессия на месте
    {"status":"error","state":"partial","stage":"steps","renewed":true,…}
        новая сессия установлена, прежнюю завершить не удалось

`halt: true` в ответе — сайт останавливает всю задачу (см. tg_jobs).
"""

from __future__ import annotations

import argparse
import asyncio
import random
from pathlib import Path

import tg_common
import tg_setup
from tg_common import ScriptError

from tg import tg_config  # noqa: E402  (путь к корню проекта добавляет tg_common)
from tg import tg_store  # noqa: E402

SERVICE = 777000              # служебный аккаунт Telegram: от него приходят коды входа
CODE_TIMEOUT = 90.0           # сколько ждём код в прежней сессии, секунд
CODE_POLL = (2.0, 3.5)        # как часто заглядываем за кодом
SHORT_PAUSE = (1.0, 3.0)      # между шагами входа: мгновенная очередь запросов — признак бота
# Столько новая сессия остаётся на связи, прежде чем завершаем прежнюю. Если Telegram
# собирается сбросить свежий вход, пусть сделает это, пока прежняя сессия ещё жива.
SETTLE = (20.0, 40.0)

# Как Telegram доставил код. Взять его из прежней сессии можно только в первом случае.
VIA = {
    "SentCodeTypeApp": "в приложение",
    "SentCodeTypeSms": "по SMS", "SentCodeTypeSmsWord": "по SMS", "SentCodeTypeSmsPhrase": "по SMS",
    "SentCodeTypeFirebaseSms": "по SMS", "SentCodeTypeFragmentSms": "через Fragment",
    "SentCodeTypeCall": "звонком", "SentCodeTypeFlashCall": "звонком",
    "SentCodeTypeMissedCall": "звонком", "SentCodeTypeEmailCode": "на почту",
    "SentCodeTypeSetUpEmailRequired": "требует привязать почту",
}

_named = tg_setup._named


# --- обращения к Telegram --------------------------------------------------------

class Old(tg_setup.Account):
    """Прежняя сессия. От настройки ей нужны «кто я» и проверка пароля 2FA."""

    _service = None

    async def connect(self) -> None:
        await tg_common.connect(self.client, self.timeout)

    async def last_service_id(self) -> int:
        """id последнего сообщения от Telegram. Код ищем только в более новых: иначе
        за код сошёл бы прошлый, уже использованный."""
        self._service = await asyncio.wait_for(self.client.get_entity(SERVICE), self.timeout)
        messages = await asyncio.wait_for(
            self.client.get_messages(self._service, limit=1), self.timeout)
        return int(messages[0].id) if messages else 0

    async def find_code(self, after_id: int) -> str | None:
        messages = await asyncio.wait_for(
            self.client.get_messages(self._service, limit=5), self.timeout)
        for msg in messages or []:                  # новые идут первыми
            if int(getattr(msg, "id", 0) or 0) <= after_id:
                continue
            code = tg_config.find_code(getattr(msg, "message", None) or "")
            if code:
                return code
        return None

    async def log_out(self) -> bool:
        """Завершает сессию. Успех — Telethon сам стирает её файл. Любой сбой — False:
        сессия, возможно, ещё жива, и её файл трогать нельзя."""
        try:
            return bool(await asyncio.wait_for(self.client.log_out(), self.timeout))
        except Exception:
            return False

    async def disconnect(self) -> None:
        await tg_common.disconnect(self.client)


class New:
    """Новая сессия."""

    def __init__(self, client, timeout: float = tg_common.CONNECT_TIMEOUT):
        self.client = client
        self.timeout = timeout

    async def connect(self) -> None:
        await tg_common.connect(self.client, self.timeout)

    async def send_code(self, phone: str) -> str:
        """Запрашивает код входа. Вернёт, как Telegram его доставил (название типа)."""
        sent = await asyncio.wait_for(self.client.send_code_request(phone), self.timeout)
        return type(getattr(sent, "type", None)).__name__

    async def sign_in(self, phone: str, code: str) -> None:
        await asyncio.wait_for(self.client.sign_in(phone, code), self.timeout)

    async def sign_in_password(self, password: str) -> None:
        await asyncio.wait_for(self.client.sign_in(password=password),
                               tg_setup.PASSWORD_TIMEOUT)

    async def me(self):
        return await tg_common.authorized_me(self.client, self.timeout)

    async def log_out(self) -> bool:
        try:
            return bool(await asyncio.wait_for(self.client.log_out(), self.timeout))
        except Exception:
            return False

    async def close(self) -> None:
        """Записывает сессию на диск и отключается."""
        try:
            self.client.session.save()
        except Exception:
            pass
        await tg_common.disconnect(self.client)


def open_old(session_path: Path, cfg: dict, timeout: float) -> Old:
    return Old(tg_common.make_client(session_path, cfg, receive_updates=False), timeout)


def open_new(session_path: Path, cfg: dict, timeout: float) -> New:
    return New(tg_common.make_client(session_path, cfg, receive_updates=False), timeout)


# --- проверки до начала ----------------------------------------------------------

SAME_DEVICE = ("устройство и версия приложения оставлены прежними: в JSON аккаунта "
               "система не Windows, а список устройств сайта — настольный")


async def known_password(old, jf) -> str:
    """Пароль 2FA, с которым войдёт новая сессия ("" — на аккаунте его нет).
    Включён, а в JSON его нет или он не подходит — ScriptError: начинать нельзя."""
    try:
        await tg_setup.settle_pending(old, jf)     # хвост оборванной смены пароля
    except tg_setup.StepError as exc:
        raise ScriptError(f"{exc}. Сначала разберитесь с паролем — аккаунт не тронут",
                          "error") from None
    if not await old.has_password():
        return ""
    _key, password = tg_config.stored_password(jf.read())
    if not password:
        raise ScriptError("на аккаунте включён пароль 2FA, а в JSON его нет — новая "
                          "сессия не войдёт. Аккаунт не тронут", "error")
    if not await old.password_ok(password):
        raise ScriptError("пароль 2FA из JSON к аккаунту не подходит — новая сессия не "
                          "войдёт. Аккаунт не тронут", "error")
    return password


# --- вход новой сессии -----------------------------------------------------------

async def adopt(st: dict, client_dir: Path, raw: dict, me, timeout: float) -> bool:
    """Хвост прошлого запуска: в `_new` лежит сессия без метки готовности. Если она
    успела войти в этот аккаунт — берём её (второй вход подряд хуже одного). True —
    взяли; False — брать нечего, `_new` можно чистить."""
    session = tg_store.new_file(client_dir, "session")
    cfg_path = tg_store.new_file(client_dir, "json")
    if not tg_store.session_key_ok(session):
        return False
    # От прошлого запуска берём только отпечаток — под ним та сессия входила. Прокси,
    # пароль 2FA и остальное — из нынешнего JSON аккаунта: между запусками его могли
    # поправить, и старая копия при установке затёрла бы правку.
    try:
        stale = tg_config.read(cfg_path)
        fingerprint = {key: stale[key] for key in tg_config.FINGERPRINT_ALIASES}
        if not tg_config.desktop_system(raw) and all(
                fingerprint[key] == raw.get(key) for key in fingerprint):
            st["note"] = SAME_DEVICE
        tg_config.write(cfg_path, tg_config.apply_fingerprint(raw, fingerprint))
        cfg = tg_config.load(cfg_path)
    except (tg_config.ConfigError, KeyError, OSError):
        # Ключ в сессии есть, а под каким устройством она входила — уже не узнать.
        # Не удаляем: откладываем в _old, там её найдёт человек.
        st["keep"] = True               # не вышло отложить — тем более не трогаем
        tg_store.shelve_new(client_dir)
        st["keep"] = False
        return False
    new = open_new(session, cfg, timeout)
    try:
        await new.connect()
        who = await new.me()
    except Exception as exc:
        await new.close()
        if tg_common.explain(exc).state == "dead":
            return False                # войти она не успела
        st["keep"] = True               # не узнали (сеть, флуд) — не трогаем до ясности
        raise
    if getattr(who, "id", None) != getattr(me, "id", None):
        if not await new.log_out():
            await new.close()
            tg_store.shelve_new(client_dir)
        return False
    st["new"], st["entered"] = new, True
    return True


async def wait_code(old, after_id: int, sleep, rng) -> str:
    waited = 0.0
    while waited < CODE_TIMEOUT:
        delay = rng.uniform(*CODE_POLL)
        await sleep(delay)
        waited += delay
        code = await old.find_code(after_id)
        if code:
            return code
    raise ScriptError(f"код входа не пришёл в прежнюю сессию за {int(CODE_TIMEOUT)} с",
                      "error")


async def enter(st: dict, client_dir: Path, raw: dict, cfg: dict, phone: str,
                password: str, old, after_id: int, pool: dict, timeout: float,
                sleep, rng) -> None:
    """Новый вход: отпечаток и JSON в `_new`, запрос кода, код из прежней сессии."""
    tg_store.drop_new(client_dir)
    if tg_config.desktop_system(raw):
        fingerprint = tg_config.new_fingerprint(pool, rng, avoid=cfg, lang=False)
    else:
        # Аккаунт с телефона. Список устройств у нас настольный, так что отпечаток не
        # трогаем: для Telegram это повторный вход с того же устройства. Сессия при
        # этом всё равно новая, а прежняя будет завершена.
        fingerprint = {}
        st["note"] = SAME_DEVICE
    cfg_path = tg_store.new_file(client_dir, "json")
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    tg_config.write(cfg_path, tg_config.apply_fingerprint(raw, fingerprint))
    new_cfg = tg_config.load(cfg_path)      # тем же разбором, каким его прочтут потом
    new = st["new"] = open_new(tg_store.new_file(client_dir, "session"), new_cfg, timeout)
    await new.connect()
    await sleep(rng.uniform(*SHORT_PAUSE))
    via = await new.send_code("+" + phone)
    if via != "SentCodeTypeApp":
        raise ScriptError(f"Telegram отправил код не в приложение ({VIA.get(via, via)}) — "
                          "взять его из прежней сессии нельзя", "error")
    code = await wait_code(old, after_id, sleep, rng)
    await sleep(rng.uniform(*SHORT_PAUSE))
    try:
        await new.sign_in("+" + phone, code)
    except Exception as exc:
        if _named(exc, "SessionPasswordNeededError"):
            if not password:
                raise ScriptError("Telegram спросил пароль 2FA, которого перед началом "
                                  "на аккаунте не было", "error") from None
            await sleep(rng.uniform(*SHORT_PAUSE))
            try:
                await new.sign_in_password(password)
            except Exception as failed:
                if tg_common.explain(failed).state in ("network", "flood"):
                    st["keep"] = True       # то же: пароль мог дойти, а ответ — нет
                raise
        elif _named(exc, "PhoneCodeInvalidError"):
            raise ScriptError("Telegram не принял код из прежней сессии", "error") from None
        elif _named(exc, "PhoneCodeExpiredError"):
            raise ScriptError("код входа устарел раньше, чем новая сессия его ввела",
                              "error") from None
        else:
            if tg_common.explain(exc).state in ("network", "flood"):
                # Ответа нет — но вход мог и пройти. Файл не трогаем: следующий
                # запуск спросит у Telegram, вошла ли эта сессия (см. adopt).
                st["keep"] = True
            raise
    st["entered"] = True


async def _put_away(st: dict, err: ScriptError, client_dir: Path) -> str:
    """Что делать с файлами новой сессии после неудачи. Вернёт приписку к итогу."""
    new = st["new"]
    if st["keep"] or (st["entered"] and err.state in ("network", "flood")):
        # Новая сессия вошла (или мы не смогли это выяснить). Удалить её файл
        # значило бы оставить на аккаунте вход без файла — оставляем до ясности.
        if new:
            await new.close()
        return ("; новая сессия сохранена в папке _new аккаунта — следующий запуск "
                "продолжит с неё, не запрашивая код заново")
    if st["entered"]:
        if new and await new.log_out():
            tg_store.drop_new(client_dir)
            return ""
        if new:
            await new.close()
        tg_store.shelve_new(client_dir)
        return "; выйти из новой сессии не удалось — её файлы отложены в папку _old аккаунта"
    if new:
        await new.close()
    tg_store.drop_new(client_dir)
    return ""


def _fail(err: ScriptError, text: str, out: dict) -> dict:
    return {"status": "error", "state": err.state, "stage": "steps",
            "message": text, **err.extra, **out}


async def steps(old, me, client_dir: Path, raw: dict, cfg: dict, phone: str,
                password: str, after_id: int, pool: dict, timeout: float,
                sleep=asyncio.sleep, rng=random) -> dict:
    """Всё, что после проверок. Возвращает тело ответа; прежняя сессия остаётся
    рабочей и на месте при любом исходе, кроме успешного."""
    out = tg_common.profile(me)
    st: dict = {"new": None, "entered": False, "keep": False, "note": ""}
    try:
        if not await adopt(st, client_dir, raw, me, timeout):
            await enter(st, client_dir, raw, cfg, phone, password, old, after_id, pool,
                        timeout, sleep, rng)
        new = st["new"]
        who = await new.me()
        if getattr(who, "id", None) != getattr(me, "id", None):
            raise ScriptError("новая сессия вошла в другой аккаунт", "error")
        await sleep(rng.uniform(*SETTLE))
        who = await new.me()                # пережила ли новая сессия паузу
        await new.close()
        try:
            tg_store.mark_ready(client_dir)
        except tg_store.TgStoreError as exc:
            raise ScriptError(str(exc), "error") from None
    except Exception as exc:
        err = tg_common.explain(exc)
        new = st["new"]
        if st["entered"] and err.state == "dead":
            # «Сессия не действует» здесь — про НОВУЮ сессию. Прежняя жива, и сайт не
            # должен записать аккаунту «не действует»; но раз Telegram сбросил свежий
            # вход, следующие аккаунты той же операцией трогать нельзя.
            err = ScriptError("Telegram сбросил новую сессию сразу после входа", "error",
                              halt=True)
        text = f"{err}. Прежняя сессия на месте"
        try:
            text += await _put_away(st, err, client_dir)
        except Exception as failed:
            # Уборка итог не меняет: код уже запрошен, и сказать «аккаунт не тронут»
            # из-за занятого файла было бы неправдой.
            text += (f"; убрать файлы новой сессии не удалось ({type(failed).__name__}) — "
                     "проверьте папку _new аккаунта")
            out = {**out, "halt": True}
        return _fail(err, text, out)

    # Новая сессия готова и лежит на диске. Теперь — и только теперь — прежняя.
    out.update(tg_common.profile(who))
    if st["note"]:
        out["note"] = st["note"]
    logged_out = await old.log_out()
    await old.disconnect()
    try:
        tg_store.finish_swap(client_dir)
    except tg_store.TgStoreError as exc:
        return _fail(ScriptError(str(exc), "error"),
                     f"новая сессия готова, но {exc}. Она лежит в папке _new аккаунта и "
                     "встанет на место при следующем обращении к нему"
                     + ("" if logged_out else "; прежнюю сессию завершить не удалось"),
                     {**out, "renewed": True})
    if not logged_out:
        return {"status": "error", "state": "partial", "stage": "steps", "renewed": True,
                "message": "новая сессия установлена, но прежнюю завершить не удалось: она "
                           "осталась в списке устройств аккаунта, её файл — в папке _old "
                           "аккаунта", **out}
    return {"status": "ok", "state": "alive", "renewed": True, **out}


# --- порядок работы --------------------------------------------------------------

async def renew(session_path: Path, json_path: Path, timeout: float,
                sleep=asyncio.sleep, rng=random, pool_path=None) -> dict:
    client_dir = session_path.parent
    cfg = tg_common.load_config(session_path, json_path)
    jf = tg_setup.JsonFile(json_path)
    raw = jf.read()
    try:
        phone = tg_config.clean_phone(raw.get("phone"))
    except tg_config.ConfigError:
        raise ScriptError("в JSON нет номера телефона (phone) — без него код входа не "
                          "запросить", "config") from None
    try:
        pool = tg_config.load_given_pool(pool_path)
    except tg_config.ConfigError as exc:
        raise ScriptError(f"{exc} — аккаунт не тронут", "error") from None
    try:
        tg_store.backup_client(client_dir)
    except tg_store.TgStoreError as exc:
        raise ScriptError(f"{exc} — аккаунт не тронут", "error") from None
    old = open_old(session_path, cfg, timeout)
    try:
        await old.connect()
        me = await old.me()
        password = await known_password(old, jf)
        raw = jf.read()                     # проверка пароля могла поправить JSON
        try:
            after_id = await old.last_service_id()
        except Exception as exc:
            if tg_common.explain(exc).state != "error":
                raise
            raise ScriptError("в прежней сессии не открывается служебный чат Telegram "
                              "(777000) — код входа взять неоткуда. Аккаунт не тронут",
                              "error") from None
    except BaseException:
        await old.disconnect()
        raise
    try:
        return await steps(old, me, client_dir, raw, cfg, phone, password, after_id, pool,
                           timeout, sleep, rng)
    except Exception as exc:
        # Сюда доходит только непредвиденное. Проверки уже позади, так что main() не
        # должен назвать это «аккаунт не тронут»: говорим как есть и останавливаем задачу.
        return {"status": "error", "state": "error", "stage": "steps", "halt": True,
                "message": f"сбой уже после начала пересоздания: {tg_common.explain(exc)}. "
                           "Проверьте папку аккаунта (_new, _old) вручную"}
    finally:
        await old.disconnect()


def main() -> int:
    parser = argparse.ArgumentParser(description="Пересоздание сессии Telegram")
    parser.add_argument("--session", required=True, help="путь к файлу .session")
    parser.add_argument("--json", dest="json_path", help="путь к JSON (по умолчанию рядом)")
    parser.add_argument("--timeout", type=float, default=tg_common.CONNECT_TIMEOUT,
                        help="таймаут одного запроса, секунд")
    parser.add_argument("--pool", help="свой список устройств (JSON); по умолчанию "
                                       "встроенный ops/tg_devices.json")
    args = parser.parse_args()
    lock = None
    try:
        session = tg_common.session_arg(args.session)
        json_path = Path(args.json_path) if args.json_path else session.with_suffix(".json")
        lock = tg_common.hold_session(session)
        answer = asyncio.run(renew(session, json_path, args.timeout,
                                   pool_path=args.pool or None))
    except Exception as exc:        # до запроса кода дело не дошло — аккаунт не тронут
        err = tg_common.explain(exc)
        tg_common.emit({"status": "error", "state": err.state, "stage": "preflight",
                        "message": str(err), **err.extra})
        return 1
    finally:
        if lock:
            lock.release()
    tg_common.emit(answer)
    return 0 if answer["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
