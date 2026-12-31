"""Правка профилей VK: имя и фамилия, пол, дата рождения, город, фото.

Панель (только админ) ставит в очередь строки «аккаунт — что поменять»
(db.vk_edits), исполнитель в веб-приложении проходит их по одному (или по два,
если так включено — см. parallel): запускает ops/vk_edit.py, тот открывает профиль в антике, убеждается, что вход
есть и это та самая страница (ID из панели), меняет поля и закрывает профиль.

Правила:

* **По одному аккаунту и с паузой** между теми, кого действительно правили: пачка
  правок подряд с одного сервера — повод для VK присмотреться. Два сразу включает
  `python -m vk.vk_edit 2` (обратно — `1`), без перезапуска сайта; аккаунты с одним
  прокси вместе не идут никогда.
* **Ничего не трогаем, если не уверены**: аккаунт занят входом/заменой, разлогинен,
  в профиле другой ID — пропуск с причиной, админ видит её в строке аккаунта.
* **Капча или «слишком часто»** останавливают остаток отправки: дальше будет то же.
  Капчу не решаем.
* **Перезапуск сайта** правку не продолжает: шедшая помечается «исход неизвестен»,
  очередь доделывается.
"""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import date
from pathlib import Path

from core import db, redact
from profiles import profile_slots
from tg import tg_code
from tg.tg_lock import ProcessLock
from core.paths import ROOT

SCRIPT = ROOT / "ops" / "vk_edit.py"
LOG_DIR = ROOT / "logs" / "vk_edit"          # там же снимки страниц от скрипта

# Пауза между аккаунтами, которых правили, секунд (от и до).
# Короткая: у каждого аккаунта свой прокси и свой профиль — VK их не связывает.
PAUSE = (float(os.environ.get("VK_EDIT_PAUSE_MIN", "5")),
         float(os.environ.get("VK_EDIT_PAUSE_MAX", "15")))
# Скрипт на один аккаунт: запуск профиля, лента, три страницы с паузами, загрузка
# фото, закрытие с проверкой. Обычно 2–4 минуты; убитый раньше оставил бы окно.
TIMEOUT = float(os.environ.get("VK_EDIT_TIMEOUT", "900"))
POLL = 5.0
# Сколько профилей править сразу: настройка в базе, меняется на ходу. Больше двух не
# даём: рядом бот со своими входами, антик и сервер не вытянут.
PARALLEL_SETTING = "vk_edit_parallel"
PARALLEL_MAX = 2
SLOT_POLL = 2.0                   # все места заняты (profile_slots) — спросим снова через
START_GAP = 15.0                  # второй профиль открываем не одновременно с первым
# скрипту — своё время на правки (меньше TIMEOUT): вышло — он сам закрывает профиль,
# а не ждёт, пока сайт убьёт его вместе с открытым окном
BUDGET = max(60.0, TIMEOUT - 240)
# свежую папку фото не трогаем: отправку как раз записывают в базу
SWEEP_AGE = 600.0
ANTIK_FAILS_STOP = 3              # подряд антик не ответил — остаток очереди снимаем

STEPS = ("name", "sex", "bday", "city", "photo", "private")
STEP_TEXT = {"name": "имя", "sex": "пол", "bday": "дата рождения", "city": "город",
             "photo": "фото", "private": "закрытый профиль"}
PHOTO_EXT = (".jpg", ".jpeg", ".png")
PHOTO_MAX = 10 * 1024 * 1024
PHOTOS_MAX = 200
MIN_AGE = 14                      # младше VK страницу не даёт


def parallel(conn) -> int:
    """Сколько профилей править сразу (1 или 2). Не задано или непонятно — один."""
    try:
        n = int(db.get_setting(conn, PARALLEL_SETTING, "1") or 1)
    except ValueError:
        n = 1
    return max(1, min(n, PARALLEL_MAX))


def proxy_key(proxy) -> str:
    """ip:порт прокси без логина/пароля — по нему узнаём один и тот же прокси."""
    p = (proxy or "").strip().split("://")[-1]
    if "@" in p:
        a, b = p.rsplit("@", 1)
        p = b if re.match(r"^[\w.-]+:\d+$", b) else a
    return ":".join(p.split(":")[:2]).lower()


def files_root() -> Path:
    return Path(db.DB_PATH).parent / "vk_edit_files"


# --- разбор того, что вписали в таблицу -----------------------------------------

_NAME_PART = re.compile(r"^[A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё'’\-]{0,31}$")


# латинские буквы, неотличимые на глаз от русских: в русском слове VK их не принимает
# («имя и фамилия должны быть на одном языке»), а в таблице их не видно
_LAT_TO_CYR = str.maketrans("AaBCcEeHKMOoPpTXxyY", "АаВСсЕеНКМОоРрТХхуУ")
_CYR = re.compile(r"[А-Яа-яЁё]")
_LAT = re.compile(r"[A-Za-z]")


def one_alphabet(word: str) -> str:
    """Русское слово с латинскими двойниками букв → только русские буквы."""
    if _CYR.search(word) and _LAT.search(word):
        return word.translate(_LAT_TO_CYR)
    return word


def parse_fio(s: str) -> tuple[str, str]:
    """«Имя Фамилия» → (имя, фамилия). Отчество VK в имени не принимает."""
    parts = [one_alphabet(p) for p in (s or "").split()]
    if len(parts) != 2:
        raise ValueError("нужно два слова: Имя Фамилия")
    if _CYR.search(" ".join(parts)) and _LAT.search(" ".join(parts)):
        raise ValueError("русские и латинские буквы вперемешку — VK примет только на одном языке")
    for p in parts:
        if not _NAME_PART.match(p):
            raise ValueError(f"«{p[:20]}» — только буквы, дефис и апостроф, до 32 знаков")
    return parts[0], parts[1]


_SEX = {"m": ("м", "муж", "мужской", "мужчина", "m", "male", "man"),
        "f": ("ж", "жен", "женский", "женщина", "f", "female", "woman")}


def parse_sex(s: str) -> str:
    v = (s or "").strip().lower().rstrip(".")
    for code, words in _SEX.items():
        if v in words:
            return code
    raise ValueError("пол: м или ж")


def parse_bday(s: str, today: date | None = None) -> str:
    """ДД.ММ.ГГГГ (также через / или -, и ГГГГ-ММ-ДД) → «ДД.ММ.ГГГГ»."""
    v = (s or "").strip()
    m = re.fullmatch(r"(\d{1,2})[./-](\d{1,2})[./-](\d{4})", v)
    if m:
        d, mo, y = (int(x) for x in m.groups())
    else:
        m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", v)
        if not m:
            raise ValueError("дата рождения: ДД.ММ.ГГГГ")
        y, mo, d = (int(x) for x in m.groups())
    try:
        born = date(y, mo, d)
    except ValueError:
        raise ValueError("такой даты нет") from None
    today = today or date.today()
    age = today.year - born.year - ((today.month, today.day) < (born.month, born.day))
    if born.year < 1910 or age < MIN_AGE:
        raise ValueError(f"дата рождения: от 1910 года и не младше {MIN_AGE} лет")
    return f"{born.day:02d}.{born.month:02d}.{born.year}"


_CITY = re.compile(r"^[A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9 .,'’()\-]{0,59}$")


def parse_city(s: str) -> str:
    v = " ".join((s or "").split())
    if not _CITY.match(v):
        raise ValueError("город: буквы, до 60 знаков")
    return v


def norm_vk_id(s: str) -> str:
    """Что вписали в «ID ВК» → цифры id или короткое имя (нижним регистром).
    «id123», «vk.com/id123», «123 | Имя» → «123»; «vk.ru/durov» → «durov»."""
    v = (s or "").strip().split("|")[0].strip().lower()
    v = re.sub(r"^(https?://)?(m\.)?(vk\.(com|ru)|vkontakte\.ru)/", "", v).strip("/ ")
    m = re.fullmatch(r"(?:id)?(\d{1,20})", v)
    if m:
        return m.group(1)
    return v if re.fullmatch(r"[a-z0-9_.]{2,64}", v) else ""


def plan_item(raw: dict, photos: set[str]) -> dict:
    """Строка таблицы → что поменять. Пустое поле — «не менять».
    ValueError со словами для админа, если что-то не так."""
    out: dict = {}
    if (raw.get("fio") or "").strip():
        out["first"], out["last"] = parse_fio(raw["fio"])
    if (raw.get("sex") or "").strip():
        out["sex"] = parse_sex(raw["sex"])
    if (raw.get("bday") or "").strip():
        out["bday"] = parse_bday(raw["bday"])
        if raw.get("bday_auto"):
            out["bday_keep_year"] = True     # случайная дата: если год на странице тот же — не трогаем
    if (raw.get("city") or "").strip():
        out["city"] = parse_city(raw["city"])
    ph = (raw.get("photo") or "").strip()
    if ph:
        if ph not in photos:
            raise ValueError(f"фото «{ph[:40]}» не загружено")
        out["photo"] = ph
    if raw.get("private") is True:
        out["private"] = True               # закрыть профиль (открывать не умеем и не нужно)
    if not out:
        raise ValueError("нечего менять")
    return out


def steps_of(params: dict) -> list[str]:
    """Что именно меняем, в порядке STEPS."""
    have = {"name": "first" in params, "sex": "sex" in params, "bday": "bday" in params,
            "city": "city" in params, "photo": "photo" in params,
            "private": bool(params.get("private"))}
    return [s for s in STEPS if have[s]]


def safe_file_name(name: str) -> str:
    """Имя загруженного файла для диска: без пути и странных знаков."""
    base = Path(name or "").name
    stem, ext = os.path.splitext(base)
    stem = re.sub(r"[^\w\- .]", "_", stem).strip(" .")[:80] or "photo"
    return stem + ext.lower()


# --- фото из папок -----------------------------------------------------------
# Папка с фото (путь — настройка сайта PHOTOS_SETTING):
#     <папка>\...\Дарси (Мисти)\9. Руслан Леонов\фото.jpg
# Папка сотрудника — та, в которой есть подпапки с фото («места»). Она подходит
# аккаунту, если все её слова есть в его папке антика: «Дарси (Мисти)» ↔
# «[Мисти] Дарси 1» (порядок не важен; «… — старые до 15.12» так не подойдёт).
# Слова через дефис — варианты, хватит одного: «Гоблин (Эльвенто-Демвос)» — это и
# «[Гоблин] Эльвенто 1», и «[Гоблин] Демвос 4». Хватает и одного имени сотрудника, если
# чужих слов в папке антика нет: «[Вегас] 1», «Дарси 5 пачка» (см. _by_one_name).
# Место ищем по имени аккаунта (без номера); одинаковых имён несколько — решает
# номер. Фото остаются на месте: место переходит к аккаунту-замене вместе с ним.

PHOTOS_SETTING = "vk_photos_dir"
CITY_SETTING = "vk_edit_cities"    # таблица «кто — город» для «Имя и фото из заявки»
PHOTO_DEPTH = 3                   # на сколько уровней вниз искать папки сотрудников
# слова папки антика, которые не говорят, чья она
FOLDER_NOISE = {"пачка", "папка", "резерв", "запас", "себе", "вк"}
# под этим именем в антике работали у разных сотрудников («[Вегас] Зевс», «[Декстер] Зевс»):
# одного его мало, чтобы выбрать папку с фото
SHARED_NAMES = {"зевс"}


def _plain(s) -> str:
    """Без регистра, ё и э = е: в антике «[Его] Фред», а папка с фото — «Фред (Эго)»."""
    return str(s or "").lower().replace("ё", "е").replace("э", "е")


def words(s) -> set[str]:
    """Слова названия: буквы, без регистра, ё = э = е; цифры и знаки не в счёт."""
    return set(re.findall(r"[a-zа-я]+", _plain(s)))


def word_groups(s) -> list[set[str]]:
    """Слова названия, где соединённые дефисом без пробелов — варианты одного места:
    «Гоблин (Эльвенто-Демвос)» → [{гоблин}, {эльвенто, демвос}]."""
    return [set(g.split("-")) for g in re.findall(r"[a-zа-я]+(?:-[a-zа-я]+)*", _plain(s))]


def folder_names(s) -> list[set[str]]:
    """Имена, под которыми знают сотрудника: «Дарси (Мисти)» → [{дарси}, {мисти}],
    «Дарси Личные» → [{дарси, личные}]. С припиской («… — старые до 15.12») имён нет."""
    m = re.fullmatch(r"([^()]+?)\s*(?:\(([^()]+)\))?\s*", _plain(s))
    if not m or re.search(r"\d", m.group(1)):
        return []
    return [n for n in [words(m.group(1)), *(words(x) for x in (m.group(2) or "").split("-"))] if n]


def _by_one_name(person: dict, fw: set[str]) -> bool:
    """В папке антика одно из имён сотрудника целиком и ни одного чужого слова:
    «[Вегас] 1» — Вегас (Зевс), а «[Новый] Гоблин 1» и «[Нокс] Эльвенто 1» — ничьи."""
    core = fw - FOLDER_NOISE
    known = set().union(*person["names"])
    return (all(any(_near(k, w) for k in known) for w in core)
            and any(all(any(_near(k, w) for w in core) for k in n)
                    for n in person["names"] if not n <= SHARED_NAMES))


def lead_number(s) -> int | None:
    """Номер в начале: «9.1.5 Руслан» → 9, «11. Никита» → 11, «1 - Денис» → 1."""
    m = re.match(r"\s*(\d+)", str(s or ""))
    return int(m.group(1)) if m else None


def _images(d: Path) -> list[Path]:
    try:
        return sorted((f for f in d.iterdir()
                       if f.is_file() and f.suffix.lower() in PHOTO_EXT),
                      key=lambda f: f.name.lower())
    except OSError:
        return []


def _subdirs(d: Path) -> list[Path]:
    try:
        return sorted((x for x in d.iterdir() if x.is_dir()), key=lambda x: x.name.lower())
    except OSError:
        return []


def photo_people(root: Path) -> list[dict]:
    """Папки сотрудников: [{dir, words, groups, names, slots: [{dir, num, words, photo}]}]."""
    out = []

    def walk(d: Path, depth: int):
        slots = []
        for s in _subdirs(d):
            imgs = _images(s)
            if imgs:
                slots.append({"dir": s, "num": lead_number(s.name), "words": words(s.name),
                              "photo": imgs[0]})
        if slots:
            out.append({"dir": d, "words": words(d.name), "groups": word_groups(d.name),
                        "names": folder_names(d.name), "slots": slots})
        if depth < PHOTO_DEPTH:
            for s in _subdirs(d):
                walk(s, depth + 1)
    walk(root, 0)
    return [p for p in out if p["words"]]


def match_photo(people: list[dict], name: str, folder: str) -> dict:
    """Фото для аккаунта: {photo, person, slot} или {why} — почему не нашли."""
    if not (folder or "").strip():
        return {"why": "у аккаунта не указана папка в антике"}
    fw = words(folder)
    # сначала все слова точно; потом варианты через дефис; потом они же с опечаткой в
    # одну букву («Эльвиенто»/«Эльвенто»); потом одно имя. Нашлось на шаге — дальше не смягчаем
    fit = [p for p in people if p["words"] <= fw] \
        or [p for p in people if all(g & fw for g in p["groups"])] \
        or [p for p in people if all(any(_near(k, w) for k in g for w in fw) for g in p["groups"])] \
        or [p for p in people if _by_one_name(p, fw)]
    if not fit:
        return {"why": f"нет папки фото для «{folder}»"}
    if "личные" in fw:                  # «[Мисти] Дарси Личные» — это личные, а не «Дарси (Мисти)»
        fit = [p for p in fit if "личные" in p["words"]] or fit
    best = max(len(p["groups"]) for p in fit)
    fit = [p for p in fit if len(p["groups"]) == best]
    if len(fit) > 1:                    # «Гоблин (Эльвенто-Демвос)» точнее, чем «… (Эльвенто)»
        most = max(len(p["words"] & fw) for p in fit)
        fit = [p for p in fit if len(p["words"] & fw) == most]
    if len(fit) > 1:
        return {"why": "подходят несколько папок фото: " +
                       ", ".join(p["dir"].name for p in fit[:3])}
    person = fit[0]
    nw = words(re.sub(r"^\s*\d+(?:\.\d+)*", "", name))
    score = {id(s): len(s["words"] & nw) for s in person["slots"]}
    top = max(score.values(), default=0)
    if not top:
        return {"why": f"в «{person['dir'].name}» нет места с этим именем"}
    same = [s for s in person["slots"] if score[id(s)] == top]
    if len(same) > 1:
        num = lead_number(name)
        by_num = [s for s in same if s["num"] is not None and s["num"] == num]
        if len(by_num) != 1:
            return {"why": f"в «{person['dir'].name}» мест с этим именем {len(same)}: " +
                           ", ".join(s["dir"].name for s in same[:3]) + " — номер не помог"}
        same = by_num
    return {"photo": same[0]["photo"], "person": person["dir"].name, "slot": same[0]["dir"].name}


def _near(a: str, b: str) -> bool:
    """Одно и то же слово с опечаткой в одну букву («Рилликс»/«Риликс»): только у
    длинных слов, короткие должны совпасть точно."""
    if a == b:
        return True
    if min(len(a), len(b)) < 5 or abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    return a[i + (len(a) == len(b)):] == b[i + 1:]


def parse_city_rules(text: str) -> list[tuple[set[str], str]]:
    """Таблица «сотрудник ⇥ город» (столбцы через табуляцию, без неё — через «;»):
    [(слова имени, город)]. Третий столбец (второе имя) — ещё сотрудник с тем же городом:
    «Нокс ⇥ Ростов ⇥ Альва» — это и Нокс, и Альва; если второе имя само стоит в первом
    столбце, верим первому столбцу. Дальше столбцы не читаем: там бывают заметки.
    Строка без имени или без города — ValueError с номером строки."""
    rules, extra = [], []
    for n, line in enumerate(str(text or "").splitlines(), 1):
        if not line.strip():
            continue
        cells = [c.strip() for c in (line.split("\t") if "\t" in line else line.split(";"))]
        if len(cells) < 2 or not cells[1]:
            raise ValueError(f"строка {n}: нужно «сотрудник ⇥ город», через табуляцию или «;»")
        try:
            city = parse_city(cells[1])
        except ValueError as exc:
            raise ValueError(f"строка {n}: {exc}") from None
        if not words(cells[0]):
            raise ValueError(f"строка {n}: в первом столбце нет имени сотрудника")
        rules.append((words(cells[0]), city))
        if len(cells) > 2 and words(cells[2]):
            extra.append((words(cells[2]), city))
    return rules + [x for x in extra if all(x[0] != r[0] for r in rules)]


def match_city(rules: list[tuple[set[str], str]], folder: str) -> tuple[str, str]:
    """Город для папки антика: (город, "") или ("", почему нет).
    Папка «[Нокс] Альва 1»: сотрудник — в скобках, его имя должно найтись в таблице
    (без скобок — любое слово папки). Опечатку в одну букву в длинном слове прощаем.
    Подходят строки с разными городами — не угадываем."""
    fw = words(folder)
    if not fw:
        return "", "у аккаунта не указана папка в антике"
    head = re.match(r"\s*\[([^\]]*)\]", folder or "")
    must = words(head.group(1)) if head else fw
    hits = []
    for who, city in rules:
        if any(_near(k, w) for k in who for w in must):
            hits.append((sum(1 for k in who if any(_near(k, w) for w in must)), city))
    if not hits:
        return "", f"нет города для «{folder}»"
    best = max(h[0] for h in hits)
    cities = sorted({c for g, c in hits if g == best})
    if len(cities) > 1:
        return "", f"для «{folder}» подходят разные города: " + ", ".join(cities)
    return cities[0], ""


def photo_ref(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def photo_by_ref(root: Path, ref: str) -> Path | None:
    """Файл фото по ссылке из match — только внутри папки фото и только картинка.
    Ссылку проверяем по частям, не открывая путь: «..», диск и сетевой адрес
    (\\\\host\\share) отказ сразу. Папки-ярлыки внутри папки фото работают."""
    ref = str(ref or "").replace("\\", "/")
    parts = ref.split("/")
    if not ref or ":" in ref or any(x in ("", ".", "..") for x in parts):
        return None
    p = Path(root).joinpath(*parts)
    try:
        if p.suffix.lower() not in PHOTO_EXT or not p.is_file():
            return None
    except OSError:
        return None
    return p


# --- исполнитель ---------------------------------------------------------------

def _answer_status(data: dict) -> str:
    st = data.get("status")
    return st if st in ("ok", "partial", "failed", "skipped") else "failed"


def run_lock_path(slot: int = 0) -> Path:
    """Замок, который держит скрипт правки всё время работы (ops/vk_edit.py) — у каждого
    из одновременных свой."""
    return Path(db.DB_PATH).parent / (f"vk-edit-run-{slot}.lock" if slot else "vk-edit-run.lock")


def script_running() -> bool:
    """Жив ли скрипт правки — например, оставшийся от прежнего процесса сайта."""
    for slot in range(PARALLEL_MAX):
        lock = ProcessLock(run_lock_path(slot))
        if not lock.acquire():
            return True
        lock.release()
    return False


def sweep() -> None:
    """Фото отправок, по которым делать уже нечего, больше не нужны."""
    root = files_root()
    if not root.is_dir():
        return
    with db.connect() as conn:
        live = db.vk_edit_live_batches(conn)
    now = time.time()
    for d in root.iterdir():
        try:
            fresh = now - d.stat().st_mtime < SWEEP_AGE
        except OSError:
            continue
        if d.is_dir() and d.name not in live and not fresh:
            shutil.rmtree(d, ignore_errors=True)


class Runner:
    """Исполнитель очереди правок. Один на процесс; запускается при старте сайта.
    Потоков PARALLEL_MAX, у каждого своё место (slot); работают первые parallel()."""

    def __init__(self, run=subprocess.run, pause=None):
        self._run = run
        self._pause = pause or (lambda: random.uniform(*PAUSE))
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._plock: ProcessLock | None = None
        self._antik_fails = 0
        self._ready = False          # прежний исполнитель разобран
        self._lock = threading.RLock()   # всё, что ниже, — общее для потоков
        self._rest: dict[int, list] = {}     # место → [когда закончили правку, где трогали
        #                                      VK; пауза после неё (выбирается один раз)]
        self._active: dict[int, dict] = {}   # место → аккаунт, который сейчас правят
        self._last_start = None      # когда открывали последний профиль
        # места в общем счёте открытых профилей — вместе с входами бота и проверкой
        self._slots = [profile_slots.Slots(profile_slots.WORK) for _ in range(PARALLEL_MAX)]

    def start(self) -> None:
        if any(t.is_alive() for t in self._threads):
            return
        self._stop.clear()
        self._threads = [threading.Thread(target=self._loop, args=(slot,), daemon=True,
                                          name=f"vk-edit-{slot}") for slot in range(PARALLEL_MAX)]
        for t in self._threads:
            t.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        until = time.monotonic() + timeout
        for t in self._threads:
            t.join(max(0.0, until - time.monotonic()))
        if self._plock and not any(t.is_alive() for t in self._threads):
            self._plock.release()
            self._plock = None

    def wake(self) -> None:
        self._wake.set()

    def _own(self) -> bool:
        """Очередь исполняет один процесс на базу. Заняли место — сначала разбираем,
        что оставил прежний исполнитель."""
        with self._lock:
            return self._own_locked()

    def _own_locked(self) -> bool:
        if not self._plock:
            plock = ProcessLock(Path(db.DB_PATH).parent / "vk-edit.lock")
            if not plock.acquire():
                return False
            self._plock = plock
        if self._ready:
            return True
        if script_running():
            return False             # скрипт от прежнего процесса ещё правит — ждём его
        with db.connect() as conn:
            if db.vk_edit_recover(conn):
                # оборванная правка могла трогать VK — пауза и перед следующей
                self._rest = {s: [time.monotonic(), None] for s in range(PARALLEL_MAX)}
        self._ready = True
        try:
            sweep()
        except Exception:
            pass
        return True

    def _loop(self, slot: int = 0) -> None:
        while not self._stop.is_set():
            try:
                worked = self._own() and self.run_next(slot)
            except Exception as exc:     # поток не должен умереть из-за одной правки
                print(f"[vk-edit] сбой исполнителя: {type(exc).__name__}: {exc}",
                      file=sys.stderr, flush=True)
                worked = False
            if not worked:
                self._wake.wait(POLL)
                self._wake.clear()
        self._slots[slot].drop()

    def _sleep(self, left: float) -> bool:
        """Ждать left секунд. False — сайт останавливают."""
        while left > 0:
            if self._stop.is_set():
                return False
            step = min(1.0, left)
            self._stop.wait(step)
            left -= step
        return not self._stop.is_set()

    def _pick(self, conn, slot: int) -> dict | None:
        """Следующая строка для этого места. Рядом с идущей правкой — первая, у которой
        другой прокси: иначе VK увидел бы два аккаунта с одного адреса разом."""
        if slot >= parallel(conn):
            return None
        others = [a for s, a in self._active.items() if s != slot]
        if not others:
            return db.vk_edit_next(conn)
        names = {a["name"] for a in others}
        proxies = {a["proxy"] for a in others if a["proxy"]}
        for r in db.vk_edit_queue(conn):
            if r["name"] not in names and proxy_key(r["proxy"]) not in proxies:
                return db.vk_edit_get(conn, r["id"])
        return None

    def run_next(self, slot: int = 0) -> bool:
        """Одна строка очереди. False — делать нечего: очередь пуста, место выключено или
        всё оставшееся — на прокси, который сейчас занят."""
        with self._lock, db.connect() as conn:
            row = self._pick(conn, slot)
        if not row:
            self._slots[slot].drop()
            return False
        # пауза считается от последней настоящей правки — и когда очередь на миг
        # опустела, и когда следующую строку сняли, пока ждали
        rest = self._rest.get(slot)
        if rest:
            if rest[1] is None:
                rest[1] = float(self._pause())
            left = rest[0] + rest[1] - time.monotonic()
            if left > 0:
                return self._sleep(left)     # потом перечитаем очередь
        place = None
        with self._lock:                     # выбор и начало — разом: место рядом не возьмёт
            left = self._last_start + START_GAP - time.monotonic() \
                if self._active and self._last_start is not None else 0
            if left <= 0:                    # ту же строку или строку с тем же прокси
                place = self._slots[slot].take(who=row["name"])
                if not place:
                    left = SLOT_POLL
            if place:
                try:
                    with db.connect() as conn:
                        row = self._pick(conn, slot)
                        started = bool(row) and db.vk_edit_start(conn, row["id"])
                        acc = db.get_account(conn, row["name"]) if started else None
                except BaseException:
                    place.release()
                    raise
                if not started:
                    place.release()
                    return bool(row)         # успели отменить
                place.mark(acc or row["name"])
                self._active[slot] = {"name": row["name"],
                                      "proxy": proxy_key((acc or {}).get("proxy"))}
                self._last_start = time.monotonic()
        if left > 0:
            return self._sleep(left)
        try:
            try:
                data = self._item(row, acc, slot)
            except Exception as exc:         # итог обязан быть записан
                data = {"status": "failed", "stage": "steps",
                        "message": f"сбой сайта при правке ({type(exc).__name__}) — исход "
                                   "неизвестен, проверьте профиль"}
            with self._lock, db.connect() as conn:
                db.vk_edit_finish(conn, row["id"], _answer_status(data), data)
                self._after(conn, row, data)
        finally:
            place.release()
            with self._lock:
                self._active.pop(slot, None)
        try:
            sweep()
        except Exception:
            pass
        if data.get("stage") != "preflight":
            self._rest[slot] = [time.monotonic(), None]
        return True

    def _after(self, conn, row: dict, data: dict) -> None:
        """Что делать с остатком очереди после этого аккаунта."""
        if data.get("state") == "antik":
            self._antik_fails += 1
        else:
            self._antik_fails = 0
        if self._antik_fails >= ANTIK_FAILS_STOP:
            self._antik_fails = 0
            db.vk_edit_cancel(conn, message="не сделано: антик не отвечает "
                                            f"{ANTIK_FAILS_STOP} раза подряд — проверьте его")
        elif data.get("halt"):
            why = data.get("message") or "VK притормозил правки"
            db.vk_edit_cancel(conn, batch=row["batch"],
                              message=f"не сделано: правка остановлена на «{row['name']}» — {why}")

    def _item(self, row: dict, acc: dict | None, slot: int = 0) -> dict:
        if not acc or (acc.get("status") or "") == "deleted":
            return {"status": "skipped", "stage": "preflight", "message": "аккаунта нет в панели"}
        want = norm_vk_id(acc.get("vk_id") or "")
        if not want:
            return {"status": "skipped", "stage": "preflight",
                    "message": "в панели нет ID ВК — не с чем сверить страницу"}
        params = dict(row["params"])
        if params.get("photo"):
            path = files_root() / row["batch"] / params["photo"]
            if not path.is_file():
                return {"status": "skipped", "stage": "preflight",
                        "message": "файл фото пропал — загрузите заново"}
            params["photo"] = str(path)
        payload = {"name": acc["name"], "profile_id": acc.get("profile_id") or "",
                   "cloud_id": acc.get("cloud_id") or "", "vk_id": want,
                   "steps": steps_of(row["params"]), "budget": BUDGET,
                   "run_lock": str(run_lock_path(slot)), **params}
        return self._call(payload)

    def _call(self, payload: dict) -> dict:
        cmd = [sys.executable, str(SCRIPT)]
        try:
            p = self._run(cmd, input=json.dumps(payload, ensure_ascii=True),
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=TIMEOUT, cwd=str(ROOT))
        except subprocess.TimeoutExpired as exc:
            keep_log(payload.get("name"), exc.stderr)
            return {"status": "failed", "stage": "steps",
                    "message": "скрипт не ответил вовремя и был остановлен — исход "
                               "неизвестен; профиль мог остаться открытым — проверьте "
                               "его в антике"}
        except OSError as exc:
            return {"status": "failed", "stage": "preflight",
                    "message": f"не удалось запустить скрипт: {exc}"}
        keep_log(payload.get("name"), p.stderr)
        try:
            return tg_code.parse_answer(p.stdout)
        except tg_code.CodeError:
            tail = (p.stderr or "").strip().splitlines()[-1:] or [""]
            return {"status": "failed", "stage": "steps",
                    "message": "скрипт ответил не по формату — исход неизвестен, проверьте "
                               "профиль" + (f" ({tail[0][:150]})" if tail[0] else "")}


def keep_log(name, text) -> None:
    """Ход последней правки аккаунта — рядом со снимками (logs/vk_edit/<имя>_run.txt):
    по нему видно, что было до сбоя. Перезаписывается следующей правкой."""
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    if not name or not text:
        return
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        stem = re.sub(r"[^\w\-]+", "_", f"{name}_run")[:80]
        (LOG_DIR / f"{stem}.txt").write_text(redact.secrets(text)[-200_000:], encoding="utf-8")
    except Exception:
        pass


runner = Runner()


def main(argv: list[str]) -> int:
    """python -m vk.vk_edit [1|2] — сколько профилей править сразу; без числа — показать."""
    if len(argv) > 1 or (argv and argv[0] not in [str(n + 1) for n in range(PARALLEL_MAX)]):
        print(f"Укажите число от 1 до {PARALLEL_MAX}: python -m vk.vk_edit 2")
        return 2
    with db.connect() as conn:
        if argv:
            db.set_setting(conn, PARALLEL_SETTING, argv[0], by="console")
        n = parallel(conn)
    print(f"Правка профилей VK: сразу {n}" + (" (идущие правки доделаются)" if argv else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
