"""Папки антика в разделе Telegram: какие показывать и чьи в них аккаунты.

Аккаунт Telegram живёт в двух местах: профиль — в папке антика, файлы сессии — на
сайте (tg_store). Связывает их наименование: по нему же вход в антике ищет профиль
(ops/tg_antik.py). Папки Telegram узнаём по «ТГ» в названии; остальные добавляет и
лишние убирает человек. Список общий для всех.

Здесь нет ни сети, ни диска: список профилей и записи приносит вызывающий.
"""

from __future__ import annotations

import json
import re

from core import db, undetectable

SETTING = "tg_antik_folders"
_HINT = re.compile(r"telegram|телеграм|(?<![^\W\d_])(?:тг|tg)(?![^\W\d_])", re.IGNORECASE)


def looks_tg(name: str) -> bool:
    """Папка Telegram по названию: «ТГ 1», «[Нокс] ТГ», «Telegram Альва»."""
    return bool(_HINT.search(name or ""))


def _saved(conn) -> dict[str, list[str]]:
    """Ручная правка списка: add — добавленные, hide — убранные из найденных по названию."""
    try:
        got = json.loads(db.get_setting(conn, SETTING) or "{}")
    except ValueError:
        got = {}
    if not isinstance(got, dict):
        got = {}
    return {k: [n for n in got.get(k) or [] if isinstance(n, str)]
            if isinstance(got.get(k), list) else [] for k in ("add", "hide")}


def shown(conn, have=()) -> list[str]:
    """Папки, которые показывает раздел: с «ТГ» в названии — сами (have — что есть в
    антике), плюс добавленные вручную, минус убранные. "" — профили без папки."""
    s = _saved(conn)
    auto = [n for n in have if looks_tg(n) and n not in s["hide"]]
    return list(dict.fromkeys([*auto, *s["add"]]))


def change(conn, add=(), remove=(), forget=(), by: str = "") -> None:
    """Правит список раздела (в самом антике ничего не меняется). remove — убрать и не
    показывать, даже если подходит по названию; forget — папки больше нет (переименовали):
    новая с тем же названием появится как обычно."""
    s = _saved(conn)
    out = {*remove, *forget}
    s["hide"] = [n for n in dict.fromkeys([*s["hide"], *filter(looks_tg, remove)])
                 if n not in set(add) and n not in set(forget)]
    # подходящую по названию вручную не записываем: исчезнет в антике — уйдёт и отсюда
    s["add"] = [n for n in dict.fromkeys([*s["add"], *add]) if n not in out and not looks_tg(n)]
    db.set_setting(conn, SETTING, json.dumps(s, ensure_ascii=False), by=by)


def by_name(clients) -> dict[str, list[dict]]:
    """Аккаунты сайта по наименованию, записанному как в антике (norm_name)."""
    out: dict[str, list[dict]] = {}
    for c in clients:
        out.setdefault(undetectable.norm_name(c["name"]), []).append(c)
    return out


def pick(same: list[dict], folder: str) -> dict | None:
    """Аккаунт сайта для профиля. Одноимённых несколько (у разных сотрудников) — берём
    того, чья папка (ник есть в её названии, как и везде в панели); не решается — None:
    код чужого аккаунта хуже, чем никакого."""
    if len(same) > 1:
        same = [c for c in same if c.get("group_owner") and c["group_owner"] in folder.lower()]
    return same[0] if len(same) == 1 else None


def rows(profiles, clients, folder: str, vk_names=frozenset()) -> list[dict]:
    """Строки папки: [{profile, client | None, error, vk}]. profiles — уже этой папки."""
    known, seen = by_name(clients), {}
    for p in profiles:
        key = undetectable.norm_name(p.get("name"))
        seen[key] = seen.get(key, 0) + 1
    out = []
    for p in profiles:
        key = undetectable.norm_name(p.get("name"))
        same, client, error = known.get(key) or [], None, ""
        if seen[key] > 1:
            error = "в этой папке несколько профилей с таким наименованием — оставьте один"
        else:
            client = pick(same, folder)
            if same and not client:
                who = ", ".join(sorted({c.get("group_owner") or "без сотрудника" for c in same}))
                error = f"аккаунт с таким наименованием есть у нескольких сотрудников: {who}"
        out.append({"profile": p, "client": client, "error": error, "vk": key in vk_names})
    return out
