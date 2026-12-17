"""Фоновый воркер конвейера замен.

Две операции (вызываются планировщиком с разной частотой):
  * recreate_pending — выполнить очередь action (create/delete/replace): часто,
    ограничений по частоте нет (это не вход в VK).
  * login_next — залогинить ОДИН профиль, ожидающий входа: редко, с интервалом
    планировщика (rate-limit VK). На успехе формирует уведомление заявителю.

Ядро не зависит от Telegram/Playwright: `login_fn` инъектируется, уведомление
возвращается как данные (caller отправляет его сам). sync_profiles импортируется
лениво (тянет Playwright) — чтобы login_next тестировался без тяжёлых зависимостей.
"""

import json
import os
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import db
import undetectable

LOGIN_SUCCESS = ("logged_in", "already_logged_in")

# Авто-ретрай: до скольких попыток входа и через сколько минут повторять по статусу.
# captcha/needs_2fa НЕ ретраим (нужно действие человека).
MAX_LOGIN_ATTEMPTS = int(os.environ.get("VK_MAX_LOGIN_ATTEMPTS", "4"))
RETRY_COOLDOWN_MIN = {
    # 50, а не 25: окно лимита у VK само по себе ~20-25 минут, и повтор ровно на
    # его границе попадал внутрь ещё живого окна — то есть не проходил, а продлевал
    # лимит. Три таких повтора сгорали впустую (наблюдали 16.09: пять аккаунтов
    # исчерпали попытки и намертво зависли в 'ждёт').
    "flood_control": int(os.environ.get("VK_FLOOD_COOLDOWN_MIN", "50")),
    "failed": int(os.environ.get("VK_FAILED_COOLDOWN_MIN", "10")),
    # bad_proxy ретраим с бОльшим кулдауном (вдруг прокси починили/проснулся);
    # no_account НЕ ретраим — там нужны новые креды (через fulfill→replace).
    "bad_proxy": int(os.environ.get("VK_BAD_PROXY_COOLDOWN_MIN", "30")),
}

# Сообщения заявителю по итогу входа. flood намеренно НЕ уведомляем — это не финал
# (аккаунт ждёт повторной попытки), чтобы не слать лишний шум.
NOTIFY_MESSAGES = {
    "logged_in": "✅ Замена готова: профиль {name} залогинен.",
    "already_logged_in": "✅ Замена готова: профиль {name} залогинен.",
    "captcha": "🧩 Профиль {name}: VK показал капчу и решить её не удалось — нужна ручная проверка.",
    "needs_2fa": "📲 Профиль {name}: VK просит код из SMS — нужна ручная проверка.",
    "no_account": "🚫 Профиль {name}: VK не нашёл аккаунт (ушёл на регистрацию) — проверьте логин/пароль.",
    # profile_locked заявителю НЕ шлём — это операционная блокировка, чинит админ
    # (см. пинг админам в bot._job_login). Политика: сотруднику только «взято»/«готово».
    "wrong_password": "🔑 Профиль {name}: неверный пароль — проверьте креды.",
    "bad_proxy": "🔌 Профиль {name}: прокси не отвечает — замените прокси.",
    "failed": "❌ Профиль {name}: войти не удалось.",
}


def recreate_pending(conn, **kw):
    """Выполнить очередь действий (create/delete/replace). Возвращает список результатов."""
    import sync_profiles
    return sync_profiles.process_actions(conn, apply=True, **kw)


# Доля осколков, выше которой ответ /list считаем подозрительным (вероятно, неполным):
# фоновая сверка тогда никого осколком не метит — лучше пропустить осколок, чем принять
# живые аккаунты за удалённые.
ORPHAN_SUSPICIOUS_FRACTION = float(os.environ.get("VK_ORPHAN_SUSPICIOUS_FRACTION", "0.25"))

# Последний список осколков фоновой сверки (JSON в settings, пишет bot._orphan_scan).
ORPHAN_SETTING_KEY = "orphan_names"

# Таймаут /list для проверок при выдаче, загрузке куков и сверке дублей: зависший антик
# не должен держать выдающего полторы минуты (общий таймаут — 90с), но и большой облачный
# /list должен успеть прийти — им же проверяется «нет профиля и нет прокси» при выдаче.
ANTIK_CHECK_TIMEOUT = float(os.environ.get("VK_ANTIK_CHECK_TIMEOUT", "30"))


class AntikSnapshot:
    """Живой /list антика: есть ли у строки базы профиль.

    confirmed — осколки, отмеченные прошлой фоновой сверкой. Для решений «логин
    свободен» нужны ДВА наблюдения: профиля нет в текущем /list И его уже отметила
    сверка (у которой своя защита от неполного /list). Один кривой ответ антика
    защиту от дублей не снимет. confirmed=None — без этого подтверждения (так
    работает сама сверка). ok=False — антик недоступен или пуст: никто не осколок,
    работаем по базе, как раньше."""

    def __init__(self, profiles, confirmed=None):
        from undetectable import norm_name, base_name
        self._norm, self._base = norm_name, base_name
        self.profiles = profiles                       # None — антик недоступен
        self.confirmed = None if confirmed is None else set(confirmed)
        self._ids, self._names, self._bases = set(), set(), set()
        for p in profiles or []:
            if not isinstance(p, dict):
                continue
            for key in ("id", "cloud_id"):
                v = p.get(key)
                if v:
                    self._ids.add(str(v))
            nm = p.get("name")
            if nm:
                self._names.add(norm_name(nm))
                self._bases.add(base_name(nm))
        self.ok = bool(self._ids or self._names)

    def is_orphan(self, row) -> bool:
        """Профиль строки удалён в антике. Строку передаёт вызывающий — лучше прочитанную
        под блокировкой записи: тогда строка, которую как раз пересоздают (висит action),
        осколком не посчитается. Сам /list снят чуть раньше (до блокировки): если осколок
        досоздадут ровно в эти доли секунды, он ещё будет считаться осколком — окно
        крошечное, и нужно совпадение с подтверждённым сверкой списком. Сверка терпимая,
        как resolve_profile_id: по id, cloud_id, точному и базовому имени."""
        if not self.ok:
            return False
        nm = row.get("name") or ""
        if self.confirmed is not None and nm not in self.confirmed:
            return False                        # сверка его не подтверждала — не рискуем
        pid = str(row.get("profile_id") or "")
        cid = str(row.get("cloud_id") or "")
        if not pid and not cid:
            return False                        # профиль ещё не создавали — это не осколок
        if (row.get("action") or row.get("held_action") or "").strip():
            return False                        # в очереди на create/replace/delete — в процессе
        if db.is_removed(row):
            return False                        # уже снят с учёта — удалённый, а не осколок
        if (pid and pid in self._ids) or (cid and cid in self._ids):
            return False
        return not (self._norm(nm) in self._names or self._base(nm) in self._bases)


def antik_snapshot(timeout: float = ANTIK_CHECK_TIMEOUT) -> AntikSnapshot:
    """Снимок антика для решений при выдаче кредов, загрузке куков, импорте и сверке
    дублей: живой /list (короткий таймаут) + осколки, подтверждённые прошлой фоновой
    сверкой. Антик недоступен — snapshot.ok=False. Сеть — вызывать ДО транзакции."""
    try:
        import undetectable
        profiles = undetectable.list_profiles(timeout=timeout)
    except Exception:
        profiles = None
    with db.connect() as conn:
        try:
            confirmed = json.loads(db.get_setting(conn, ORPHAN_SETTING_KEY, "[]") or "[]")
        except ValueError:
            confirmed = []
    return AntikSnapshot(profiles, confirmed=confirmed if isinstance(confirmed, list) else [])


# Папку, назначенную в панели недавно, сверка не трогает: антик мог ещё не отдать её в /list.
FOLDER_SYNC_GRACE_MIN = int(os.environ.get("VK_FOLDER_SYNC_GRACE_MIN", "10"))


def sync_folders(conn, accounts, profiles, now: str | None = None) -> list[tuple]:
    """Папка в панели ← папка живого профиля в антике. Профили перекладывают и папки
    переименовывают прямо в антике, а в базе оставалось старое название: панель
    показывала «в антике пока …», группировала аккаунты по старым папкам. Правда — в
    антике: назначение из панели переносит профиль сразу (undetectable.move_to_group).

    Не трогаем: снятые с учёта, строки с действием в очереди (их пересоздают), профили
    без папки, папки, назначенные в панели за последние FOLDER_SYNC_GRACE_MIN минут, и
    выбор, чей перенос в антике не прошёл (db.FOLDER_UNMOVED) — его не теряем.
    Профиль ищем как панель — по ТОЧНОМУ имени (без «похожих»: иначе 12.3.5 без своего
    профиля получил бы папку 12.3.1), затем по id/cloud_id. Возвращает [(имя, было, стало)]."""
    exact = {undetectable.norm_name(p.get("name")): p for p in profiles or [] if isinstance(p, dict)}
    twins = Counter(undetectable.norm_name(p.get("name")) for p in profiles or [] if isinstance(p, dict))
    by_id = {str(p.get("id")): p for p in profiles or [] if isinstance(p, dict)}
    by_cloud = {str(p.get("cloud_id")): p for p in profiles or []
                if isinstance(p, dict) and p.get("cloud_id")}
    now = now or db._now()
    try:
        cut = (datetime.fromisoformat(now)
               - timedelta(minutes=FOLDER_SYNC_GRACE_MIN)).isoformat(timespec="seconds")
    except ValueError:
        cut = now
    last = db.last_folder_events(conn)
    changed = []
    for a in accounts:
        name = a.get("name") or ""
        if not name or db.is_removed(a) or (a.get("action") or "").strip():
            continue
        mine = (by_id.get(str(a.get("profile_id") or ""))
                or by_cloud.get(str(a.get("cloud_id") or "")))
        if twins[undetectable.norm_name(name)] > 1:
            # одноимённые профили в антике: папку берём только у своего (по id), иначе
            # записали бы чужую — а по папке из панели замена решает, какой удалять
            if not mine or undetectable.norm_name(mine.get("name")) != undetectable.norm_name(name):
                continue
            p = mine
        else:
            p = exact.get(undetectable.norm_name(name)) or mine
        live = str(undetectable._folder_of(p or {}) or "").strip()
        old = (a.get("folder") or "").strip()
        if not live or live == old:
            continue
        ev = last.get(name)
        if ev and ev[1] == "folder" and (ev[0] > cut or ev[2].startswith(db.FOLDER_UNMOVED)):
            continue      # только что назначили (антик догоняет) или перенос не прошёл
        db.set_folder(conn, name, live, now=now)
        db.log_event(conn, name, "folder_sync",
                     f"папка из антика: {live} (в панели было: {old or '—'})", now)
        changed.append((name, old, live))
    return changed


def find_orphans(accounts, profiles) -> list[str]:
    """Имена аккаунтов, чей профиль отсутствует в Undetectable (осколки).

    Профиль удаляют в антике вручную — строка в нашей БД при этом остаётся
    (обратной синхронизации нет). Такой аккаунт не войдёт (нет профиля) и зря висит
    на доске. Аккаунт — осколок, только если НЕ совпал ни по id, ни по cloud_id, ни по
    имени (см. AntikSnapshot.is_orphan).

    Снятые с учёта (db.is_removed) — не осколки: их уже убрали.

    accounts — db.list_accounts(); profiles — undetectable.list_profiles().
    Если список профилей пуст (антик недоступен/пусто) — возвращаем [] и НЕ метим
    вслепую: иначе один сбой /list пометил бы все аккаунты осколками."""
    snap = AntikSnapshot(profiles)
    if not snap.ok:
        return []
    return sorted((a.get("name") or "") for a in accounts if snap.is_orphan(a))


# Ошибки браузера, ОДНОЗНАЧНО означающие отказ прокси-туннеля. Их помечаем
# bad_proxy сразу, без доп. пинга: прокси может отвечать на health-check, но не
# пропускать реальный CONNECT браузера (заблокирован/лимит/битые креды).
PROXY_ERROR_MARKERS = (
    "ERR_TUNNEL_CONNECTION_FAILED",
    "ERR_PROXY_CONNECTION_FAILED",
    "ERR_SOCKS_CONNECTION_FAILED",
    "ERR_NO_SUPPORTED_PROXIES",
)


def _classify_proxy(acc: dict, result: str, proxy_alive=None) -> str:
    """Если вход упал (failed/error) — пингуем прокси аккаунта: мёртвый → 'bad_proxy'.
    Так сразу видно, причина в прокси или в чём-то ещё. proxy_alive инъектируется
    для тестов; по умолчанию — proxy_check.is_alive (сеть)."""
    if result in LOGIN_SUCCESS:
        return result
    if not (result == "failed" or result.startswith("error")):
        return result                       # captcha/2fa/no_account/flood — причина ясна
    if any(m in result for m in PROXY_ERROR_MARKERS):
        return "bad_proxy"                  # браузер не смог пройти через прокси — точно прокси
    proxy = acc.get("proxy")
    if not proxy:
        return result
    checker = proxy_alive
    if checker is None:
        try:
            import proxy_check
            checker = proxy_check.is_alive
        except Exception:
            return result
    try:
        if not checker(proxy):
            return "bad_proxy"
    except Exception:
        pass
    return result


def _handoff_to_human(acc: dict, resolve=None, save=None) -> bool:
    """Кладёт креды аккаунта в его профиль Undetectable (сохранённые пароли), чтобы
    человек открыл профиль и вошёл вручную — после капчи/2fa. best-effort.
    resolve/save инъектируются для тестов. Возвращает True, если записали."""
    login, pwd = acc.get("vk_login"), acc.get("vk_password")
    if not (login and pwd):
        return False
    try:
        if resolve is None or save is None:
            import main
            import undetectable
            resolve = resolve or main.resolve_account_profile_id
            save = save or undetectable.set_saved_password
        pid = resolve(acc)
        if not pid:
            return False
        save(pid, login, pwd)
        return True
    except Exception:
        return False


def _classify_error(exc: Exception) -> str:
    """Ошибка входа → статус. «Профиль не найден» выделяем отдельно (no_profile):
    это НЕ транзиентный сбой входа, и повторять вход бессмысленно — сначала нужно
    создать профиль (для этого выдающий вписывает прокси). Иначе аккаунт вечно
    крутится в очереди на вход: авто-ретрай поднимает любой error:* обратно."""
    msg = str(exc)
    if "не найден в Undetectable" in msg or "не найден в антике" in msg:
        return "no_profile"
    # Заблокированный профиль: повтор не поможет, пока не снимут блокировку —
    # выделяем в отдельный статус, чтобы авто-ретрай его не дёргал каждые 10 минут.
    if type(exc).__name__ == "ProfileLockedError" or "is locked" in msg.lower():
        return "profile_locked"
    return f"error: {exc.__class__.__name__}: {exc}"


def _notify_for(acc: dict, result: str):
    """Уведомление заявителю по итогу входа (или None). Шлём только если заявку
    делал человек (есть requested_chat) и итог финальный (есть в NOTIFY_MESSAGES)."""
    chat = acc.get("requested_chat")
    if chat and result in NOTIFY_MESSAGES:
        return (chat, NOTIFY_MESSAGES[result].format(name=acc["name"]))
    return None


def login_batch(conn, login_fn, concurrency: int = 1, now=None,
                clock=time.perf_counter, proxy_alive=None) -> list[dict]:
    """Логинит до `concurrency` профилей из очереди ОДНОЙ волной (параллельно).

    Профили независимы (свой аккаунт + прокси + отпечаток), поэтому общего лимита
    VK между ними нет — ограничивает только время одного входа и ресурсы машины.
    login_fn(account) -> строка результата (VkLoginResult.*). Статусы пишет в БД
    (в этом потоке; сами входы — в пуле потоков). Каждый элемент результата —
    {name, result, notify, seconds} (seconds — время входа этого аккаунта).
    """
    n = max(1, concurrency)
    candidates = db.accounts_needing_login(conn)[:n]
    if not candidates:
        return []

    def _one(acc):
        t0 = clock()
        try:
            result = login_fn(acc)
        except Exception as exc:  # сбой одного входа не роняет волну
            result = _classify_error(exc)
        result = _classify_proxy(acc, result, proxy_alive)   # мёртвый прокси → bad_proxy
        return acc, result, clock() - t0

    with ThreadPoolExecutor(max_workers=n) as ex:
        pairs = list(ex.map(_one, candidates))

    results = []
    for acc, result, seconds in pairs:
        # Пока шёл вход (30-60с), оператор мог нажать «Стоп» → не перетираем паузу
        # результатом входа (иначе остановленный аккаунт снова уйдёт в logged_in/цикл).
        cur = db.get_account(conn, acc["name"])
        if cur and cur.get("status") == "paused":
            db.log_event(conn, acc["name"], "note",
                         f"вход завершился '{result}', но аккаунт на паузе — статус не меняем", now)
            results.append({"name": acc["name"], "result": "paused", "notify": None,
                            "seconds": round(seconds, 1)})
            continue
        db.set_status(conn, acc["name"], result, now)
        # мёртвые куки из базы снимаем, иначе следующий вход затёр бы ими свежую сессию
        db.drop_dead_cookies(conn, acc, result, now)
        # нужен человек (капча, SMS, разморозка страницы) — кладём креды в профиль
        if result in ("captcha", "needs_2fa", "vk_blocked"):
            # Коммит ДО сетевого вызова: иначе запись держит блокировку SQLite всё
            # время обращения к Undetectable, и веб-панель ловит 'database is locked'.
            conn.commit()
            if _handoff_to_human(acc):
                db.log_event(conn, acc["name"], "handoff",
                             "креды сохранены в профиль — вход вручную", now)
        if result in LOGIN_SUCCESS:
            db.reset_attempts(conn, acc["name"], now)      # успех — счётчик обнуляем
        else:
            db.increment_attempts(conn, acc["name"], now)  # неуспех — +1 к попыткам
        results.append({"name": acc["name"], "result": result,
                        "notify": _notify_for(acc, result),
                        "seconds": round(seconds, 1)})
    return results


def _minutes_since(iso: str | None, now_dt: datetime) -> float:
    if not iso:
        return 1e9
    try:
        t = datetime.fromisoformat(iso)
    except ValueError:
        return 1e9
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return (now_dt - t).total_seconds() / 60


# Финальный статус для аккаунта, исчерпавшего попытки авто-ретрая.
EXHAUSTED_STATUS = "retry_exhausted"


def _retry_cooldown(status: str, cooldowns: dict):
    """Через сколько минут повторять вход при этом статусе (None — не ретраим)."""
    cd = cooldowns.get(status)
    if cd is None and status.startswith("error"):
        cd = cooldowns.get("failed")    # транзиентные ошибки входа тоже ретраим
    return cd


def expire_exhausted(conn, now_iso: str | None = None,
                     max_attempts: int = MAX_LOGIN_ATTEMPTS,
                     cooldowns: dict | None = None) -> list[str]:
    """Переводит в финальный статус аккаунты, исчерпавшие попытки авто-ретрая.

    Без этого они застревают навсегда: requeue_due их уже не поднимает, а по flood
    мы намеренно не уведомляем (считается «ещё не финал») — и в панели аккаунт до
    скончания веков висит с подписью «лимит VK, ждёт», хотя никто его не ждёт.
    Возвращает имена переведённых — вызывающий пингует ими выдающих."""
    cooldowns = cooldowns or RETRY_COOLDOWN_MIN
    expired = []
    for a in db.list_accounts(conn):
        if (a.get("action") or "").strip():
            continue   # в очереди на create/replace — статус сменит сам конвейер
        if (a.get("held_action") or "").strip():
            continue   # не закончена замена, а не вход — совет «войдите вручную» был бы неверным
        if _retry_cooldown(a.get("status") or "", cooldowns) is None:
            continue   # captcha/2fa/no_profile и прочее ручное — не наша забота
        if (a.get("attempts") or 0) < max_attempts:
            continue
        db.set_status(conn, a["name"], EXHAUSTED_STATUS, now_iso)
        expired.append(a["name"])
    return expired


def requeue_due(conn, now_dt: datetime | None = None, now_iso: str | None = None,
                max_attempts: int = MAX_LOGIN_ATTEMPTS,
                cooldowns: dict | None = None) -> list[str]:
    """Авто-ретрай: возвращает в очередь на вход (status='created') аккаунты,
    которые упали в failed/flood, ещё не исчерпали попытки и отлежали кулдаун.
    captcha/needs_2fa не трогаем — там нужно действие человека."""
    now_dt = now_dt or datetime.now(timezone.utc)
    cooldowns = cooldowns or RETRY_COOLDOWN_MIN
    requeued = []
    for a in db.list_accounts(conn):
        if (a.get("action") or "").strip():
            continue   # уже в очереди на create/replace — не трогаем (иначе статус противоречит action)
        if (a.get("held_action") or "").strip():
            continue   # замена не закончена — вход повторять рано, решает человек
        cd = _retry_cooldown(a.get("status") or "", cooldowns)
        if cd is None:
            continue
        if (a.get("attempts") or 0) >= max_attempts:
            continue
        if _minutes_since(a.get("updated_at"), now_dt) < cd:
            continue
        db.set_status(conn, a["name"], "created", now_iso)   # подхватит login_batch
        requeued.append(a["name"])
    return requeued
