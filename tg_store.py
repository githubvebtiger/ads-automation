"""Файлы Telegram-аккаунтов на диске: раскладка, загрузка, перенос, удаление.

Раскладка:

    <STORAGE>/Сотрудник <chat_id>/Группа <N>/<1.2.3 Имя>/<1.2.3 Имя>.session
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
from pathlib import Path

STORAGE = Path(os.environ.get("VK_TG_STORAGE",
                              Path(__file__).parent / "storage_tg")).resolve()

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


def employee_dir(chat_id) -> Path:
    return STORAGE / safe_part(f"Сотрудник {chat_id}")


def group_dir(chat_id, number: int) -> Path:
    """Папка группы. У ничьей группы папки нет — она появляется при назначении."""
    if chat_id in (None, ""):
        raise TgStoreError("у группы нет сотрудника — папка не создаётся")
    return employee_dir(chat_id) / safe_part(f"Группа {int(number)}")


def client_dir(chat_id, number: int, name: str) -> Path:
    return group_dir(chat_id, number) / safe_part(name)


def session_file(chat_id, number: int, name: str) -> Path:
    """Путь к .session — именно его получит скрипт получения кода."""
    return file_path(client_dir(chat_id, number, name), "session")


def ensure_group(chat_id, number: int) -> Path:
    path = group_dir(chat_id, number)
    path.mkdir(parents=True, exist_ok=True)
    return path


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
    """(статус, текст проблемы) по наличию файлов."""
    have = client_files(path)
    missing = [k for k, ok in have.items() if not ok]
    if not missing:
        return "ready", ""
    return "error", "не хватает файлов: " + ", ".join(missing)


def save_client_files(chat_id, number: int, name: str,
                      files: dict[str, bytes]) -> tuple[str, str]:
    """Кладёт файлы клиента (ключи: «session» и/или «json»). Пишет во временный
    файл и переносит на место — чтобы никто не увидел полузаписанную сессию.

    Возвращает (статус, ошибка) по итоговому составу папки.
    """
    path = client_dir(chat_id, number, name)
    path.mkdir(parents=True, exist_ok=True)
    for kind, blob in files.items():
        if kind not in ("session", "json"):
            raise TgStoreError(f"неизвестный файл: {kind}")
        if len(blob) > MAX_FILE_BYTES:
            raise TgStoreError(f"файл {kind} слишком большой ({len(blob)} байт)")
        if not blob:
            raise TgStoreError(f"файл {kind} пустой")
        dst = file_path(path, kind)
        tmp = dst.with_name(dst.name + ".part")
        tmp.write_bytes(blob)
        os.replace(tmp, dst)
    return client_state(path)


def move_group(old_chat, new_chat, number: int) -> None:
    """Переносит папку группы другому сотруднику. Если папки не было (группа была
    ничья) — просто создаёт новую. Занятость номера проверяет БД, не мы."""
    dst = group_dir(new_chat, number)
    if dst.exists():
        raise TgStoreError(f"у сотрудника уже есть папка «Группа {number}»")
    if old_chat in (None, ""):
        ensure_group(new_chat, number)
        return
    src = group_dir(old_chat, number)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not src.exists():
        ensure_group(new_chat, number)
        return
    shutil.move(str(src), str(dst))


def delete_group(chat_id, number: int) -> None:
    """Убирает папку группы со всем содержимым — в корзину, а не насовсем.

    Сессия это полный доступ к аккаунту: один неверный клик не должен быть
    необратимым. Корзину чистим руками, когда точно не жалко.
    """
    if chat_id in (None, ""):
        return
    src = group_dir(chat_id, number)
    if src.exists():
        _to_trash(src, f"Сотрудник {chat_id} Группа {number}")


def delete_client(chat_id, number: int, name: str) -> None:
    if chat_id in (None, ""):
        return
    src = client_dir(chat_id, number, name)
    if src.exists():
        _to_trash(src, f"Сотрудник {chat_id} Группа {number} {name}")


def _to_trash(src: Path, label: str) -> None:
    trash = STORAGE / "_deleted"
    trash.mkdir(parents=True, exist_ok=True)
    dst = trash / safe_part(label)
    n = 1
    while dst.exists():                     # два удаления подряд не затирают друг друга
        dst = trash / safe_part(f"{label} ({n})")
        n += 1
    shutil.move(str(src), str(dst))


def scan_group(chat_id, number: int) -> list[dict]:
    """Что реально лежит в папке группы: [{name, status, error}]. Нужно, чтобы
    сверить диск с базой (файлы могли положить руками, минуя сайт)."""
    if chat_id in (None, ""):
        return []
    path = group_dir(chat_id, number)
    if not path.is_dir():
        return []
    out = []
    for child in sorted(path.iterdir()):
        if not child.is_dir():
            continue
        status, error = client_state(child)
        out.append({"name": child.name, "status": status, "error": error})
    return out
