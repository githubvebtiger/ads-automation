"""Файлы Telegram-аккаунтов на диске: раскладка, загрузка, перенос, удаление.

Раскладка:

    <STORAGE>/Сотрудник <ник>/Группа <N> - <название>/<1.2.3 Имя>/<1.2.3 Имя>.session
                                                                     /<1.2.3 Имя>.json

Имена файлов повторяют имя клиента, а не фиксированные «session» и «json» из ТЗ:
скрипт получения кода ищет сессию как <имя>.session и конфиг рядом как <имя>.json,
и на безрасширенной паре просто не находит файлы. Своя папка на клиента при этом
остаётся — по ней удобно переносить и удалять аккаунт целиком.

Почему так, а не «всё в одну кучу с именем-ключом»: папку сотрудника целиком видно
глазами, её можно скопировать, перенести и забэкапить — а при разборе инцидента
сразу понятно, чьё это.

Главное правило: **путь собирается только здесь**, из данных БД. Из браузера
приходят идентификаторы (id группы, id клиента) и содержимое файлов, но никогда не
путь и не имя папки — иначе `..\\` в имени увёл бы запись куда угодно.

Файлы сессий это полный доступ к аккаунту, поэтому STORAGE намеренно лежит ВНЕ
webapp/ (оттуда раздаётся статика) и наружу не отдаётся ни одним эндпоинтом.
"""

from __future__ import annotations

import os
import re
import shutil
import time
from pathlib import Path
from urllib.parse import quote

from tg import tg_config
from core.paths import ROOT

STORAGE = Path(os.environ.get("VK_TG_STORAGE",
                              ROOT / "storage_tg")).resolve()

# Имя клиента: три числа через точку, затем имя. Первое число — клиент/проект,
# второе — ГРУППА (по нему раскладываем), третье — порядковый номер внутри группы.
NAME_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:\s+(.*))?$")

# Что принимаем на загрузку. Расширения фиксированы: пара «сессия + конфиг».
SESSION_EXT = ".session"
JSON_EXT = ".json"
# Потолок на файл. Сессия весит десятки килобайт, конфиг — единицы; мегабайт это
# уже «что-то не то», и лучше отказать, чем забить диск.
MAX_FILE_BYTES = 5 * 1024 * 1024

_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class TgStoreError(Exception):
    """Ошибка работы с хранилищем, которую можно показать пользователю."""


def safe_part(value: str) -> str:
    """Один сегмент пути: не содержит разделителей, не заканчивается точкой/пробелом.

    Запрещённые символы именно ОТКЛОНЯЕМ, а не вычищаем: если тихо выбросить из
    имени слэши, «1.2.3 Имя/../x» превратится в осмысленно выглядящую, но чужую
    папку. Пусть лучше загрузка упадёт с понятной ошибкой.

    Хвостовые точки и пробелы срезаем — их Windows не разрешает в именах, и это
    правка косметическая, а не подмена имени.
    """
    raw = (value or "").strip()
    if _BAD_CHARS.search(raw):
        raise TgStoreError(f"недопустимые символы в имени: {value!r}")
    cleaned = raw.rstrip(" .")
    if not cleaned or set(cleaned) <= {"."}:
        raise TgStoreError(f"недопустимое имя: {value!r}")
    return cleaned


def parse_name(raw: str) -> tuple[str, int]:
    """«1.2.3 Имя» → (нормализованное имя, номер группы). Иначе TgStoreError."""
    name = (raw or "").strip()
    m = NAME_RE.match(name)
    if not m:
        raise TgStoreError(f"неверный формат наименования: {raw!r} "
                           "(ожидается «1.2.3 Имя клиента»)")
    if not (m.group(4) or "").strip():
        raise TgStoreError(f"не указано имя клиента: {raw!r}")
    return name, int(m.group(2))


def employee_dir(owner) -> Path:
    """Папка сотрудника подписана его НИКОМ — тем же, что в названиях папок ВК."""
    return STORAGE / safe_part(f"Сотрудник {owner}")


def group_folder_name(number: int, title: str = "") -> str:
    """«Группа 4» или «Группа 4 - Рилликс».

    Номер остаётся в имени всегда: по нему сопоставляются аккаунты (второе число
    в «1.4.1 Иван»), и папка без номера читалась бы хуже, а не лучше. Разделитель —
    обычный дефис: двоеточие и слэш в именах папок Windows запрещает.
    """
    t = (title or "").strip()
    return safe_part(f"Группа {int(number)}" + (f" - {t}" if t else ""))


def group_dir(owner, number: int, title: str = "") -> Path:
    """Папка группы. У ничьей группы папки нет — она появляется при назначении."""
    if owner in (None, ""):
        raise TgStoreError("у группы нет сотрудника — папка не создаётся")
    return employee_dir(owner) / group_folder_name(number, title)


def client_dir(owner, number: int, name: str, title: str = "") -> Path:
    return group_dir(owner, number, title) / safe_part(name)


def session_file(owner, number: int, name: str, title: str = "") -> Path:
    """Путь к .session — именно его получит скрипт получения кода."""
    return file_path(client_dir(owner, number, name, title), "session")


def ensure_group(owner, number: int, title: str = "") -> Path:
    path = group_dir(owner, number, title)
    path.mkdir(parents=True, exist_ok=True)
    return path


def rename_group(owner, number: int, old_title: str, new_title: str) -> None:
    """Переименовывает папку пачки под новое название.

    Переносить нечего (группа ничья или папки ещё нет) — молча выходим: запись в
    БД и так верна, а папка появится сразу с новым именем.
    """
    if owner in (None, ""):
        return
    src = group_dir(owner, number, old_title)
    dst = group_dir(owner, number, new_title)
    if src == dst or not src.exists():
        return
    if dst.exists():
        raise TgStoreError(f"папка «{dst.name}» уже есть")
    shutil.move(str(src), str(dst))


def file_path(client_path: Path, kind: str) -> Path:
    """Путь к файлу клиента: <папка>/<имя папки>.session (или .json).

    Имя файла берём из имени папки — так пара всегда согласована, и скрипту
    достаточно передать один путь, конфиг он найдёт рядом сам.
    """
    ext = SESSION_EXT if kind == "session" else JSON_EXT
    return client_path / (client_path.name + ext)


def client_files(path: Path) -> dict[str, bool]:
    """Что есть у клиента на диске."""
    return {kind: file_path(path, kind).is_file() for kind in ("session", "json")}


def client_state(path: Path) -> tuple[str, str]:
    """(статус, текст проблемы): есть ли оба файла и годен ли JSON для работы.

    JSON проверяем сразу, а не при первом запросе кода: о пустом языке или битом
    прокси лучше узнать в момент загрузки, пока файл под рукой.
    """
    have = client_files(path)
    missing = [k for k, ok in have.items() if not ok]
    if missing:
        return "error", "не хватает файлов: " + ", ".join(missing)
    try:
        found = tg_config.problems(tg_config.read(file_path(path, "json")))
    except tg_config.ConfigError as exc:
        return "error", str(exc)
    return ("error", "; ".join(found)) if found else ("ready", "")


def save_client_files(owner, number: int, name: str, files: dict[str, bytes],
                      title: str = "") -> tuple[str, str]:
    """Кладёт файлы клиента (ключи: «session» и/или «json»). Пишет во временный
    файл и переносит на место — чтобы никто не увидел полузаписанную сессию.

    Возвращает (статус, ошибка) по итоговому составу папки.
    """
    for kind, blob in files.items():        # сначала всё проверяем, потом трогаем диск
        if kind not in ("session", "json"):
            raise TgStoreError(f"неизвестный файл: {kind}")
        if len(blob) > MAX_FILE_BYTES:
            raise TgStoreError(f"файл {kind} слишком большой ({len(blob)} байт)")
        if not blob:
            raise TgStoreError(f"файл {kind} пустой")
    path = client_dir(owner, number, name, title)
    path.mkdir(parents=True, exist_ok=True)
    if "session" in files:
        # Сессию заменяют руками — недоставленная новая от пересоздания (если она
        # была) больше не должна встать поверх загруженной. Откладываем, не удаляем.
        try:
            shelve_new(path)
        except OSError as exc:
            raise TgStoreError(f"не удалось отложить недоделанное пересоздание: {exc}") from None
    for kind, blob in files.items():
        dst = file_path(path, kind)
        tmp = dst.with_name(dst.name + ".part")
        tmp.write_bytes(blob)
        os.replace(tmp, dst)
    # Поле под другим названием (system_lang_code вместо system_lang_pack) дописываем
    # сразу — тогда тот же файл пройдёт и в сторонних программах.
    tg_config.fill_file_quiet(file_path(path, "json"))
    return client_state(path)


def move_group(old_owner, new_owner, number: int, title: str = "") -> None:
    """Переносит папку группы другому сотруднику. Если папки не было (группа была
    ничья) — просто создаёт новую. Занятость номера проверяет БД, не мы. Ничьей группе
    не мешает пустая папка — она остаётся, когда сотрудника с группы снимают."""
    dst = group_dir(new_owner, number, title)
    if dst.exists() and not (old_owner in (None, "") and _drop_empty(dst)):
        raise TgStoreError(f"у сотрудника уже есть папка «{dst.name}»")
    if old_owner in (None, ""):
        ensure_group(new_owner, number, title)
        return
    src = group_dir(old_owner, number, title)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not src.exists():
        ensure_group(new_owner, number, title)
        return
    shutil.move(str(src), str(dst))


def move_client(src: Path, dst: Path) -> None:
    """Переносит папку аккаунта (вместе с её копиями) в группу другого сотрудника.
    Пути — от client_dir. Поверх существующей папки не кладём: там чужая сессия."""
    if not src.is_dir():
        raise TgStoreError("файлов аккаунта нет на месте")
    if dst.exists() and not _drop_empty(dst):
        raise TgStoreError(f"у сотрудника уже есть папка «{dst.name}»")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))


def _drop_empty(path: Path) -> bool:
    try:
        path.rmdir()                  # непустую папку rmdir не удаляет
        return True
    except OSError:
        return False


def adopt_group(owner, number: int, names, title: str = "") -> bool:
    """Ничья группа, у которой есть аккаунты: сотрудника с неё сняли, а файлы остались в
    его папке. Находит их у owner и ставит на место под текущим названием (пока группа
    была ничьей, её могли переименовать). False — файлов этой группы у него нет."""
    dst, base = group_dir(owner, number, title), group_folder_name(number)
    home = employee_dir(owner)
    for path in sorted(home.iterdir()) if home.is_dir() else []:
        if path.name != base and not path.name.startswith(base + " - "):
            continue
        if not any(any(client_files(path / safe_part(n)).values()) for n in names):
            continue
        if path != dst:
            if dst.exists() and not _drop_empty(dst):
                raise TgStoreError(f"у сотрудника уже есть папка «{dst.name}»")
            shutil.move(str(path), str(dst))
        return True
    return False


def delete_group(owner, number: int, title: str = "") -> None:
    """Убирает папку группы со всем содержимым — в корзину, а не насовсем.

    Сессия это полный доступ к аккаунту: один неверный клик не должен быть
    необратимым. Корзину чистим руками, когда точно не жалко.
    """
    if owner in (None, ""):
        return
    src = group_dir(owner, number, title)
    if src.exists():
        _to_trash(src, f"Сотрудник {owner} {src.name}")


def delete_client(owner, number: int, name: str, title: str = "") -> None:
    if owner in (None, ""):
        return
    src = client_dir(owner, number, name, title)
    if src.exists():
        _to_trash(src, f"Сотрудник {owner} Группа {number} {name}")


def _to_trash(src: Path, label: str) -> None:
    trash = STORAGE / "_deleted"
    trash.mkdir(parents=True, exist_ok=True)
    dst = trash / safe_part(label)
    n = 1
    while dst.exists():                     # два удаления подряд не затирают друг друга
        dst = trash / safe_part(f"{label} ({n})")
        n += 1
    shutil.move(str(src), str(dst))


def scan_group(owner, number: int, title: str = "") -> list[dict]:
    """Что реально лежит в папке группы: [{name, status, error}]. Нужно, чтобы
    сверить диск с базой (файлы могли положить руками, минуя сайт)."""
    if owner in (None, ""):
        return []
    path = group_dir(owner, number, title)
    if not path.is_dir():
        return []
    out = []
    for child in sorted(path.iterdir()):
        if not child.is_dir():
            continue
        status, error = client_state(child)
        out.append({"name": child.name, "status": status, "error": error})
    return out


# --- резервные копии перед изменяющей операцией -----------------------------------

BACKUP_DIR = "_backup"
BACKUP_KEEP = 5


def backup_client(client_path: Path, keep: int = BACKUP_KEEP) -> Path:
    """Копирует файлы аккаунта (сессия, JSON) в <папка аккаунта>/_backup/<время>/.

    Зовётся ДО любой операции, которая меняет аккаунт или его файлы: что бы ни
    случилось дальше, прежние сессия и JSON (с прежним паролем 2FA) лежат рядом.
    Копия едет вместе с папкой аккаунта при переносе и удалении. Храним самую
    первую копию (файлы, какими они пришли, до любых наших правок) и последние
    `keep - 1` — сессия весит десятки килобайт, диск это не съест.

    Не получилось скопировать — TgStoreError: без копии аккаунт трогать нельзя.
    """
    client_path = Path(client_path)
    session, cfg = file_path(client_path, "session"), file_path(client_path, "json")
    if not session.is_file() or not cfg.is_file():
        raise TgStoreError("нечего копировать: нет файла сессии или JSON")
    root = client_path / BACKUP_DIR
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dst, n = root / stamp, 1
    while dst.exists():                     # две операции в одну секунду
        dst = root / f"{stamp}-{n}"
        n += 1
    try:
        dst.mkdir(parents=True)
        for src in (session, cfg, session.with_name(session.name + "-journal")):
            if src.is_file():
                shutil.copy2(src, dst / src.name)
        # Копия, которая не читается, хуже её отсутствия: сверяем размер.
        for src in (session, cfg):
            if (dst / src.name).stat().st_size != src.stat().st_size:
                raise OSError(f"копия {src.suffix} не совпала по размеру")
    except OSError as exc:
        shutil.rmtree(dst, ignore_errors=True)
        raise TgStoreError(f"не удалось сделать резервную копию файлов: {exc}") from None
    old = sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name)
    if keep > 1 and len(old) > keep:
        for extra in old[1:len(old) - (keep - 1)]:
            shutil.rmtree(extra, ignore_errors=True)
    return dst

# --- замена сессии на новую (пересоздание) ---------------------------------------
# Новая сессия создаётся НЕ на месте старой, а в подпапке `_new` аккаунта: пока она
# не проверена, прежние файлы никто не трогает. Готовность отмечает файл-метка
# `_new/ready` — он появляется, когда новая сессия вошла в аккаунт, проверена и
# записана на диск. С этого момента установка новой пары на место старой — только
# перенос файлов, и его может довести до конца кто угодно: finish_swap зовётся при
# каждом обращении к аккаунту (tg_common.hold_session). Оборвись скрипт между
# «старую сессию завершили» и «новую положили на место» — аккаунт не потерян.

NEW_DIR = "_new"
OLD_DIR = "_old"
READY = "ready"


def new_dir(client_path: Path) -> Path:
    return Path(client_path) / NEW_DIR


def new_file(client_path: Path, kind: str) -> Path:
    """Путь к файлу будущей сессии: <папка аккаунта>/_new/<имя>.session (или .json)."""
    client_path = Path(client_path)
    return new_dir(client_path) / file_path(client_path, kind).name


def swap_ready(client_path: Path) -> bool:
    """Ждёт ли аккаунт установки новой сессии (метка на месте)."""
    return (new_dir(client_path) / READY).is_file()


def session_key_ok(path: Path) -> bool:
    """Есть ли в файле сессии ключ авторизации. Читаем файл как базу SQLite, ничего
    не меняя: пустая или недописанная сессия на место рабочей встать не должна."""
    import sqlite3
    path = Path(path)
    if not path.is_file() or path.stat().st_size <= 0:
        return False
    try:
        # Путь экранируем: «#» и «%» в имени аккаунта для адреса file: — служебные.
        conn = sqlite3.connect("file:" + quote(path.as_posix(), safe="/:") + "?mode=ro",
                               uri=True, timeout=5)
        try:
            row = conn.execute("SELECT auth_key FROM sessions LIMIT 1").fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    return bool(row and row[0])


def mark_ready(client_path: Path) -> None:
    """Новая сессия проверена — её можно ставить на место. TgStoreError, если в
    `_new` нет полной пары или в сессии нет ключа."""
    session, cfg = new_file(client_path, "session"), new_file(client_path, "json")
    if not session_key_ok(session):
        raise TgStoreError("файл новой сессии не записался или в нём нет ключа")
    try:
        tg_config.load(cfg)
    except tg_config.ConfigError as exc:
        raise TgStoreError(f"JSON новой сессии не годится: {exc}") from None
    try:
        (new_dir(client_path) / READY).write_text(time.strftime("%Y-%m-%d %H:%M:%S"),
                                                  encoding="utf-8")
    except OSError as exc:
        raise TgStoreError(f"не удалось отметить новую сессию готовой: {exc}") from None


def _stamp_dir(root: Path, suffix: str = "") -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S") + suffix
    dst, n = root / stamp, 1
    while dst.exists():
        dst = root / f"{stamp}-{n}"
        n += 1
    return dst


def drop_new(client_path: Path) -> None:
    """Убирает недоделанную новую сессию (в аккаунт она не вошла)."""
    shutil.rmtree(new_dir(client_path), ignore_errors=True)


def shelve_new(client_path: Path) -> Path | None:
    """Откладывает содержимое `_new` в `_old/<время>-new`: в нём может быть вошедшая
    в аккаунт сессия, и удалить её значило бы оставить вход без файла."""
    src = new_dir(client_path)
    if not src.is_dir():
        return None
    dst = _stamp_dir(Path(client_path) / OLD_DIR, "-new")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    return dst


def finish_swap(client_path: Path) -> bool:
    """Ставит готовую новую сессию (см. mark_ready) на место прежней. False — ставить
    нечего. Вызывать, только держа замок на аккаунт.

    Прежний файл сессии к этому моменту обычно уже удалён: выход из сессии стирает
    его. Если он ещё лежит — значит, выйти не удалось или не успели, сессия может
    быть жива, и её файл вместе с её JSON уезжает в `_old/<время>`, а не затирается.

    Каждый шаг можно повторить: оборвись перенос посередине, следующий вызов
    продолжит с того же места — метка снимается последней.
    """
    client_path = Path(client_path)
    if not swap_ready(client_path):
        return False
    session, cfg = file_path(client_path, "session"), file_path(client_path, "json")
    new_session, new_cfg = new_file(client_path, "session"), new_file(client_path, "json")
    try:
        if new_session.is_file():
            if not session_key_ok(new_session):
                raise TgStoreError("в файле новой сессии нет ключа — на место прежней "
                                   "он не поставлен")
            if session.is_file():
                keep = _stamp_dir(client_path / OLD_DIR)
                keep.mkdir(parents=True)
                if cfg.is_file() and new_cfg.is_file():   # JSON ещё прежний
                    shutil.copy2(cfg, keep / cfg.name)
                journal = session.with_name(session.name + "-journal")
                if journal.is_file():
                    shutil.move(str(journal), str(keep / journal.name))
                shutil.move(str(session), str(keep / session.name))
        if new_cfg.is_file():
            os.replace(new_cfg, cfg)
        if new_session.is_file():
            os.replace(new_session, session)
        shutil.rmtree(new_dir(client_path), ignore_errors=True)
    except OSError as exc:
        raise TgStoreError(f"не удалось поставить новую сессию на место: {exc}") from None
    return True
