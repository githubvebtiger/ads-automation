#!/usr/bin/env python3
"""Настройка одного аккаунта Telegram: имя, username, аватар, приватность, пароль
2FA, «о себе», папки чатов. Перенос программы Acc_setup на сайт.

    python ops\\tg_setup.py --session "C:\\...\\1.2.3 Иван.session" < задание.json

Задание приходит в stdin одной строкой JSON, а не аргументами: в нём пароль 2FA, а
командную строку видно в диспетчере задач. Выполняются только названные шаги:

    {"name": "Иван Петров",            имя и фамилия (делятся по первому пробелу)
     "usernames": ["ivan_p", "ivan_p2"],  первый — желаемый, дальше запасные
     "avatar": "C:\\...\\1.jpg",        новый аватар
     "drop_avatars": true,              убрать прежние аватарки
     "privacy": true,                   приватность по шаблону (см. PRIVACY)
     "password": "…", "hint": "…",      новый пароль 2FA
     "bio": true,                       очистить «о себе»
     "folders": true}                   удалить папки чатов

Главное правило — НЕ ПОТЕРЯТЬ АККАУНТ, поэтому до первого изменения скрипт:

1. проверяет само задание (пустой пароль, кривой username, нет файла аватара);
2. читает JSON аккаунта — без прокси и отпечатка устройства дальше не идёт;
3. берёт замок на сессию: вторым процессом её не открыть;
4. кладёт копию сессии и JSON в _backup рядом (tg_store.backup_client);
5. подключается через прокси и спрашивает «кто я» — сессия должна быть жива;
6. если будет меняться пароль 2FA — проверяет, что пароль из JSON подходит к
   аккаунту. Не подходит — пароль не трогает вовсе.

Смена пароля 2FA: новый пароль сначала пишется в JSON (поле twoFA_new) и только
потом уходит в Telegram. Оборвись связь посередине — в файле оба пароля, и при
следующем запуске скрипт сам выяснит, какой действует. Пустой пароль (он означал
бы «снять 2FA») не принимается.

Флуд, бан, смерть сессии и обрыв связи останавливают настройку этого аккаунта
сразу: остальные шаги не выполняются, а сайт по такому ответу останавливает всю
задачу — см. tg_jobs.

Ответ — одна строка JSON в stdout:

    {"status":"ok","state":"alive","steps":[{"key":"name","status":"ok","text":"…"}],…}
    {"status":"error","state":"partial","message":"…","steps":[…],…}   часть шагов не прошла
    {"status":"error","state":"flood","stage":"steps","message":"…","steps":[…]}

`stage`: "preflight" — до изменений дело не дошло, аккаунт не тронут; "steps" —
оборвалось по ходу, в `steps` видно, что успело выполниться.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
from pathlib import Path

import tg_common
from tg_common import ScriptError

from tg import tg_config  # noqa: E402  (путь к корню проекта добавляет tg_common)
from tg import tg_store  # noqa: E402

# Пауза между шагами, секунд: пачка изменений профиля за секунду — признак бота.
STEP_PAUSE = (8.0, 15.0)
UPLOAD_TIMEOUT = 120.0
PASSWORD_TIMEOUT = 120.0      # расчёт проверки пароля бывает долгим

# После такой ошибки аккаунт дальше не трогаем: Telegram либо просит остановиться,
# либо сессии больше нет, либо связь пропала и каждый следующий шаг ждал бы таймаута.
FATAL = ("flood", "dead", "banned", "network", "need_2fa")

# Шаблон приватности из исходной программы: (что, ключ, правило) — названия классов
# Telethon. По названиям, а не импортом: в старой версии библиотеки части ключей
# нет, и тогда не выполняется один пункт, а не весь скрипт.
PRIVACY = (
    ("номер телефона — никто", "InputPrivacyKeyPhoneNumber", "InputPrivacyValueDisallowAll"),
    ("время захода — никто", "InputPrivacyKeyStatusTimestamp", "InputPrivacyValueDisallowAll"),
    ("фото профиля — все", "InputPrivacyKeyProfilePhoto", "InputPrivacyValueAllowAll"),
    ("пересылка сообщений — никто", "InputPrivacyKeyForwards", "InputPrivacyValueDisallowAll"),
    ("звонки — никто", "InputPrivacyKeyPhoneCall", "InputPrivacyValueDisallowAll"),
    ("день рождения — никто", "InputPrivacyKeyBirthday", "InputPrivacyValueDisallowAll"),
    ("подарки — все", "InputPrivacyKeyStarGiftsAutoSave", "InputPrivacyValueAllowAll"),
    ("о себе — все", "InputPrivacyKeyAbout", "InputPrivacyValueAllowAll"),
    ("приглашения — Premium", "InputPrivacyKeyChatInvite", "InputPrivacyValueAllowPremium"),
)

STEP_TITLES = {
    "name": "имя", "username": "username", "avatar": "аватар",
    "drop_avatars": "прежние аватарки", "privacy": "приватность",
    "password": "пароль 2FA", "bio": "«о себе»", "folders": "папки чатов",
}
STEP_ORDER = ("name", "username", "avatar", "drop_avatars", "privacy", "password",
              "bio", "folders")


class StepError(Exception):
    """Шаг не выполнен, но аккаунт в порядке — остальные шаги идут дальше."""


class Fatal(Exception):
    """Настройку аккаунта надо прекратить (см. FATAL). Внутри — ScriptError."""

    def __init__(self, error: ScriptError):
        super().__init__(str(error))
        self.error = error


def _named(exc: BaseException, *names: str) -> bool:
    """Есть ли среди классов ошибки класс с таким названием (без импорта Telethon)."""
    return bool({cls.__name__ for cls in type(exc).__mro__} & set(names))


# --- задание ---------------------------------------------------------------------

def read_task(text: str) -> dict:
    """Задание из stdin: разобрать и проверить ДО подключения к аккаунту."""
    try:
        raw = json.loads(text)
    except ValueError:
        raise ScriptError("задание не разобрано: в stdin не JSON", "error") from None
    if not isinstance(raw, dict):
        raise ScriptError("задание должно быть объектом {…}", "error")
    task: dict = {"steps": []}

    if raw.get("name") is not None:
        why = tg_config.name_problem(raw["name"])
        if why:
            raise ScriptError(why, "error")
        task["first_name"], task["last_name"] = tg_config.split_name(raw["name"])
        task["steps"].append("name")

    usernames = [tg_config.clean_username(u) for u in (raw.get("usernames") or [])]
    usernames = list(dict.fromkeys(u for u in usernames if u))
    if usernames:
        for u in usernames:
            why = tg_config.username_problem(u)
            if why:
                raise ScriptError(f"username «{u}» не годится: {why}", "error")
        task["usernames"] = usernames
        task["steps"].append("username")

    if raw.get("avatar"):
        path = Path(str(raw["avatar"]))
        if path.suffix.lower() not in tg_config.AVATAR_EXTS:
            raise ScriptError("аватар должен быть файлом .jpg или .png", "error")
        try:
            size = path.stat().st_size
        except OSError:
            raise ScriptError("файл аватара не найден", "error") from None
        if not 0 < size <= tg_config.AVATAR_MAX_BYTES:
            raise ScriptError("файл аватара пустой или больше 10 МБ", "error")
        task["avatar"] = path
        task["steps"].append("avatar")

    for key in ("drop_avatars", "privacy"):
        if raw.get(key):
            task["steps"].append(key)

    if raw.get("password") is not None:
        why = tg_config.password_problem(raw["password"])
        if why:
            raise ScriptError(f"новый пароль 2FA не годится: {why}", "error")
        hint = str(raw.get("hint") or "").strip()
        if raw["password"].lower() in hint.lower():
            raise ScriptError("подсказка к паролю 2FA содержит сам пароль", "error")
        task["password"], task["hint"] = raw["password"], hint
        task["steps"].append("password")

    for key in ("bio", "folders"):
        if raw.get(key):
            task["steps"].append(key)

    if not task["steps"]:
        raise ScriptError("в задании нет ни одного шага", "error")
    task["steps"].sort(key=STEP_ORDER.index)
    pause = raw.get("pause")
    if isinstance(pause, (list, tuple)) and len(pause) == 2:
        task["pause"] = (max(0.0, float(pause[0])), max(0.0, float(pause[1])))
    return task


# --- JSON аккаунта ---------------------------------------------------------------

class JsonFile:
    """JSON аккаунта на диске. Меняем точечно: читаем как есть, правим названные
    поля, пишем через временный файл. Чужие поля и их порядок сохраняются."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def read(self) -> dict:
        return tg_config.read(self.path)

    def update(self, changes: dict | None = None, remove: tuple = ()) -> None:
        raw = self.read()
        raw.update(changes or {})
        for key in remove:
            raw.pop(key, None)
        tg_config.write(self.path, raw)


# --- обращения к Telegram --------------------------------------------------------

class Account:
    """Все запросы к Telegram — здесь. Логика шагов ниже про Telethon не знает, и
    тесты подменяют этот класс целиком."""

    def __init__(self, client, timeout: float = tg_common.CONNECT_TIMEOUT):
        self.client = client
        self.timeout = timeout

    async def _call(self, request, timeout: float | None = None):
        return await asyncio.wait_for(self.client(request), timeout or self.timeout)

    async def me(self):
        return await tg_common.authorized_me(self.client, self.timeout)

    async def set_name(self, first: str, last: str) -> None:
        from telethon import functions
        await self._call(functions.account.UpdateProfileRequest(first_name=first,
                                                                last_name=last))

    async def username_free(self, username: str) -> bool:
        from telethon import functions
        return bool(await self._call(functions.account.CheckUsernameRequest(username)))

    async def set_username(self, username: str) -> None:
        from telethon import functions
        await self._call(functions.account.UpdateUsernameRequest(username))

    async def upload_avatar(self, path: Path):
        """Ставит аватар. Вернёт id нового фото (или None, если Telegram его не назвал)."""
        from telethon import functions
        uploaded = await asyncio.wait_for(self.client.upload_file(str(path)), UPLOAD_TIMEOUT)
        result = await self._call(functions.photos.UploadProfilePhotoRequest(file=uploaded))
        return getattr(getattr(result, "photo", None), "id", None)

    async def photos(self) -> list:
        return list(await asyncio.wait_for(self.client.get_profile_photos("me"), self.timeout))

    async def delete_photos(self, photos: list) -> None:
        await asyncio.wait_for(self.client.delete_profile_photos(photos), self.timeout)

    async def set_privacy(self, key: str, rule: str) -> None:
        from telethon import functions, types
        try:
            request = functions.account.SetPrivacyRequest(key=getattr(types, key)(),
                                                          rules=[getattr(types, rule)()])
        except AttributeError:
            raise StepError("эта версия Telethon такой настройки не знает") from None
        await self._call(request)

    async def has_password(self) -> bool:
        from telethon import functions
        return bool((await self._call(functions.account.GetPasswordRequest())).has_password)

    async def password_ok(self, password: str) -> bool:
        """Подходит ли пароль 2FA к аккаунту. Ничего не меняет: запрос настроек
        пароля Telegram отдаёт только тому, кто пароль знает."""
        from telethon import functions
        from telethon.password import compute_check
        # Параметры проверки одноразовые — перед каждой попыткой берём свежие.
        pwd = await self._call(functions.account.GetPasswordRequest())
        if not pwd.has_password:
            return False
        try:
            await self._call(functions.account.GetPasswordSettingsRequest(
                password=compute_check(pwd, password)), PASSWORD_TIMEOUT)
        except Exception as exc:
            if _named(exc, "PasswordHashInvalidError"):
                return False
            raise
        return True

    async def change_password(self, current: str | None, new: str, hint: str) -> None:
        if not new:                     # пустой новый пароль у Telethon = «снять 2FA»
            raise StepError("пустой пароль 2FA не отправляется")
        await asyncio.wait_for(
            self.client.edit_2fa(current_password=current or None, new_password=new,
                                 hint=hint or ""), PASSWORD_TIMEOUT)

    async def clear_bio(self) -> None:
        from telethon import functions
        await self._call(functions.account.UpdateProfileRequest(about=""))

    async def folders(self) -> list[tuple[int, bool]]:
        """Папки чатов, которые можно удалить: (id, общая ли это папка-ссылка)."""
        from telethon import functions
        result = await self._call(functions.messages.GetDialogFiltersRequest())
        out = []
        for f in getattr(result, "filters", result) or []:
            fid = getattr(f, "id", None)
            if isinstance(fid, int) and fid > 1:      # 0 и 1 — «Все чаты» и архив
                out.append((fid, type(f).__name__ == "DialogFilterChatlist"))
        return out

    async def delete_folder(self, fid: int, chatlist: bool) -> None:
        from telethon import functions, types
        if chatlist:
            # Общую папку сначала покидаем; не вышло по-простому — удаляем как обычную.
            try:
                await self._call(functions.chatlists.LeaveChatlistRequest(
                    chatlist=types.InputChatlistDialogFilter(filter_id=fid), peers=[]))
                return
            except Exception as exc:
                if tg_common.explain(exc).state in FATAL:
                    raise
        await self._call(functions.messages.UpdateDialogFilterRequest(id=fid, filter=None))


# --- шаги ------------------------------------------------------------------------

async def step_name(acc, jf: JsonFile, task: dict) -> str:
    first, last = task["first_name"], task["last_name"]
    await acc.set_name(first, last)
    # В JSON имя правим, только если продавец его там держит: своих полей не заводим.
    raw = jf.read()
    changes = {k: v for k, v in (("first_name", first), ("last_name", last)) if k in raw}
    if changes:
        jf.update(changes)
    return f"{first} {last}".strip()


async def step_username(acc, jf: JsonFile, task: dict, current: str, spent: list) -> str:
    """Ставит первый свободный username из списка. Занятые складывает в spent —
    сайт уберёт их из запаса, чтобы не предлагать следующим аккаунтам."""
    for name in task["usernames"]:
        if current and current.lower() == name.lower():
            task["username_used"] = name
            return f"@{name} — уже стоит"
        try:
            if not await acc.username_free(name):
                spent.append(name)
                continue
            await acc.set_username(name)
        except Exception as exc:
            if _named(exc, "UsernameNotModifiedError"):
                task["username_used"] = name
                return f"@{name} — уже стоит"
            if _named(exc, "UsernameOccupiedError", "UsernameInvalidError",
                      "UsernamePurchaseAvailableError"):
                spent.append(name)
                continue
            raise
        task["username_used"] = name
        try:
            jf.update({"username": name})
        except (tg_config.ConfigError, OSError) as exc:
            return f"@{name} (в JSON записать не удалось: {type(exc).__name__})"
        return f"@{name}" + (f" (занято: {', '.join(spent)})" if spent else "")
    raise StepError("username занят или недоступен: " + ", ".join(spent)
                    + " — запасных не осталось")


async def step_avatar(acc, task: dict) -> str:
    task["avatar_id"] = await acc.upload_avatar(task["avatar"])
    task["avatar_set"] = True
    return task["avatar"].name


async def step_drop_avatars(acc, task: dict) -> str:
    """Убирает прежние аватарки. Если в этом же задании ставился новый аватар, то
    только после него и только когда он встал: аккаунт не должен остаться пустым."""
    if "avatar" in task and not task.get("avatar_set"):
        raise StepError("новый аватар не встал — прежние оставлены")
    photos = await acc.photos()
    if "avatar" in task:
        new_id = task.get("avatar_id")
        # Новое фото Telegram отдаёт первым; по id надёжнее, если он известен.
        old = [p for p in photos if getattr(p, "id", None) != new_id] if new_id else photos[1:]
    else:
        old = photos
    if not old:
        return "прежних аватарок нет"
    await acc.delete_photos(old)
    return f"удалено: {len(old)}"


async def step_privacy(acc) -> str:
    failed = []
    for label, key, rule in PRIVACY:
        try:
            await acc.set_privacy(key, rule)
        except StepError as exc:
            failed.append(f"{label} ({exc})")
        except Exception as exc:
            err = tg_common.explain(exc)
            if err.state in FATAL:
                raise
            failed.append(f"{label} ({err})")
    if failed:
        raise StepError("не применилось: " + "; ".join(failed))
    return f"{len(PRIVACY)} настроек"


async def settle_pending(acc, jf: JsonFile) -> str:
    """Хвост прошлой смены пароля: в JSON лежит и прежний пароль, и новый.

    Выясняем у Telegram, какой действует, и приводим файл в порядок. Если не
    подходит ни один — StepError, файл не трогаем: оба пароля остаются человеку.
    """
    raw = jf.read()
    pending = tg_config.pending_password(raw)
    if not pending:
        return ""
    key, current = tg_config.stored_password(raw)
    main = tg_config.PASSWORD_KEYS[0]
    if not await acc.has_password():
        # Пароля на аккаунте нет вовсе: прошлая смена не дошла, а прежний пароль
        # в JSON тоже ничего не открывает. Ожидающий убираем.
        jf.update(remove=(tg_config.PASSWORD_PENDING,))
        return "прошлая смена пароля не дошла до Telegram"
    if await acc.password_ok(pending):
        jf.update({key: pending, main: pending}, remove=(tg_config.PASSWORD_PENDING,))
        return "прошлая смена пароля дошла до Telegram — JSON исправлен"
    if current and await acc.password_ok(current):
        jf.update(remove=(tg_config.PASSWORD_PENDING,))
        return "прошлая смена пароля не дошла до Telegram — в силе прежний"
    raise StepError("в JSON два пароля 2FA (прежний и новый от оборванной смены), "
                    "к аккаунту не подходит ни один — пароль не трогаю")


async def check_password(acc, jf: JsonFile, task: dict) -> None:
    """Проверка перед сменой пароля — ДО любых изменений в аккаунте. Итог кладёт в
    task["password_plan"]: ("change", текущий|None) | ("same",) | ("refuse", причина)."""
    try:
        note = await settle_pending(acc, jf)
    except StepError as exc:
        task["password_plan"] = ("refuse", str(exc))
        return
    task["password_note"] = note
    if "password" not in task:
        return
    if not await acc.has_password():
        task["password_plan"] = ("change", None)
        return
    _key, current = tg_config.stored_password(jf.read())
    if not current:
        task["password_plan"] = ("refuse", "на аккаунте стоит пароль 2FA, а в JSON его нет")
    elif not await acc.password_ok(current):
        task["password_plan"] = ("refuse", "пароль 2FA из JSON к аккаунту не подходит")
    elif current == task["password"]:
        task["password_plan"] = ("same",)
    else:
        task["password_plan"] = ("change", current)


async def step_password(acc, jf: JsonFile, task: dict) -> str:
    plan = task.get("password_plan") or ("refuse", "проверка пароля не выполнялась")
    if plan[0] == "refuse":
        raise StepError(plan[1] + " — пароль не менялся")
    if plan[0] == "same":
        return "этот пароль уже установлен"
    current, new = plan[1], task["password"]
    pending_key, main = tg_config.PASSWORD_PENDING, tg_config.PASSWORD_KEYS[0]

    # 1. Новый пароль — на диск, и убедиться, что он там. Только потом в Telegram.
    try:
        jf.update({pending_key: new})
        saved = tg_config.pending_password(jf.read()) == new
    except (tg_config.ConfigError, OSError):
        saved = False
    if not saved:
        raise StepError("новый пароль не удалось записать в JSON — в Telegram он не отправлен")

    # 2. Смена.
    try:
        await acc.change_password(current, new, task.get("hint", ""))
    except StepError:
        _drop_pending(jf)               # до Telegram дело не дошло
        raise
    except Exception as exc:
        # Ошибка ещё не значит, что пароль прежний: запрос мог примениться, а ответ —
        # потеряться (обрыв связи, сбой на стороне Telegram, повтор запроса самой
        # библиотекой). Поэтому при ЛЮБОЙ ошибке спрашиваем у Telegram, подходит ли
        # новый пароль, и только по его ответу решаем, что оставить в JSON.
        err = tg_common.explain(exc)
        try:
            changed = await acc.password_ok(new)
        except Exception:
            raise Fatal(ScriptError(
                f"смена пароля 2FA оборвалась ({err}) — исход неизвестен. В JSON "
                "сохранены оба пароля (twoFA и twoFA_new); следующий запуск выяснит, "
                "какой действует",
                err.state if err.state in FATAL else "network", **err.extra)) from None
        if not changed:
            _drop_pending(jf)           # Telegram подтвердил: пароль прежний
            if err.state in FATAL:
                raise Fatal(err) from None
            raise StepError(f"Telegram пароль не сменил: {err}") from None

    # 3. Пароль сменён — переносим его в основное поле. Не вышло (файл на миг занят) —
    # он уже лежит в twoFA_new, и шаг всё равно выполнен.
    try:
        key, _old = tg_config.stored_password(jf.read())
        jf.update({key: new, main: new}, remove=(pending_key,))
    except (tg_config.ConfigError, OSError):
        return "сменён; в JSON записан как twoFA_new (основное поле обновить не удалось)"
    return "сменён, новый пароль записан в JSON"


def _drop_pending(jf: JsonFile) -> None:
    try:
        jf.update(remove=(tg_config.PASSWORD_PENDING,))
    except (tg_config.ConfigError, OSError):
        pass        # останется лишнее поле — следующий запуск разберётся (settle_pending)


async def step_bio(acc) -> str:
    await acc.clear_bio()
    return "очищено"


async def step_folders(acc) -> str:
    folders = await acc.folders()
    if not folders:
        return "папок нет"
    failed = []
    for fid, chatlist in folders:
        try:
            await acc.delete_folder(fid, chatlist)
        except Exception as exc:
            err = tg_common.explain(exc)
            if err.state in FATAL:
                raise
            failed.append(f"папка {fid} ({err})")
    if failed:
        raise StepError("не удалились: " + "; ".join(failed))
    return f"удалено: {len(folders)}"


# --- порядок работы --------------------------------------------------------------

async def run_steps(acc, jf: JsonFile, task: dict, me, sleep=asyncio.sleep) -> dict:
    """Выполняет шаги задания по порядку. Вернёт тело ответа скрипта."""
    steps: list[dict] = []
    spent: list[str] = []
    out = {"steps": steps, **tg_common.profile(me)}
    pause = task.get("pause", STEP_PAUSE)
    actions = {
        "name": lambda: step_name(acc, jf, task),
        "username": lambda: step_username(acc, jf, task, out["username"], spent),
        "avatar": lambda: step_avatar(acc, task),
        "drop_avatars": lambda: step_drop_avatars(acc, task),
        "privacy": lambda: step_privacy(acc),
        "password": lambda: step_password(acc, jf, task),
        "bio": lambda: step_bio(acc),
        "folders": lambda: step_folders(acc),
    }
    fatal: ScriptError | None = None
    for n, key in enumerate(task["steps"]):
        if n:
            await sleep(random.uniform(*pause))
        try:
            text = await actions[key]()
            steps.append({"key": key, "status": "ok", "text": text or ""})
        except StepError as exc:
            steps.append({"key": key, "status": "failed", "text": str(exc)})
        except Exception as exc:
            err = exc.error if isinstance(exc, Fatal) else tg_common.explain(exc)
            steps.append({"key": key, "status": "failed", "text": str(err)})
            if err.state in FATAL:
                fatal = err
                break
    for key in task["steps"][len(steps):]:
        steps.append({"key": key, "status": "skipped", "text": "не выполнялось"})

    if task.get("first_name") and _ok(steps, "name"):
        out["first_name"], out["last_name"] = task["first_name"], task["last_name"]
    if task.get("username_used"):
        out["username"] = task["username_used"]
    if spent:
        out["usernames_spent"] = spent
    if task.get("password_note"):
        out["note"] = task["password_note"]

    bad = [s for s in steps if s["status"] == "failed"]
    if fatal:
        return {"status": "error", "state": fatal.state, "stage": "steps",
                "message": f"остановлено на шаге «{STEP_TITLES[bad[-1]['key']]}»: {fatal}",
                **fatal.extra, **out}
    if bad:
        return {"status": "error", "state": "partial", "stage": "steps",
                "message": "не выполнено: " + "; ".join(
                    f"{STEP_TITLES[s['key']]} — {s['text']}" for s in bad), **out}
    return {"status": "ok", "state": "alive", **out}


def _ok(steps: list[dict], key: str) -> bool:
    return any(s["key"] == key and s["status"] == "ok" for s in steps)


async def setup(session_path: Path, json_path: Path, task: dict, timeout: float) -> dict:
    cfg = tg_common.load_config(session_path, json_path)
    jf = JsonFile(json_path)
    try:
        tg_store.backup_client(session_path.parent)
    except tg_store.TgStoreError as exc:
        raise ScriptError(f"{exc} — аккаунт не тронут", "error") from None
    client = tg_common.make_client(session_path, cfg, receive_updates=False)
    try:
        await tg_common.connect(client, timeout)
        acc = Account(client, timeout)
        me = await acc.me()
        if "password" in task or tg_config.pending_password(jf.read()):
            await check_password(acc, jf, task)
    except Exception as exc:
        await tg_common.disconnect(client)
        raise exc
    try:
        return await run_steps(acc, jf, task, me)
    finally:
        await tg_common.disconnect(client)


def main() -> int:
    parser = argparse.ArgumentParser(description="Настройка аккаунта Telegram")
    parser.add_argument("--session", required=True, help="путь к файлу .session")
    parser.add_argument("--json", dest="json_path", help="путь к JSON (по умолчанию рядом)")
    parser.add_argument("--timeout", type=float, default=tg_common.CONNECT_TIMEOUT,
                        help="таймаут одного запроса, секунд")
    args = parser.parse_args()
    lock = None
    try:
        # Байтами и в UTF-8: консоль Windows иначе читает stdin в своей кодировке.
        task = read_task(sys.stdin.buffer.read().decode("utf-8", errors="replace"))
        session = tg_common.session_arg(args.session)
        json_path = Path(args.json_path) if args.json_path else session.with_suffix(".json")
        lock = tg_common.hold_session(session)
        answer = asyncio.run(setup(session, json_path, task, args.timeout))
    except Exception as exc:        # до шагов дело не дошло — аккаунт не тронут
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
