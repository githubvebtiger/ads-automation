"""Живы ли аккаунты VK в папке антика: активен / в бане / разлогинен.

Открывает профиль, заходит на ленту, смотрит, куда привёл VK, и закрывает профиль.
Логин и пароль НЕ вводит, статусы в панели НЕ меняет: итог — список на экране и файл
data/vk_check.csv (открывается в Excel).

Не трогает профили, которые сейчас открыты или залочены (с ними кто-то работает), и
аккаунты, по которым идёт заявка, замена или вход.

Запуск на сервере:
    python ops\\check_vk.py "[Мисти] Дарси" --dry          # кого проверим, ничего не открывая
    python ops\\check_vk.py "[Мисти] Дарси" --limit 5      # проба
    python ops\\check_vk.py "[Мисти] Дарси"                # все папки, что начинаются так
    python ops\\check_vk.py --days 7 --dry                 # выданные через сайт за 7 дней
    python ops\\check_vk.py --days 7 --parallel 3          # по три профиля одновременно
    python ops\\check_vk.py --stop                        # остановить идущую, кто бы ни запустил

С сайта её запускает ИИ-агент (vk_check.py). Идёт всегда одна проверка на сервер.

Остановить — Ctrl+C: открытый профиль закроется, следующий запуск продолжит с места
остановки (проверенные за последние --hours часов пропускаются, по умолчанию 24).
"""

import argparse
import csv
import json
import os
import random
import re
import shutil
import signal
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import db             # noqa: E402
from profiles import manual_hold    # noqa: E402
from profiles import profile_slots  # noqa: E402
from core import redact         # noqa: E402
from core import undetectable   # noqa: E402
from vk import vk_check       # noqa: E402
from vk import vk_login       # noqa: E402

OUT = ROOT / "data" / "vk_check.csv"
FIELDS = ["проверен", "папка", "аккаунт", "итог", "подробности", "id профиля"]

ALIVE, BANNED, LOGGED_OUT = "активен", "в бане", "разлогинен"
PROXY, UNCLEAR, BUSY, ERROR = "прокси не работает", "не понял", "занят", "ошибка"
ANTIK_SAID = "антик: "                       # начало подробностей у отказа антика
DONE = (ALIVE, BANNED, LOGGED_OUT)          # ответ получен — повторно не проверяем

# По этим статусам бот вот-вот войдёт сам (или уже входит)
LOGIN_SOON = set(db.NEEDS_LOGIN_STATUSES) | {"requested", "fulfilled", "failed",
                                            "flood_control", "bad_proxy"}
MIN_FREE_GB = 5
MAX_ANTIK_FAILS = 3                         # подряд: антик завис — дальше ждать нечего
MAX_SAME_ERRORS = 5                         # один отказ антика подряд в разных папках — дело не в аккаунтах
MAX_SAME_IN_FOLDER = 15                     # …или столько подряд в одной папке
CDP_TIMEOUT_MS = 60_000
LATE_START = 60                             # столько ждём окно, если антик не ответил на запуск
REPLACING, LOGIN = "идёт замена", "ждёт входа бота"
MAX_PARALLEL = 3                            # больше — антик и сервер не вытянут рядом с ботом
_LOCK = threading.Lock()                    # файл итогов, счёт, бронь — общие для потоков
_STATE: dict = {}                           # ход этого запуска (vk_check.write_state); пусто — не пишем


def busy_reason(pid: str, name: str, cid: str = "") -> str:
    """Почему аккаунт сейчас нельзя открывать ('' — можно; нет в панели — тоже можно).
    Ищем по id и по имени (терпимо к пробелам и регистру): профиль в антике могли
    переименовать, а замена идёт по прежней записи."""
    ids, want = {str(i) for i in (pid, cid) if i}, undetectable.norm_name(name)
    why = ""
    with db.connect() as conn:
        rows = conn.execute("SELECT name, status, request, action, held_action, profile_id, "
                            "cloud_id FROM accounts WHERE COALESCE(status,'')<>'deleted'").fetchall()
    for r in map(dict, rows):
        if not (ids & {str(r["profile_id"] or ""), str(r["cloud_id"] or "")}
                or undetectable.norm_name(r["name"]) == want):
            continue
        st = (r["status"] or "").strip()
        if (r["action"] or "").strip():
            return REPLACING
        if (r["held_action"] or "").strip():
            why = why or "замена прервана"
        elif st in db.NEEDS_LOGIN_STATUSES:
            why = LOGIN
        elif (r["request"] or "").strip() == "requested":
            why = why or "открыта заявка"
        elif st in LOGIN_SOON or st.startswith("error"):
            why = why or "ждёт повтора входа"
    return why


def _nat(s: str) -> list:
    return [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", s or "")]


def pick(profiles, folder: str) -> list[dict]:
    """Профили папок, чьё название начинается с folder, по порядку."""
    want = undetectable.norm_name(folder)
    got = [p for p in profiles if isinstance(p, dict) and p.get("id")
           and undetectable.norm_name(undetectable._folder_of(p)).startswith(want)]
    return sorted(got, key=lambda p: (_nat(undetectable._folder_of(p)), _nat(p.get("name") or "")))


def issued_since(since_iso: str) -> list[dict]:
    """Аккаунты, выданные через сайт с since_iso (момент выдачи данных: по заявке или
    пачкой без заявки), кроме отменённых замен: {name, ids, folder} — id профиля и папка
    из панели, если аккаунт там есть."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT r.name AS name, a.profile_id AS pid, a.cloud_id AS cid, "
            "a.folder AS folder "
            "FROM replacements r LEFT JOIN accounts a ON a.name = r.name "
            "WHERE r.fulfilled_at IS NOT NULL AND r.fulfilled_at >= ? "
            "AND COALESCE(r.result, '') <> 'cancelled' "
            "ORDER BY r.fulfilled_at", (since_iso,)).fetchall()
    out: dict = {}
    for r in rows:
        w = out.setdefault(r["name"], {"name": r["name"], "ids": set(), "folder": r["folder"] or ""})
        w["ids"] |= {str(i) for i in (r["pid"], r["cid"]) if i}
    return list(out.values())


def pick_issued(profiles, wanted: list[dict], folder: str = "") -> tuple[list[dict], list[str], int]:
    """Профили антика для выданных аккаунтов. Панель знает id профиля — только он (нет его
    в антике — аккаунт в «нет в антике», чужие одноимённые не трогаем). Id нет — по имени,
    затем по имени без дубль-индекса («Имя (2)»); знаем папку аккаунта — только в ней.
    Имена в антике не уникальны: остальные одноимённые берём все и считаем их.
    Возвращает (профили по порядку, имена без профиля, сколько взято наугад по имени)."""
    profiles = [p for p in profiles if isinstance(p, dict) and p.get("id")]
    by_id = {}
    for p in profiles:
        for k in (p.get("id"), p.get("cloud_id")):
            if k:
                by_id[str(k)] = p
    by_name: dict = {}
    by_base: dict = {}
    for p in profiles:
        by_name.setdefault(undetectable.norm_name(p.get("name")), []).append(p)
        by_base.setdefault(undetectable.base_name(p.get("name")), []).append(p)
    got, missing, guessed, seen = [], [], 0, set()
    for w in wanted:
        if w["ids"]:
            hit = [by_id[i] for i in sorted(w["ids"]) if i in by_id][:1]
        else:
            own = undetectable.norm_name(w.get("folder"))

            def mine(ps):
                return [p for p in ps or () if not own
                        or undetectable.norm_name(undetectable._folder_of(p)) == own]
            hit = mine(by_name.get(undetectable.norm_name(w["name"]))) or \
                mine(by_base.get(undetectable.base_name(w["name"])))
            guessed += len(hit) > 1
        if not hit:
            missing.append(w["name"])
        for p in hit:
            if str(p["id"]) not in seen:
                seen.add(str(p["id"]))
                got.append(p)
    if folder:
        want = undetectable.norm_name(folder)
        got = [p for p in got if undetectable.norm_name(undetectable._folder_of(p)).startswith(want)]
    got.sort(key=lambda p: (_nat(undetectable._folder_of(p)), _nat(p.get("name") or "")))
    return got, missing, guessed


def failed_before(path: Path, since: datetime) -> set[str]:
    """id профилей с ошибкой не раньше since: при повторе их — в конец, иначе после
    остановки на одинаковых ошибках прогон каждый раз упирался бы в них же."""
    out = set()
    if path.exists():
        with path.open(encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f, delimiter=";"):
                try:
                    at = datetime.fromisoformat(r.get(FIELDS[0]) or "")
                except ValueError:
                    continue
                if at >= since and r.get("итог") == ERROR:
                    out.add(r.get("id профиля") or "")
    return out


def checked_before(path: Path, since: datetime) -> set[str]:
    """id профилей, по которым ответ уже получен не раньше since."""
    out = set()
    if path.exists():
        with path.open(encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f, delimiter=";"):
                try:
                    at = datetime.fromisoformat(r.get(FIELDS[0]) or "")
                except ValueError:
                    continue
                if at >= since and r.get("итог") in DONE:
                    out.add(r.get("id профиля") or "")
    return out


def save(path: Path, row: dict) -> None:
    """Дописываем сразу: оборвётся — сделанное не пропадёт."""
    path.parent.mkdir(parents=True, exist_ok=True)
    while True:
        new = not path.exists()
        try:
            with path.open("a", encoding="utf-8-sig" if new else "utf-8", newline="") as f:
                w = csv.DictWriter(f, FIELDS, delimiter=";")
                if new:
                    w.writeheader()
                w.writerow(row)
            return
        except PermissionError:              # файл открыт в Excel
            print(f"  ⚠ Закройте файл {path} — жду, чтобы дописать.", flush=True)
            time.sleep(10)


def _blocked_by_vk_id(page) -> bool:
    """VK ID сам пишет, что страница заблокирована. Текстом судим только на его экранах:
    на самом сайте те же слова бывают в чужих постах (см. vk_login._on_blocked_page)."""
    if vk_login._url_parts(page)[0] not in vk_login._ID_HOSTS:
        return False
    text = vk_login._body_text(page).lower()
    return any(m in text for m in vk_login.BLOCKED_MARKERS)


def look(context, page) -> tuple[str, str]:
    """Открываем ленту и смотрим, что ответил VK: (итог, подробности)."""
    try:
        vk_login._goto_home(page, vk_login.VK_FEED_URL)
    except Exception as exc:
        text = str(exc)
        code = re.search(r"ERR_[A-Z_]+", text)
        what = code.group(0) if code else exc.__class__.__name__
        dead = any(x in what for x in ("PROXY", "TUNNEL", "SOCKS"))
        return (PROXY if dead else UNCLEAR), "лента не открылась: " + what
    # пауза нужна: увод на блокировку VK делает через пару секунд после открытия ленты,
    # без неё забаненный успевал «устояться» на ленте и считался живым
    vk_login._pause(page, 1500, 2500)
    verdict = vk_login._settle_on_feed(page, context)
    if verdict in ("unclear", "bounced"):
        # Медленный прокси или переход через VK ID, который ещё не закончился: живой аккаунт
        # доедет до ленты, а у забаненного VK ID допишет, что страница заблокирована.
        vk_login._pause(page, 4000, 5000)
        verdict = vk_login._settle_on_feed(page, context)
    if verdict == "feed":
        return ALIVE, ""
    if verdict == "blocked" or _blocked_by_vk_id(page):
        # текст самой страницы блокировки: там бывает, навсегда это или до какого числа
        vk_login._pause(page, 1500, 2500)
        return BANNED, " ".join(vk_login._body_text(page).split())[:200]
    if verdict == "bounced":
        return LOGGED_OUT, "VK показал форму входа"
    if vk_login._has_captcha(page):
        return UNCLEAR, "капча"
    host, path = vk_login._url_parts(page)
    return UNCLEAR, f"страница {host}{path}"


class LeftOpen(Exception):
    """Профиль, который мы открыли, не удалось закрыть."""


def close(pid: str, name: str, sure: bool, cid: str = "") -> None:
    """Закрывает профиль, который открыли мы. sure=False — ответа на запуск не дождались:
    браузер может подняться позже, поэтому ждём его до LATE_START секунд."""
    if bot_took(pid, name, cid):
        return                              # бот сам гасит окно перед входом и заменой
    try:
        if not sure:
            for _ in range(LATE_START // 5):
                if undetectable.is_started(pid):
                    break
                time.sleep(5)
        closed = undetectable.stop_profile_verified(pid)
    except undetectable.UndetectableError:
        closed = False
    if not closed:
        raise LeftOpen(name)
    try:
        undetectable.release_lock(pid)      # наш же замок: дать сохраниться, зависший снять
    except undetectable.UndetectableError:
        print(f"  ⚠ {name}: не снялся замок — если профиль не открывается, снимите его в антике")


def bot_took(pid: str, name: str, cid: str = "") -> bool:
    """Пока смотрели, аккаунт встал в очередь на замену или вход: окно теперь бота."""
    for _ in range(3):
        try:
            return busy_reason(pid, name, cid) in (REPLACING, LOGIN)
        except Exception:                   # база занята — спросим ещё раз
            time.sleep(1)
    return False


def check(profile: dict, inspect=None, hold_min: int = 15) -> tuple[str, str]:
    """Открывает профиль, смотрит ленту, закрывает. Чужое окно не трогает.
    inspect(context, page) — что делать в открытом окне вместо look (правка профиля,
    см. ops/vk_edit.py); hold_min — на сколько минут бронь от метёлки бота."""
    from playwright.sync_api import sync_playwright
    pid, name = str(profile["id"]), profile.get("name") or ""
    if undetectable.norm_name(name) in {undetectable.norm_name(n) for n in manual_hold.held()}:
        return BUSY, "занят вручную"
    if str(undetectable.get_profile(pid).get("status")).lower() in ("started", "locked") \
            or undetectable.lost_browser(pid):
        return BUSY, "профиль открыт или залочен"
    with _LOCK:                             # бронь — один файл на все потоки
        manual_hold.hold(name, hold_min)    # метёлка бота не закроет профиль посреди проверки
    ours, sure = True, False                # до запроса: прервут на запуске — закроем
    try:
        try:
            # не undetectable.start_profile: та к уже открытому окну подключается
            data = undetectable._get(f"/profile/start/{pid}").get("data", {})
            sure = True
            undetectable.remember_browser(pid, data, name)
        except undetectable.UndetectableTransportError as exc:
            ours = not exc.not_sent         # запрос ушёл — профиль мог и открыться
            raise
        except undetectable.UndetectableError as exc:
            ours, low = False, str(exc).lower()
            if "already started" in low or "locked" in low:
                return BUSY, "профиль открыт или залочен"
            raise
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(undetectable.cdp_endpoint(data),
                                                  timeout=CDP_TIMEOUT_MS)
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            page = context.pages[0] if context.pages else context.new_page()
            return (inspect or look)(context, page)
    finally:
        stopping = isinstance(sys.exc_info()[1], KeyboardInterrupt)
        # второй Ctrl+C не должен оборвать закрытие (сигналы — только у главного потока;
        # в параллельной проверке Ctrl+C ловит он и ждёт, пока потоки закроют профили)
        main = threading.current_thread() is threading.main_thread()
        old = signal.signal(signal.SIGINT, signal.SIG_IGN) if main else None
        try:
            if ours:
                close(pid, name, sure, str(profile.get("cloud_id") or ""))
        except LeftOpen:
            if not stopping:                # иначе сбой закрытия подменил бы Ctrl+C
                raise
            print(f"  ⚠ {name}: профиль не закрылся — закройте его в антике")
        finally:
            with _LOCK:
                manual_hold.release(name)
            if main:
                signal.signal(signal.SIGINT, old)


_IDS = re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{8,}\b", re.I)    # id профилей — для сравнения


def antik_reason(exc: Exception) -> str:
    """Короткий текст отказа антика для файла итогов: без адресов, путей и секретов.
    UndetectableError несёт «… на /путь: {ответ}» — берём из ответа само сообщение."""
    text = str(exc)
    m = re.search(r" на /\S*: (\{.*\})\s*$", text, re.S)
    if m:
        import ast
        try:
            payload = ast.literal_eval(m.group(1))
        except (ValueError, SyntaxError):
            payload = None
        got = []
        if isinstance(payload, dict):
            data = payload.get("data")
            got = [v for v in (data.get("error"), data.get("message")) if v] \
                if isinstance(data, dict) else ([data] if isinstance(data, str) and data else [])
            got += [v for v in (payload.get("error"), payload.get("message")) if v]
        # без сообщения ответ целиком не пишем: в нём бывают прокси и прочие поля профиля
        text = str(got[0]) if got else "отказал без объяснения"
    text = re.sub(r"\{.*\}", "[ответ антика]", " ".join(text.split()))
    text = redact.clean(text)
    return text[:160] + ("…" if len(text) > 160 else "")


def _one(p: dict, check_one) -> tuple[str, str, str, bool]:
    """Один профиль: (итог, подробности, почему пропущен, сбой антика?)."""
    name = p.get("name") or ""
    why = ""
    try:
        # за часы прогона могло измениться
        why = busy_reason(str(p["id"]), name, p.get("cloud_id") or "")
        verdict, detail = (BUSY, why) if why else check_one(p)
        return verdict, detail, why, False
    except LeftOpen:
        return ERROR, "профиль не закрылся — закройте его в антике", why, True
    except undetectable.UndetectableTransportError:
        return ERROR, "антик не ответил", why, True
    except undetectable.UndetectableError as exc:
        return ERROR, ANTIK_SAID + (antik_reason(exc) or "отказал без объяснения"), why, False
    except Exception as exc:
        return ERROR, exc.__class__.__name__, why, False


def _halt(text: str, why: str) -> None:
    """Останавливаемся сами: человеку — на экран, сайту — в ход проверки."""
    print(text, flush=True)
    if _STATE:
        _STATE["stopped"] = why


def _stop_asked() -> bool:
    if not vk_check.stop_asked():
        return False
    _halt("⛔ Попросили остановить — новых профилей не беру.", "остановлена")
    return True


def _place(stop: threading.Event | None = None, who=None):
    """Ждёт место в общем счёте открытых профилей (profile_slots); входы и правки идут
    раньше проверки. None — ждать больше незачем: останавливают."""
    slots, said = profile_slots.Slots(profile_slots.CHECK), False
    while not (stop and stop.is_set()):
        place = slots.take(claim=False, who=who)
        if place:
            return place
        with _LOCK:
            if not (stop and stop.is_set()) and _stop_asked():
                if stop:
                    stop.set()
                return None
        if not said:
            said = True
            print("  жду: открыто максимум профилей (входы или правки)…", flush=True)
        time.sleep(1)
    return None


def _record(i: int, total: int, p: dict, verdict: str, detail: str, res: dict, out: Path) -> None:
    name, folder = p.get("name") or "", undetectable._folder_of(p)
    with _LOCK:
        res.setdefault(verdict, []).append(name)
        save(out, dict(zip(FIELDS, [datetime.now().isoformat(timespec="seconds"), folder,
                                    name, verdict, detail, p["id"]])))
        print(f"[{i}/{total}] {folder} | {name} | {verdict}"
              + (f" ({detail})" if detail and verdict != BANNED else ""), flush=True)
        if _STATE:
            _STATE.update(done=sum(map(len, res.values())),
                          counts={k: len(v) for k, v in res.items()}, at=vk_check.now())
            vk_check.write_state(_STATE)


def _disk_low() -> bool:
    if shutil.disk_usage(ROOT).free < MIN_FREE_GB * 2 ** 30:
        _halt(f"⛔ На диске меньше {MIN_FREE_GB} ГБ — останавливаюсь.",
              f"на диске сервера меньше {MIN_FREE_GB} ГБ")
        return True
    return False


def _antik_hangs(fails: int) -> bool:
    if fails >= MAX_ANTIK_FAILS:
        _halt(f"⛔ Антик не ответил {fails} раза подряд — останавливаюсь. "
              "Проверьте его и запустите снова: продолжу с места остановки.",
              f"антик не ответил {fails} раза подряд")
        return True
    return False


def _same_error(streak: dict, verdict: str, detail: str, folder: str = "") -> bool:
    """Считает один и тот же отказ антика подряд (id профилей в тексте не в счёт). True —
    пора остановиться: так сбоит антик, а не аккаунт, дальше будет то же самое. Подряд
    в одной папке бывает и у пачки битых профилей — там терпим дольше. Ошибки без текста
    антика (сбой страницы, прокси) не считаем; «антик не ответил» считает _antik_hangs."""
    key = _IDS.sub("#", detail) if verdict == ERROR and detail.startswith(ANTIK_SAID) else ""
    if key and key == streak.get("key"):
        streak["n"] += 1
        streak["folders"].add(folder)
    else:
        streak.update(n=1 if key else 0, key=key, folders={folder})
    if (streak["n"] >= MAX_SAME_ERRORS and len(streak["folders"]) > 1) \
            or streak["n"] >= MAX_SAME_IN_FOLDER:
        _halt(f"⛔ {streak['n']} раз подряд один и тот же отказ ({detail}) — останавливаюсь: "
              "похоже, дело не в аккаунтах. Проверьте антик и запустите снова: продолжу "
              "с места остановки, профили с ошибкой пойдут в конце.",
              f"{streak['n']} раз подряд один и тот же отказ ({detail})")
        return True
    return False


def run(todo, res: dict, out: Path = OUT, check_one=check, sleep=time.sleep,
        pause: float = 1, parallel: int = 1) -> None:
    """Проверяет профили, складывая в res {итог: [имена]} (res — снаружи, чтобы итог был
    виден и после Ctrl+C). parallel — сколько профилей открыто одновременно."""
    if parallel > 1:
        return _run_parallel(todo, res, out, check_one, sleep, pause, min(parallel, MAX_PARALLEL))
    fails, streak = 0, {"n": 0}
    for i, p in enumerate(todo, 1):
        if _disk_low() or _stop_asked():
            break
        place = _place(who=p)
        if not place:
            break
        try:
            verdict, detail, why, antik = _one(p, check_one)
        finally:
            place.release()
        fails = fails + 1 if antik else 0
        _record(i, len(todo), p, verdict, detail, res, out)
        if _antik_hangs(fails) or _same_error(streak, verdict, detail, undetectable._folder_of(p)):
            break
        if not why and i < len(todo):
            sleep(pause * random.uniform(0.7, 1.3))


def _run_parallel(todo, res, out, check_one, sleep, pause, n: int) -> None:
    """Несколько профилей сразу. Ctrl+C: новых не берём, открытые закрываются как обычно
    (Ctrl+C приходит только главному потоку, проверки в потоках доходят до конца)."""
    import queue
    with db.connect():                      # схему базы — один раз здесь, а не наперегонки в потоках
        pass
    jobs: queue.Queue = queue.Queue()
    for item in enumerate(todo, 1):
        jobs.put(item)
    stop = threading.Event()
    state, streak = {"fails": 0}, {"n": 0}

    def worker():
        while not stop.is_set() and not jobs.empty():
            place = _place(stop)
            if not place:
                return
            try:
                with _LOCK:
                    low = not stop.is_set() and (_disk_low() or _stop_asked())
                if low:
                    stop.set()
                if stop.is_set():
                    return
                try:
                    i, p = jobs.get_nowait()
                except queue.Empty:
                    return
                place.mark(p)
                verdict, detail, why, antik = _one(p, check_one)
            finally:
                place.release()
            _record(i, len(todo), p, verdict, detail, res, out)
            with _LOCK:
                state["fails"] = state["fails"] + 1 if antik else 0
                same = not stop.is_set() and _same_error(streak, verdict, detail,
                                                         undetectable._folder_of(p))
                if not stop.is_set() and (_antik_hangs(state["fails"]) or same):
                    stop.set()
            if not why and not stop.is_set():
                sleep(pause * random.uniform(0.7, 1.3))

    threads = [threading.Thread(target=worker, daemon=True, name=f"check-{k}") for k in range(n)]
    try:
        for k, t in enumerate(threads):
            t.start()
            if k < n - 1:
                sleep(3)                    # вразнобой: антику легче, чем три запуска разом
        while any(t.is_alive() for t in threads):
            for t in threads:
                t.join(0.5)
    except KeyboardInterrupt:
        stop.set()
        print("\nОстанавливаюсь: жду, пока закроются открытые сейчас профили…", flush=True)
        # повторный Ctrl+C не должен бросить потоки посреди закрытия профилей
        old = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            for t in threads:
                t.join()
        finally:
            signal.signal(signal.SIGINT, old)
        raise


def _take_lock():
    """Проверка на сервере одна. Замок на миг берёт и сайт, когда смотрит, идёт ли она."""
    lock = vk_check.run_lock()
    for _ in range(30):
        if lock.acquire():
            return lock
        time.sleep(0.1)
    sys.exit("Проверка уже идёт. Остановить: python ops\\check_vk.py --stop")


def main() -> None:
    ap = argparse.ArgumentParser(description="Проверка аккаунтов VK в папках антика")
    ap.add_argument("folder", nargs="?", default="", help="начало названия папки")
    ap.add_argument("--days", type=float, default=0,
                    help="выданные через сайт за столько дней, по заявкам и пачкой "
                         "(с папкой — только в ней)")
    ap.add_argument("--limit", type=int, default=0, help="сколько проверить (0 — все)")
    ap.add_argument("--hours", type=float, default=24, help="не повторять проверенных за столько часов")
    ap.add_argument("--dry", action="store_true", help="только показать, кого проверим")
    ap.add_argument("--parallel", type=int, default=1,
                    help=f"сколько профилей проверять одновременно (до {MAX_PARALLEL})")
    ap.add_argument("--stop", action="store_true", help="остановить идущую проверку")
    ap.add_argument("--job", action="store_true", help=argparse.SUPPRESS)   # запуск с сайта
    a = ap.parse_args()
    a.parallel = min(a.parallel, profile_slots.limit())     # больше общего предела не откроет
    if a.stop:
        if not vk_check.running():
            sys.exit("Проверка сейчас не идёт.")
        vk_check.ask_stop()
        print("Останавливаю: открытые профили закроются, новых не возьмёт.")
        return
    lock = None if a.dry else _take_lock()
    try:
        _main(a)
    finally:
        if lock:
            lock.release()


def _main(a) -> None:
    job = json.loads(sys.stdin.buffer.read() or b"{}") if a.job else {}
    if not job and not undetectable.norm_name(a.folder) and a.days <= 0:
        sys.exit("Укажите папку или --days.")
    profiles = undetectable.list_profiles()
    if job:
        ids = {str(i) for i in job.get("ids") or ()}
        found = [p for p in pick(profiles, "") if str(p["id"]) in ids]
        if not found:
            sys.exit("этих профилей в антике уже нет")
    elif a.days > 0:
        since = datetime.now(timezone.utc) - timedelta(days=a.days)
        wanted = issued_since(since.isoformat(timespec="seconds"))
        found, missing, guessed = pick_issued(profiles, wanted, a.folder)
        print(f"Выдано через сайт за {a.days:g} дн. (по заявкам и пачкой): {len(wanted)} аккаунтов, "
              f"нашёл в антике профилей: {len(found)}")
        if guessed:
            print(f"  у {guessed} аккаунтов в антике несколько одноимённых профилей — проверю все")
        if missing:
            print(f"  нет в антике ({len(missing)}): " + ", ".join(missing[:20])
                  + (" …" if len(missing) > 20 else ""))
        if not found:
            sys.exit("Проверять нечего.")
    else:
        found = pick(profiles, a.folder)
        if not found:
            sys.exit(f"Папок, которые начинаются с «{a.folder}», в антике не нашёл.")
    since = datetime.now() - timedelta(hours=a.hours)
    before, failed = checked_before(OUT, since), failed_before(OUT, since)
    todo = [p for p in found if str(p["id"]) not in before]
    todo.sort(key=lambda p: str(p["id"]) in failed)     # сначала непроверенные, ошибки — в конце
    folders: dict = {}
    for p in found:
        folders[undetectable._folder_of(p)] = folders.get(undetectable._folder_of(p), 0) + 1
    for f, n in folders.items():
        print(f"{n:4}  {f}")
    print(f"Профилей: {len(found)}, уже проверены: {len(found) - len(todo)}, осталось: {len(todo)}")
    if (again := sum(str(p["id"]) in failed for p in todo)):
        print(f"  из них с ошибкой в прошлый раз: {again} — пойдут последними")
    if a.limit > 0:
        todo = todo[:a.limit]
    if a.dry:
        return
    t0, res = time.monotonic(), {}
    if not job:
        vk_check.clear_stop()               # осталась от прошлой; свою сайт убрал до запуска
    _STATE.clear()
    _STATE.update(begun=True, run=job.get("run") or "", by=job.get("by") or "console",
                  what=job.get("what") or a.folder or f"выданные за {a.days:g} дн.",
                  parallel=max(1, min(a.parallel, MAX_PARALLEL)), total=len(todo), done=0,
                  counts={}, started_at=vk_check.now())
    vk_check.write_state(_STATE)
    crashed = True
    try:
        run(todo, res, out=OUT, parallel=max(1, min(a.parallel, MAX_PARALLEL)))
        crashed = False
    except KeyboardInterrupt:
        crashed = False
        _STATE["stopped"] = "остановлена"
        print("\nОстановлено. Запустите снова — продолжу с места остановки.")
    finally:
        if crashed:
            _STATE["stopped"] = "сбой скрипта проверки"
        vk_check.write_state({**_STATE, "finished_at": vk_check.now()})
        _STATE.clear()
        vk_check.clear_stop()
    n = sum(map(len, res.values()))
    if n:
        print(f"\nПроверено {n} за {(time.monotonic() - t0) / 60:.0f} мин:")
        for k in sorted(res, key=lambda k: -len(res[k])):
            print(f"  {k}: {len(res[k])}")
        for k in (BANNED, LOGGED_OUT):
            if res.get(k):
                print(f"\n{k}:\n  " + "\n  ".join(res[k]))
    print(f"\nПолный список: {OUT}")


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    main()
