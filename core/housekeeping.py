"""Уборка диска VPS: место кончалось дважды, и тогда база переставала открываться —
роли сотрудников пропадали, сохранение куков падало с 500.

Что съедает место и что тут чистим автоматически (только то, что НЕ может испортить
вход в VK, даже если профиль опознан неверно):
  * скриншоты и дампы страниц входа в logs/ — нужны только для разбора свежих ошибок;
  * у живых НЕзапущенных профилей — снимки вкладок (Default\\Sessions), кэш шейдеров
    видеокарты и старые версии списков отозванных сертификатов. Куки, Local Storage,
    IndexedDB и сохранённые пароли НЕ трогаем;
  * там же — старые снимки вкладок антика (Default\\Sessions_Encrypted): антик их не
    удаляет, и они росли на ~1,5 ГБ в сутки (41 тыс. файлов на 10 ГБ за месяц). Два
    самых свежих каждого вида оставляем — вкладки при открытии восстановятся.

Папки профилей, которых в антике уже нет (удалённые/пересозданные), автоматически НЕ
удаляем: при неполном ответе антика (не дочитал облако, другой workspace) за ними
могут оказаться живые профили с куками. run() их только считает (notes) — удаляет
человек скриптом data/clean_orphan_profiles.py, посмотрев цифры.

Функции чистые (пути и списки профилей передаются), сеть и расписание — в боте.
"""

import os
import re
import shutil
import time
from pathlib import Path

# Папка профилей антика. Бот работает задачей от SYSTEM, а антик — у пользователя,
# поэтому %LOCALAPPDATA% бота указывает не туда: путь задаём явно.
PROFILES_DIR = os.environ.get(
    "VK_UNDETECTABLE_PROFILES_DIR",
    r"C:\Users\Administrator\AppData\Local\Undetectable\Profiles")
LOGS_KEEP_DAYS = float(os.environ.get("VK_LOGS_KEEP_DAYS", "3"))
ORPHAN_DIR_MIN_AGE_DAYS = float(os.environ.get("VK_ORPHAN_DIR_MIN_AGE_DAYS", "2"))
# Профиль, открытый недавно, не трогаем: мог только что закрыться и ещё выгружаться в облако.
SLIM_MIN_IDLE_HOURS = float(os.environ.get("VK_SLIM_MIN_IDLE_HOURS", "2"))
# Больше этой доли папок «нет в антике» — /list, видимо, неполный (антик не дочитал облако,
# не тот workspace): не удаляем НИЧЕГО. Тот же порог, что у сверки осколков в worker.
ORPHAN_MAX_FRACTION = float(os.environ.get("VK_ORPHAN_SUSPICIOUS_FRACTION", "0.25"))
# Потолок удалений папок за прогон: даже если всё остальное ошибётся, за раз не уйдёт много.
ORPHAN_MAX_PER_RUN = int(os.environ.get("VK_ORPHAN_DIRS_MAX_PER_RUN", "100"))
# Статус «запущен» перечитываем каждые столько профилей — открытый во время уборки не тронем.
SLIM_RECHECK_EVERY = 25

# Что внутри профиля можно удалять без вреда для входа (пересоздаётся браузером).
SLIM_DIRS = ("Default/Sessions", "Default/DawnGraphiteCache", "Default/DawnWebGPUCache",
             "Default/GrShaderCache", "Default/ShaderCache", "GrShaderCache", "ShaderCache")
# Снимки вкладок антика (Session_<время>, Tabs_<время>): сколько свежих каждого вида оставляем.
SESSION_SNAPSHOTS_DIR = "Default/Sessions_Encrypted"
SESSION_SNAPSHOTS_KEEP = 2
_SNAPSHOT_NAME = re.compile(r"^([A-Za-z]+)_(\d+)$")


def free_gb(path: str) -> float:
    """Свободное место на диске, где лежит path (ГБ)."""
    return shutil.disk_usage(path).free / 1e9


def _size(path) -> int:
    total = 0
    for dp, _dn, fn in os.walk(path):
        for f in fn:
            try:
                total += os.path.getsize(os.path.join(dp, f))
            except OSError:
                pass
    return total


def _rmtree(path) -> int:
    """Удаляет папку, возвращает освобождённые байты (0 — не вышло: файлы заняты)."""
    size = _size(path)
    try:
        shutil.rmtree(path)
    except OSError:
        return 0
    return size


def prune_logs(logs_dir, keep_days: float = LOGS_KEEP_DAYS, now: float | None = None) -> tuple[int, int]:
    """Удаляет скриншоты (*.png) и дампы страниц (*_dom.txt) старше keep_days.
    Логи бота (*.log) не трогаем. Возвращает (файлов, байт)."""
    cut = (now or time.time()) - keep_days * 86400
    n = freed = 0
    d = Path(logs_dir)
    if not d.is_dir():
        return 0, 0
    for f in d.iterdir():
        if not f.is_file() or not (f.suffix == ".png" or f.name.endswith("_dom.txt")):
            continue
        try:
            st = f.stat()
            if st.st_mtime < cut:
                f.unlink()
                n += 1
                freed += st.st_size
        except OSError:
            pass
    return n, freed


def live_ids(profiles) -> set[str]:
    """ID и cloud_id профилей из /list — так названы их папки на диске. У какого-то
    профиля нет id (неожиданный формат ответа) — ValueError: по такому списку не
    удаляем ничего."""
    out = set()
    for p in profiles or []:
        if isinstance(p, dict):
            if not p.get("id"):
                raise ValueError("в ответе /list у профиля нет id")
            out.add(str(p.get("id")))
            if p.get("cloud_id"):
                out.add(str(p.get("cloud_id")))
    return out


def _mtime(d) -> float:
    """Когда папку профиля трогали: у верхней папки дата меняется не всегда — берём
    и Default внутри."""
    return max([d.stat().st_mtime] + [x.stat().st_mtime for x in (d / "Default",) if x.is_dir()])


def orphan_profile_dirs(root, first_ids: set, second_ids: set, min_age_days: float = ORPHAN_DIR_MIN_AGE_DAYS,
                        now: float | None = None, why: list | None = None,
                        protected: set | None = None) -> list:
    """Папки профилей, которых нет в антике в ДВУХ снимках /list подряд и которые не
    менялись дольше min_age_days (свежую папку антик мог только что создать). Только
    папки, похожие на профиль (внутри Default) — служебные папки антика не трогаем.
    Таких больше ORPHAN_MAX_FRACTION от всех — /list, видимо, неполный: не удаляем
    ничего (иначе стёрли бы живые профили с куками), причину кладём в why.
    protected — id/cloud_id профилей живых аккаунтов из нашей базы: их папки не
    удаляем никогда, что бы ни вернул антик. Не больше ORPHAN_MAX_PER_RUN за раз."""
    rootp = Path(root)
    if not rootp.is_dir():
        return []
    dirs = [d for d in rootp.iterdir() if d.is_dir() and (d / "Default").is_dir()]
    if not first_ids or not second_ids or not dirs:
        return []
    cut = (now or time.time()) - min_age_days * 86400
    keep = protected or set()
    absent = [d for d in dirs if d.name not in first_ids and d.name not in second_ids
              and d.name not in keep]
    if len(absent) > len(dirs) * ORPHAN_MAX_FRACTION:
        if why is not None:
            why.append(f"нет в антике {len(absent)} из {len(dirs)} папок — похоже на неполный "
                       f"список профилей, ничего не удалено")
        return []
    out = []
    for d in absent:
        try:
            if _mtime(d) < cut:
                out.append(d)
        except OSError:
            pass
    if len(out) > ORPHAN_MAX_PER_RUN and why is not None:
        why.append(f"папок удалённых профилей {len(out)} — за прогон удаляю {ORPHAN_MAX_PER_RUN}")
    return out[:ORPHAN_MAX_PER_RUN]


def prune_session_snapshots(path, keep: int = SESSION_SNAPSHOTS_KEEP) -> int:
    """Удаляет старые снимки вкладок антика в Default/Sessions_Encrypted, оставляя keep
    самых свежих каждого вида (Session_<время>, Tabs_<время>). Свежесть — по числу в
    имени: по нему же браузер выбирает, какой снимок восстанавливать, а дата файла после
    выгрузки профиля из облака может не отражать порядок. Файлы с другими именами не
    трогаем. Возвращает освобождённые байты."""
    groups: dict[str, list] = {}
    try:
        entries = list((Path(path) / SESSION_SNAPSHOTS_DIR).iterdir())
    except OSError:
        return 0
    for f in entries:
        m = _SNAPSHOT_NAME.match(f.name)
        try:
            if m and f.is_file():
                groups.setdefault(m.group(1), []).append((int(m.group(2)), f.stat().st_size, f))
        except OSError:
            pass
    freed = 0
    for snaps in groups.values():
        snaps.sort(key=lambda s: s[0], reverse=True)
        for _stamp, size, f in snaps[max(keep, 1):]:       # хотя бы один снимок остаётся всегда
            try:
                f.unlink()
                freed += size
            except OSError:
                pass                                       # занят браузером — в следующий раз
    return freed


def slim_profile(path) -> int:
    """Чистит у одного профиля снимки вкладок, кэш шейдеров и старые версии списков
    отозванных сертификатов (свежую оставляем). Возвращает освобождённые байты."""
    p = Path(path)
    freed = prune_session_snapshots(p)
    for rel in SLIM_DIRS:
        t = p / rel
        if t.is_dir():
            freed += _rmtree(t)
    try:                                   # браузер мог как раз обновлять список — не роняем уборку
        crl = p / "CertificateRevocation"
        if crl.is_dir():
            vers = sorted((v for v in crl.iterdir() if v.is_dir()), key=lambda v: v.stat().st_mtime)
            for v in vers[:-1]:
                freed += _rmtree(v)
    except OSError:
        pass
    return freed


def _running(profiles) -> set[str]:
    """ID и cloud_id профилей, которые сейчас открыты/заняты (папка может называться
    по любому из них)."""
    out = set()
    for p in profiles or []:
        if isinstance(p, dict) and str(p.get("status") or "").lower() in ("started", "starting", "locked"):
            out.add(str(p.get("id")))
            if p.get("cloud_id"):
                out.add(str(p.get("cloud_id")))
    return out


def run(root, logs_dir, list_profiles, sleep=time.sleep, now: float | None = None,
        protected: set | None = None, delete_orphans: bool = False) -> dict:
    """Вся уборка. list_profiles — функция /list антика (зовётся дважды, с паузой:
    папку удаляем, только если профиля нет в обоих снимках). Вызывать, когда входов
    нет (в боте — под _worker_lock): открытый профиль трогать нельзя.
    protected — id/cloud_id профилей живых аккаунтов из базы (их папки не удаляются).
    delete_orphans=False (по умолчанию, так зовёт бот) — папки удалённых профилей только
    считаем; True — удаляем (для ручного запуска, когда человек посмотрел цифры).
    Возвращает сводку {logs, logs_bytes, orphans, orphans_bytes, slimmed, slim_bytes,
    notes} — notes: почему что-то пропущено (папки нет, антик молчит, список неполный)."""
    now = now or time.time()
    res = {"logs": 0, "logs_bytes": 0, "orphans": 0, "orphans_bytes": 0,
           "slimmed": 0, "slim_bytes": 0, "notes": []}
    res["logs"], res["logs_bytes"] = prune_logs(logs_dir, now=now)
    rootp = Path(root)
    if not rootp.is_dir():
        res["notes"].append(f"папки профилей нет: {root} (VK_UNDETECTABLE_PROFILES_DIR)")
        return res
    try:
        first = list_profiles()
        sleep(30)
        second = list_profiles()
    except Exception:
        res["notes"].append("антик не ответил — профили не трогал")
        return res
    try:
        ids1, ids2 = live_ids(first), live_ids(second)
    except ValueError as exc:
        res["notes"].append(f"{exc} — профили не трогал")
        return res
    found = orphan_profile_dirs(root, ids1, ids2, now=now, why=res["notes"], protected=protected)
    if delete_orphans:
        for d in found:
            b = _rmtree(d)
            if b:
                res["orphans"] += 1
                res["orphans_bytes"] += b
    elif found:
        res["notes"].append(f"папок удалённых профилей на диске: {len(found)} — не удалял "
                            "автоматически; удалить вручную: data/clean_orphan_profiles.py")
    running = _running(second)
    idle_cut = now - SLIM_MIN_IDLE_HOURS * 3600
    seen = 0
    for d in rootp.iterdir():
        if not d.is_dir() or d.name not in ids2:
            continue
        seen += 1
        if seen % SLIM_RECHECK_EVERY == 0:
            try:
                running = _running(list_profiles())  # открыли во время уборки — не тронем
            except Exception:
                res["notes"].append("антик перестал отвечать — чистку профилей прервал")
                break
        if d.name in running:
            continue
        try:
            if _mtime(d) > idle_cut:
                continue                             # открывали недавно — пусть доедет в облако
            b = slim_profile(d)
        except OSError:
            continue
        if b:
            res["slimmed"] += 1
            res["slim_bytes"] += b
    return res
