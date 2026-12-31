"""Обёртка над Local API Undetectable.

Документация: https://docs.undetectable.io/en/api/
По умолчанию локальный сервер слушает 127.0.0.1:25325 (программа должна быть запущена).
Эндпоинты:
    GET /list                       — список профилей
    GET /profile/start/{profileID}  — запуск, в data: websocket_link, debug_port, ...
    GET /profile/stop/{profileID}   — остановка (убивает браузер; см. close_browser)
Формат ответа: {"code": ..., "status": "...", "data": ...}
"""

import json
import logging
import os
import re
import time
from pathlib import Path

import requests

from core.paths import ROOT

log = logging.getLogger("vkbot.undetectable")

BASE_URL = os.environ.get("UNDETECTABLE_BASE_URL", "http://127.0.0.1:25325")


# Невидимые знаки, которые приезжают с именем из мессенджеров и таблиц: это не буквы
INVISIBLE = dict.fromkeys(
    [0x00AD, 0x200B, 0x200C, 0x200D, 0x200E, 0x200F, 0x2060, 0xFEFF,
     *range(0x202A, 0x202F), *range(0x2066, 0x206A)], " ")
_GLUED = re.compile(r"^(\d+(?:\.\d+)+\.?)(?=[^\W\d_])")       # номер вплотную к имени
_CODE_DOT = re.compile(r"^(\d+(?:\.\d+)+)\.(?=\s|$)")        # точка после номера


def clean_name(s) -> str:
    """Имя, каким оно должно быть: «7.5.2Игорь  Петров » → «7.5.2 Игорь Петров»."""
    return _GLUED.sub(r"\1 ", " ".join(str(s or "").translate(INVISIBLE).split()))


def norm_name(s) -> str:
    """Имя профиля для сравнения: лишние пробелы, регистр, номер вплотную к имени и точка
    после номера — не различие. Так «7.5.2Игорь» и «7.5.2  Игорь» — один аккаунт, а не
    «профиль не найден» или второй профиль рядом. Одно правило на всю систему."""
    return _CODE_DOT.sub(r"\1", clean_name(s)).casefold()


_DUP_SUFFIX = re.compile(r"[\s._()\-]+\(?\d{1,4}\)?$")   # « 2», «(2)», «-2», «_2»


def base_name(s) -> str:
    """«Базовое» имя — без хвостового дубль-индекса, чтобы «Имя» и «Имя 2» совпадали.
    Отделённый разделителем номер срезаем всегда; прилипшую цифру («Имя2») —
    ТОЛЬКО если в имени есть пробел (чтобы не резать телефоны вида vk-7999…)."""
    n = norm_name(s)
    b = _DUP_SUFFIX.sub("", n).strip()
    if b and b != n:
        return b
    if " " in n:                                # «...Игоревич2» → «...Игоревич»
        b2 = re.sub(r"\d+$", "", n).strip()
        if b2 and b2 != n:
            return b2
    return n
# Старт профиля на слабом/загруженном VPS бывает дольше 30с → даём запас (env).
TIMEOUT = int(os.environ.get("UNDETECTABLE_TIMEOUT", "90"))


class UndetectableError(RuntimeError):
    """Любая ошибка при работе с Local API Undetectable."""


def _request(method: str, path: str, body: dict | None = None,
             params: dict | None = None, timeout: float | None = None) -> dict:
    """Единый HTTP-вызов к Local API: запрос → разбор JSON → проверка status.
    timeout — для быстрых проверок (по умолчанию общий TIMEOUT)."""
    url = f"{BASE_URL}{path}"
    try:
        resp = requests.request(method, url, json=body, params=params, timeout=timeout or TIMEOUT)
    except requests.RequestException as exc:
        # не дошёл до антика ТОЛЬКО при отказе соединения или таймауте ПОДКЛЮЧЕНИЯ.
        # Таймаут чтения и обрыв после отправки («Connection aborted», RemoteDisconnected)
        # — запрос ушёл, антик мог его выполнить.
        text = repr(exc)
        not_sent = (isinstance(exc, requests.ConnectTimeout)
                    or "NewConnectionError" in text or "refused" in text.lower())
        raise UndetectableTransportError(
            f"Не удалось обратиться к Undetectable по {url}. "
            f"Запущена ли программа и верный ли порт? Причина: {exc}", not_sent=not_sent
        ) from exc

    try:
        payload = resp.json()
    except ValueError as exc:
        raise UndetectableTransportError(f"Ответ {url} не является JSON: {resp.text[:200]}") from exc

    # API кладёт смысловой статус в поле "status"; ошибки приходят с status != "success".
    if str(payload.get("status")).lower() not in ("success", "ok"):
        raise UndetectableError(f"Undetectable вернул ошибку на {path}: {payload}")
    return payload


def _get(path: str, params: dict | None = None, timeout: float | None = None) -> dict:
    return _request("GET", path, params=params, timeout=timeout)


def _post(path: str, body: dict) -> dict:
    return _request("POST", path, body)


def list_profiles(timeout: float | None = None) -> list[dict]:
    """Список профилей. Каждый элемент содержит как минимум id/name/status.

    ВАЖНО: основной формат /list — словарь, где КЛЮЧ = ID профиля, а само
    значение (name/status/cloud_id/...) ID не содержит. Поэтому ключ нужно
    переложить в поле id, иначе поиск по id работать не будет.
    """
    # timeout передаём, только если он задан: старые вызовы и подмены _get в тестах
    # аргумента timeout не знают
    data = (_get("/list", timeout=timeout) if timeout else _get("/list")).get("data", {})
    if isinstance(data, dict):
        # Иногда API заворачивает список в {"profiles": [...]} / {"data": [...]}.
        for wrapper_key in ("profiles", "data"):
            inner = data.get(wrapper_key)
            if isinstance(inner, list):
                return inner
        # Базовый случай: словарь, ключ которого — это ID профиля.
        profiles = []
        for key, value in data.items():
            if isinstance(value, dict):
                p = dict(value)
                p.setdefault("id", key)
                profiles.append(p)
        return profiles
    return data


def resolve_profile_id(profile_ref: str) -> str:
    """Принимает ID, имя или cloud_id профиля, возвращает реальный ID из /list.
    Имя сопоставляем терпимо: точный ID/cloud_id → точное имя (без учёта пробелов/
    регистра) → базовое имя (без дубль-индекса «Имя 2»)."""
    profiles = list_profiles()
    ref = str(profile_ref)
    nref, bref = norm_name(ref), base_name(ref)
    base_hit = None
    for p in profiles:
        if not isinstance(p, dict):
            continue
        if ref in (str(p.get("id")), str(p.get("cloud_id"))):
            return str(p.get("id"))
        if norm_name(p.get("name")) == nref:       # точное имя (норм. пробелы/регистр)
            return str(p.get("id"))
        if base_hit is None and base_name(p.get("name")) == bref:
            base_hit = str(p.get("id"))            # запасной: совпало базовое имя
    if base_hit:
        return base_hit
    examples = ", ".join(
        f"{p.get('name')}={p.get('id')}" for p in profiles[:5] if isinstance(p, dict)
    )
    raise UndetectableError(
        f"Профиль '{profile_ref}' не найден в Undetectable. "
        f"Доступно профилей: {len(profiles)}. Примеры: {examples or '—'}."
    )


def get_profile(profile_id: str) -> dict:
    """Возвращает запись профиля из /list по его ID (или None-словарь)."""
    for p in list_profiles():
        if isinstance(p, dict) and str(p.get("id")) == str(profile_id):
            return p
    return {}


def find_profiles_by_name(name: str) -> list[dict]:
    """Возвращает ВСЕ профили с указанным именем (имена не уникальны!)."""
    return [
        p for p in list_profiles()
        if isinstance(p, dict) and p.get("name") == name
    ]


def _listed() -> list[dict]:
    """/list для решений «удалить/создать». Пустой список — сбой, а не «профилей нет»:
    так антик отвечает, пока не загрузился, и замена создала бы вторые профили."""
    profiles = [p for p in list_profiles() if isinstance(p, dict)]
    if not profiles:
        raise UndetectableTransportError("антик вернул пустой список профилей — повторим позже")
    return profiles


def find_profiles_like(name: str) -> list[dict]:
    """Все профили с этим именем без учёта лишних пробелов и регистра. По точному имени
    замена не видела старый профиль «12.4.3  Михаил» (два пробела) и создавала рядом
    второй. «Имя 2» и «Имя (1)» сюда НЕ входят: это может быть другой аккаунт."""
    want = norm_name(name)
    return [p for p in _listed() if norm_name(p.get("name")) == want]


def find_profile_by_ids(ids) -> dict | None:
    """Профиль, чей id или cloud_id есть в ids (как бы он ни назывался), либо None."""
    ids = {str(i) for i in ids if i}
    if not ids:
        return None
    for p in _listed():
        if ids & {str(p.get("id") or ""), str(p.get("cloud_id") or "")}:
            return p
    return None


def profiles_present(ids) -> set[str]:
    """Какие из этих id профилей ещё есть в /list — проверка, что удаление сработало."""
    ids = {str(i) for i in ids}
    return ids & {str(p.get("id")) for p in _listed()}


def _folder_of(p: dict) -> str:
    """Имя облачной папки/группы профиля. В Undetectable реальная группировка —
    в поле cloud_group (его задаёт tocloud); локальное поле folder обычно пустое,
    поэтому оно лишь запасной вариант. "" — профиль без группы."""
    return (p.get("cloud_group") or p.get("folder") or "")


def _names_from_payload(data) -> list[str]:
    """Достаёт имена групп/папок из ответа /groupslist|/folderslist, терпимо к форме:
    список строк, список словарей {name/title}, или словарь id→(имя/объект)."""
    out: list[str] = []
    if isinstance(data, dict):
        for k in ("groups", "folders", "data", "list", "items"):
            if isinstance(data.get(k), list):
                data = data[k]
                break
        else:
            for v in data.values():
                if isinstance(v, dict) and v.get("name"):
                    out.append(str(v["name"]))
                elif isinstance(v, str):
                    out.append(v)
            return out
    if isinstance(data, list):
        for it in data:
            if isinstance(it, dict):
                n = it.get("name") or it.get("title") or it.get("group")
                if n:
                    out.append(str(n))
            elif isinstance(it, str):
                out.append(it)
    return out


def list_group_names() -> list[str]:
    """Все облачные группы/папки из антика (включая ПУСТЫЕ) через /groupslist и
    /folderslist. Пусто, если эндпоинты недоступны — тогда сработает фолбэк из /list."""
    names: list[str] = []
    for path in ("/groupslist", "/folderslist"):
        try:
            names += _names_from_payload(_get(path).get("data"))
        except Exception:
            pass
    return names


def list_folders() -> dict[str, int]:
    """Облачные папки (группы) и число профилей в них. Берём реальный список из
    /groupslist|/folderslist (чтобы показывались и ПУСТЫЕ, только что созданные
    папки), и добавляем счётчики по профилям из /list. Ключ "" — «без группы»."""
    folders: dict[str, int] = {}
    for name in list_group_names():          # реальные папки, включая пустые
        if name:
            folders.setdefault(name, 0)
    for p in list_profiles():                # + число профилей в каждой
        if isinstance(p, dict):
            name = _folder_of(p)
            folders[name] = folders.get(name, 0) + 1
    return folders


def find_profiles_by_folder(folder: str) -> list[dict]:
    """Все профили в указанной облачной папке/группе (folder='' — без группы)."""
    return [
        p for p in list_profiles()
        if isinstance(p, dict) and _folder_of(p) == folder
    ]


# Стартовая страница при запуске профиля. Local API НЕ умеет прописывать её в сам
# профиль (в /profile/create такого поля нет) — только открыть вкладку при запуске
# через параметр start-pages. Пусто = не открывать (поведение по умолчанию антика).
START_PAGES = os.environ.get("VK_START_URL", "https://vk.ru/")


class UndetectableTransportError(UndetectableError):
    """Сбой связи с Local API (таймаут, обрыв, не-JSON ответ). not_sent=True — запрос
    до антика не дошёл (соединение отклонено: антик не запущен) — действие точно не
    выполнено; иначе антик мог его выполнить, не успев ответить."""
    def __init__(self, msg: str, not_sent: bool = False):
        super().__init__(msg)
        self.not_sent = not_sent


class ProfileLockedError(UndetectableError):
    """Профиль заблокирован в Undetectable («Profile is locked») — открыт где-то
    ещё или завис. Отдельный класс: вход бессмысленно повторять, пока не снимут
    блокировку (остановкой профиля или вручную)."""


class ProfileStartedError(UndetectableError):
    """Профиль уже открыт (вручную или другим процессом) — его браузер не наш."""


def start_profile(profile_id: str, start_pages: str | None = None,
                  reuse_started: bool = True) -> dict:
    """Запускает профиль и возвращает data с debug_port и websocket_link.

    start_pages — какие вкладки открыть при запуске (через запятую). None → берём
    START_PAGES (по умолчанию vk.ru), "" → не открывать ничего. Работает только для
    запуска через API; на ручное открытие профиля в программе не влияет.

    Если профиль уже запущен (частый случай — окно открыто вручную),
    Undetectable отдаёт ошибку 'Profile already started'. В этом случае
    берём точку подключения из /list, где для запущенного профиля уже
    лежат debug_port и websocket_link. reuse_started=False — не брать чужой
    открытый браузер, а ответить ProfileStartedError.
    """
    pages = START_PAGES if start_pages is None else start_pages
    params = {"start-pages": pages} if pages else None
    try:
        data = _get(f"/profile/start/{profile_id}", params=params).get("data", {})
    except UndetectableError as exc:
        low = str(exc).lower()
        if "is locked" in low or "profile is locked" in low:
            raise ProfileLockedError(str(exc)) from exc
        if "already started" not in low:
            raise
        if not reuse_started:
            raise ProfileStartedError(str(exc)) from exc
        data = get_profile(profile_id)

    if not data.get("debug_port") and not data.get("websocket_link"):
        raise UndetectableError(
            f"Профиль {profile_id} запущен, но в ответе нет debug_port/websocket_link: {data}"
        )
    return data


# Штатное закрытие браузера (см. close_browser): сколько ждём, пока он выйдет сам,
# и сколько — пока антик заметит выход процесса
CLOSE_WAIT = float(os.environ.get("UNDETECTABLE_CLOSE_WAIT", "8"))
SETTLE_WAIT = float(os.environ.get("UNDETECTABLE_SETTLE_WAIT", "10"))


def _ws_path(url) -> str:
    """«/devtools/browser/<uuid>» из адреса управления: хост бывает 127.0.0.1 и localhost."""
    m = re.search(r"/devtools/browser/[\w-]+", str(url or ""))
    return m.group(0) if m else ""


def _same_browser(port, want: str):
    """На порту браузер этого профиля? True — да; False — никого или уже другой
    (порт освободился и достался другому профилю); None — не ответил вовремя
    (занят закрытием — считаем, что ещё жив)."""
    try:
        r = requests.get(f"http://127.0.0.1:{port}/json/version", timeout=1)
        return _ws_path(r.json().get("webSocketDebuggerUrl")) == want
    except requests.ConnectionError:
        return False
    except (requests.RequestException, ValueError):
        return None


def _settled(profile_id: str, wait: float) -> bool:
    """Ждём до wait секунд, пока антик покажет профиль не запущенным (запись есть в
    /list: пустой или неполный список, пока антик грузится, — не ответ)."""
    deadline = time.monotonic() + wait
    while True:
        p = get_profile(profile_id)
        if p and str(p.get("status")).lower() != "started":
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(1)


# --- окна, которые открыли мы -----------------------------------------------------------
# Антик, бывает, падает посреди работы: окна браузера остаются, а он после запуска их своими
# не считает — ни в /list не покажет, ни по /profile/stop не закроет. Поэтому адрес
# управления каждого открытого нами окна храним в файле: так его узнаёт и закрывает
# любой процесс, и без антика.

def _open_dir() -> Path:
    explicit = os.environ.get("UNDETECTABLE_OPEN_DIR")
    if explicit:
        return Path(explicit)
    return Path(os.environ.get("VK_DB_PATH") or ROOT / "data" / "ads.db").parent / "antik-open"


def _open_file(profile_id) -> Path:
    return _open_dir() / (re.sub(r"[^\w-]", "_", str(profile_id)) + ".json")


def remember_browser(profile_id: str, start_data: dict, name: str = "") -> None:
    """Запомнить окно, которое только что открыли. Не бросает: это подстраховка."""
    ws = str((start_data or {}).get("websocket_link") or "")
    m = re.search(r":(\d+)/", ws)
    port = (start_data or {}).get("debug_port") or (m and m.group(1))
    if not port or not _ws_path(ws):
        return
    try:
        path = _open_file(profile_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"id": str(profile_id), "name": str(name or ""),
                                    "port": int(port), "ws": _ws_path(ws),
                                    "at": time.time()}, ensure_ascii=False), encoding="utf-8")
    except (OSError, ValueError) as exc:
        log.warning("окно профиля %s не записано: %s", profile_id, type(exc).__name__)


def _remembered(profile_id) -> dict:
    try:
        data = json.loads(_open_file(profile_id).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and data.get("port") and data.get("ws") else {}
    except (OSError, ValueError):
        return {}


def lost_browser(profile_id: str) -> bool:
    """Наше окно этого профиля ещё живо (спрашивают, когда антик его запущенным не
    считает: открыли бы второе окно того же профиля)."""
    entry = _remembered(profile_id)
    return bool(entry) and _same_browser(entry["port"], entry["ws"]) is not False


def open_browsers() -> list[dict]:
    """Открытые нами окна, которые ещё живы: {id, name, port, ws, at}. Закрытые забываем."""
    out = []
    try:
        files = sorted(_open_dir().glob("*.json"))
    except OSError:
        return out
    for path in files:
        entry = _remembered(path.stem)
        if entry and _same_browser(entry["port"], entry["ws"]) is not False:
            out.append(entry)
        elif entry and _remembered(path.stem) == entry:     # за это время не открыли заново
            try:
                path.unlink()
            except OSError:
                pass
    return out


def close_browser(profile_id: str, wait: float | None = None) -> bool:
    """Закрывает браузер профиля, как человек крестиком (CDP Browser.close). Так
    Chromium пишет в профиль нормальный выход, и при следующем открытии нет окна
    «Восстановить страницы? … didn't shut down correctly» (его вызывает /profile/stop:
    тот убивает процесс). True — команда дошла и браузер ушёл с порта; дальше ждём,
    пока антик заметит выход процесса (порт закрывается раньше, чем процесс допишет
    профиль). Закрываем, только если на порту именно браузер этого профиля: адрес
    управления совпал с тем, что антик даёт в /list, а если антик упал или окна уже не
    помнит — с тем, что записали при запуске (remember_browser). Не бросает."""
    try:
        try:
            info = get_profile(profile_id)
        except UndetectableTransportError:
            info = {}
        port, want = info.get("debug_port"), _ws_path(info.get("websocket_link"))
        ours = str(info.get("status")).lower() != "started" or not port or not want
        if ours:
            entry = _remembered(profile_id)
            port, want = entry.get("port"), entry.get("ws")
        if not port or not want or _same_browser(port, want) is not True:
            return False                    # не запущен, не знаем адреса или на порту чужой
        from websockets.sync.client import connect
        kw = {"open_timeout": 3, "close_timeout": 1, "max_size": None}
        try:
            conn = connect(f"ws://127.0.0.1:{port}{want}", proxy=None, **kw)   # мимо прокси системы
        except TypeError:                   # websockets < 15: параметра proxy нет, прокси и не берёт
            conn = connect(f"ws://127.0.0.1:{port}{want}", **kw)
        with conn:
            conn.send('{"id": 1, "method": "Browser.close"}')
            try:
                conn.recv(timeout=3)        # ответ или обрыв — браузер закрывается
            except Exception:
                pass
        deadline = time.monotonic() + (CLOSE_WAIT if wait is None else wait)
        while _same_browser(port, want) is not False:
            if time.monotonic() >= deadline:
                log.warning("профиль %s не закрылся штатно вовремя — закроет антик", profile_id)
                return False
            time.sleep(0.25)
        if ours:
            log.warning("профиль %s: антик потерял его окно — закрыто напрямую", profile_id)
        else:
            _settled(profile_id, SETTLE_WAIT)   # процесс дописывает профиль и выходит
        return True
    except Exception as exc:                # в том числе не установлен websockets
        log.warning("профиль %s не закрылся штатно: %s", profile_id, type(exc).__name__)
        return False


def stop_profile(profile_id: str) -> None:
    """Останавливает профиль. Сначала закрываем браузер штатно (без «Восстановить
    страницы?» при следующем открытии), затем всегда /profile/stop: антик проходит
    свою остановку. Если браузер уже вышел сам, а антик ответил ошибкой («не
    запущен»), — это не сбой, когда антик и правда видит профиль остановленным.
    Нет связи с антиком — ошибка, как раньше."""
    closed = close_browser(profile_id)
    try:
        _get(f"/profile/stop/{profile_id}")
    except UndetectableTransportError:
        raise
    except UndetectableError:
        if not closed or not _settled(profile_id, 5):
            raise


def unlock_profile(profile_id: str) -> None:
    """Снимает блокировку с ОБЛАЧНОГО профиля (красный замок в антике). stop гасит
    браузер, но облачную блокировку не снимает — без unlock профиль остаётся
    «занятым» и его нельзя открыть ни человеку, ни следующему запуску."""
    _get(f"/profile/unlock/{profile_id}")


# Сколько ждём, пока антик сам снимет замок: он держит его, пока пишет профиль в облако
LOCK_WAIT = float(os.environ.get("UNDETECTABLE_LOCK_WAIT", "45"))


def wait_unlocked(profile_id: str, wait: float | None = None) -> str:
    """Ждёт, пока профиль перестанет быть Locked; возвращает последний статус строчными
    («» — профиля в /list нет)."""
    deadline = time.monotonic() + (LOCK_WAIT if wait is None else wait)
    while True:
        status = str(get_profile(profile_id).get("status") or "").lower()
        if status != "locked" or time.monotonic() >= deadline:
            return status
        time.sleep(1)


def release_lock(profile_id: str, wait: float | None = None) -> bool:
    """После НАШЕЙ остановки профиля: даёт антику дописать его в облако и снимает замок,
    только если тот завис. Снять раньше нельзя: сервер отвергнет сохранение («The profile
    status must be Locked»), и в облаке останется старое состояние профиля.
    False — браузер ещё запущен, замок не трогали."""
    status = wait_unlocked(profile_id, wait)
    if status == "locked":
        log.warning("замок профиля %s не снялся сам — снимаю", profile_id)
        unlock_profile(profile_id)
    return status != "started"


def is_started(profile_id: str) -> bool:
    """Запущен ли сейчас браузер профиля (status == Started)."""
    try:
        return str(get_profile(profile_id).get("status")).lower() == "started"
    except Exception:
        return False


def started_profiles() -> list[dict]:
    """Профили с запущенным браузером (status == Started)."""
    return [p for p in list_profiles()
            if isinstance(p, dict) and str(p.get("status")).lower() == "started"]


def stop_profile_verified(profile_id: str, retries: int = 1) -> bool:
    """Останавливает профиль и проверяет по /list, что он больше не Started.
    Повторяет до `retries` раз. True — профиль точно остановлен (или его нет).

    Зачем: молчаливый сбой stop накапливает открытые браузеры на VPS
    («100% CPU»); здесь мы это ловим и сигналим вызывающему."""
    for _ in range(retries + 1):
        try:
            stop_profile(profile_id)
        except UndetectableError:
            pass
        if str(get_profile(profile_id).get("status")).lower() != "started":
            return True
    return False


def get_profile_info(profile_id: str, timeout: float | None = None) -> dict:
    """Полная инфа о профиле через /profile/getinfo/{id}.

    В отличие от /list, содержит proxy (строкой type://host:port:login:pass),
    useragent, os и т.д.
    """
    path = f"/profile/getinfo/{profile_id}"
    return (_get(path, timeout=timeout) if timeout else _get(path)).get("data", {})


def get_profile_proxy(profile_id: str) -> str | None:
    """Прокси профиля (готовая строка type://host:port:login:pass) или None."""
    return get_profile_info(profile_id).get("proxy") or None


def create_profile(config: dict | None = None) -> str:
    """Создаёт новый профиль и возвращает его ID.

    Все поля config опциональны. Полезные: name, os, browser, proxy, tags,
    folder, notes, timezone, geolocation, language. Без config создастся
    профиль с настройками по умолчанию.
    """
    data = _post("/profile/create", config or {}).get("data", {})
    profile_id = data.get("profile_id") or data.get("id")
    if not profile_id:
        raise UndetectableError(f"Профиль создан, но в ответе нет ID: {data}")
    return str(profile_id)


def update_profile(profile_id: str, config: dict) -> dict:
    """Меняет настройки существующего профиля (proxy, tags, и т.д.)."""
    return _post(f"/profile/update/{profile_id}", config).get("data", {})


def set_saved_password(profile_id: str, username: str, password: str,
                       website: str = "https://vk.ru/") -> dict:
    """Записывает сохранённый логин/пароль в профиль (поле `accounts`) — при РУЧНОМ
    открытии профиля браузер автозаполнит их. Нужно для передачи человеку, когда
    автоматический вход упёрся в капчу/2fa: человек открывает профиль, креды уже
    подставлены, остаётся пройти проверку и войти."""
    return update_profile(profile_id, {
        "accounts": [{"website": website, "username": username, "password": password}]
    })


def set_cookies(profile_id: str, cookies: list[dict]) -> dict:
    """Кладёт куки в СУЩЕСТВУЮЩИЙ профиль (для аккаунтов, чей профиль уже создан).
    При создании профиля куки передаются в create; этот вызов — чтобы применить
    их к уже готовому профилю без пересоздания."""
    return update_profile(profile_id, {"cookies": cookies})


def to_cloud(profile_ids: list[str], group: str | None = None) -> dict:
    """Переносит профили в облако (видны другим операторам).

    После переноса профиль появляется в общей облачной папке/группе.
    """
    body: dict = {"profiles": list(profile_ids)}
    if group:
        body["group"] = group
    return _post("/profile/tocloud", body).get("data", {})


def profile_finder(profiles, known_ids=()):
    """Функция поиска профиля по имени в готовом списке /list, терпимая к лишним
    пробелам и хвостовому дубль-индексу («Имя» ↔ «Имя 2»). Точное совпадение важнее.
    known_ids — id/cloud_id профилей, которые панель помнит за аккаунтами: из
    одноимённых (замена оставляет профиль из чужой папки) берём такой, а не первый."""
    exact, base = {}, {}
    known = {str(i) for i in known_ids if i}
    is_known = lambda p: bool(known & {str(p.get("id") or ""), str(p.get("cloud_id") or "")})  # noqa: E731
    for p in profiles or []:
        if not isinstance(p, dict):
            continue
        nm = str(p.get("name"))
        for index, key in ((exact, norm_name(nm)), (base, base_name(nm))):
            if key not in index or (is_known(p) and not is_known(index[key])):
                index[key] = p

    def find(name):
        return exact.get(norm_name(name)) or base.get(base_name(name))
    return find


# Проверка переноса в группу: сколько раз и с какой паузой перечитывать /list, пока
# профиль не покажется в новой группе (облако антика применяет перенос не мгновенно).
MOVE_VERIFY_TRIES = int(os.environ.get("UNDETECTABLE_MOVE_VERIFY_TRIES", "3"))
MOVE_VERIFY_PAUSE = float(os.environ.get("UNDETECTABLE_MOVE_VERIFY_PAUSE", "1.5"))


def move_to_group(names, group: str, reasons: dict | None = None,
                  unlocked: list | None = None, allow_unlock: bool = False,
                  texts: dict | None = None) -> list[str]:
    """Переносит профили (по именам) в облачную группу антика и ПРОВЕРЯЕТ результат.
    Возвращает имена, чей профиль в группе так и не оказался (или антик не ответил).
    reasons (если передан) заполняется причинами: 'antik' (антик не ответил),
    'started' (профиль открыт на этом сервере и не переехал), 'locked' (залочен, замок
    не сняли), 'error' (антик отклонил перенос), 'not_moved' (ответил «успешно», но
    профиль остался в старой папке), 'dups' (профилей с этим именем несколько — какой
    переносить, не угадываем). unlocked — имена, с которых сняли замок. texts — слова
    антика, которыми он отклонил перенос.

    * одноимённых профилей несколько: один уже в этой группе — переносить нечего (замена
      удалит именно его, см. sync_profiles._old_profiles); иначе не переносим ни один:
      первый попавшийся мог оказаться профилем другого сотрудника;

    * залоченный облачный профиль (status Locked: открыт у кого-то или неправильно
      закрыт) антик не переносит. allow_unlock=True (ТОЛЬКО ручное назначение папки
      оператором — он видит, у кого снят замок) — снимаем замок, как бот перед каждым
      входом, и только у профиля, найденного по ТОЧНОМУ имени: «похожее» имя могло бы
      снять замок с чужого профиля. Без allow_unlock — 'locked', замок не трогаем;
    * открытый ЗДЕСЬ (Started — вход бота) — замок не трогаем, перенос пробуем;

    * облачный профиль (есть cloud_id/cloud_group) — через /profile/update {group}:
      /profile/tocloud уже облачный профиль в другую группу НЕ переносит, хотя отвечает
      успехом (так профиль висел в старой папке «Рилликс» вместо выбранной);
    * локальный — /profile/tocloud с группой;
    * уже в нужной группе — не трогаем; профиля нет — не ошибка (применится при создании).
    Ответу «успешно» не верим: перечитываем /list, пока профиль не окажется в группе."""
    names = list(dict.fromkeys(names))               # без повторов: один перенос на имя
    why = reasons if reasons is not None else {}
    try:
        profiles = list_profiles()                   # один /list на пачку
    except Exception:
        for n in names:
            why[n] = "antik"
        return names                                 # антик не ответил — не перенесли
    find = profile_finder(profiles)
    exact = {norm_name(p.get("name")) for p in profiles if isinstance(p, dict)}
    same: dict[str, list] = {}
    for p in profiles:
        if isinstance(p, dict):
            same.setdefault(norm_name(p.get("name")), []).append(p)
    pending, failed, seen = {}, [], set()
    for n in names:
        twins = same.get(norm_name(n)) or []
        if len(twins) > 1:
            if not any(_folder_of(t) == group for t in twins):
                failed.append(n)
                why[n] = "dups"
            continue
        p = find(n)
        if not p or _folder_of(p) == group:
            continue
        pid = str(p.get("id"))
        if pid in seen:                              # два имени → один профиль: переносим раз
            continue
        seen.add(pid)
        status = str(p.get("status") or "").lower()
        if status == "locked":
            if not allow_unlock or norm_name(n) not in exact:
                failed.append(n)
                why[n] = "locked"
                continue
            try:
                unlock_profile(pid)
            except Exception:
                failed.append(n)
                why[n] = "locked"
                continue
            if unlocked is not None:
                unlocked.append(n)
        cloud = bool(p.get("cloud_id") or p.get("cloud_group"))
        err = None
        for attempt in range(3 if status == "locked" else 1):
            try:
                if cloud:
                    update_profile(pid, {"group": group})
                else:
                    to_cloud([pid], group=group)
                err = None
                break
            except Exception as exc:                 # замок снимается не мгновенно — ждём
                err = exc
                if "lock" not in str(exc).lower():
                    break
                time.sleep(1.5)
        if err is not None:
            failed.append(n)
            why[n] = "locked" if "lock" in str(err).lower() else ("started" if status == "started" else "error")
            if texts is not None:
                texts[n] = str(err)
            continue
        pending[n] = (pid, status)
    checked = False                                  # удалось ли хоть раз перечитать /list
    for _ in range(max(0, MOVE_VERIFY_TRIES)):
        if not pending:
            break
        if MOVE_VERIFY_PAUSE:
            time.sleep(MOVE_VERIFY_PAUSE)
        try:
            now = {str(p.get("id")): p for p in list_profiles() if isinstance(p, dict)}
        except Exception:
            continue
        checked = True
        pending = {n: v for n, v in pending.items() if _folder_of(now.get(v[0]) or {}) != group}
    for n, (pid, status) in pending.items():
        why[n] = ("antik" if not checked else "started" if status == "started" else "not_moved")
    return failed + sorted(pending)


def to_local(profile_ids: list[str]) -> dict:
    """Возвращает облачные профили в локальную среду."""
    return _post("/profile/tolocal", {"profiles": list(profile_ids)}).get("data", {})


def delete_profile(profile_id: str) -> None:
    """Удаляет профиль безвозвратно по его ID.

    Профиль может быть «залочен» (открыт или висит красный облачный замок) — тогда
    антик отвечает 'Profile is locked' и удаление падает. В этом случае гасим браузер
    и снимаем блокировку, затем повторяем удаление (несколько попыток, замок порой
    снимается не сразу). Так ручная/фоновая чистка не спотыкается на открытых профилях."""
    for attempt in range(3):
        try:
            _get(f"/profile/delete/{profile_id}")
            return
        except UndetectableError as exc:
            if "is locked" not in str(exc).lower() or attempt == 2:
                raise
        try:                                   # залочен — погасить браузер…
            stop_profile(profile_id)
        except Exception:
            pass
        try:                                   # …и снять облачный замок, потом повторить
            unlock_profile(profile_id)
        except Exception:
            pass
        time.sleep(2)


def delete_profile_by_name(name: str, confirm: bool = False) -> str:
    """Удаляет профиль по имени. Возвращает ID профиля (кандидата на удаление).

    Предохранители:
      * удаляет только при РОВНО одном совпадении имени (дубли → ошибка);
      * не удаляет запущенный (Started) профиль — сначала stop_profile();
      * без confirm=True ничего не удаляет, только показывает кандидата
        (печатает имя/ID/статус и возвращает ID — это «сухой прогон»).
    """
    matches = find_profiles_by_name(name)
    if not matches:
        raise UndetectableError(f"Профиль с именем '{name}' не найден — удалять нечего.")
    if len(matches) > 1:
        ids = ", ".join(str(p.get("id")) for p in matches)
        raise UndetectableError(
            f"Имя '{name}' не уникально ({len(matches)} профиля: {ids}). "
            f"Удали по ID через delete_profile(), чтобы не снести лишнее."
        )

    profile = matches[0]
    profile_id = str(profile.get("id"))
    status = str(profile.get("status"))

    if str(status).lower() == "started":
        raise UndetectableError(
            f"Профиль '{name}' ({profile_id}) запущен. "
            f"Сначала останови его: stop_profile('{profile_id}')."
        )

    if not confirm:
        print(
            f"[сухой прогон] Кандидат на удаление: name='{name}' id={profile_id} "
            f"status={status}. Передай confirm=True, чтобы удалить."
        )
        return profile_id

    delete_profile(profile_id)
    return profile_id


def cdp_endpoint(start_data: dict) -> str:
    """Точка подключения для Playwright connect_over_cdp.

    Предпочитаем http-эндпоинт по debug_port; если его нет — websocket_link.
    """
    debug_port = start_data.get("debug_port")
    if debug_port:
        return f"http://127.0.0.1:{debug_port}"
    return start_data["websocket_link"]
