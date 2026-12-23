"""«Взять имя из антика»: профиль переименовали в антике — меняем имя и в панели.

Имя — ключ записи, поэтому раньше его было не поменять: панель искала «Валерия», профиль
уже назывался «Роман», и замена вставала с «проверьте профиль в антике» (2026-12).

plan() только показывает, что поменяется; take() меняет ровно те пары, которые человек
увидел и подтвердил. Список профилей (сеть) читает вызывающий — до транзакции.
"""

import re
from collections import Counter, defaultdict

import db
import manual_hold
import undetectable
from sync_profiles import CONFLICT_STATUS, IDLE_STATUSES

# Статусы, при которых запись никто не держит в работе. Остальные (вход, повтор, капча,
# пауза поверх входа) — нет: идущий вход записал бы итог на прежнее имя, в никуда.
FREE_STATUSES = IDLE_STATUSES | {CONFLICT_STATUS, "requested", "retry_exhausted",
                                 "password_locked", "vk_blocked"}


def clean(name) -> str:
    """Имя без лишних пробелов: «12.4.3  Михаил» → «12.4.3 Михаил»."""
    return " ".join(str(name or "").split())


def _code(name) -> str:
    m = re.match(r"\d+(?:\.\d+)+(?=\s|$)", clean(name))
    return m[0] if m else ""


def _busy(a: dict, editing: set, held: set) -> str:
    """Почему запись сейчас не переименовать; "" — можно."""
    action, status = (a.get("action") or "").strip(), (a.get("status") or "").strip()
    if "delete" in (action, (a.get("held_action") or "").strip()):
        return "аккаунт ждёт удаления — с верным именем профиль в антике сразу удалится"
    if a["name"] in editing:
        return "идёт или ждёт очереди правка страницы VK"
    if a["name"] in held:
        return "профиль открыт вручную"
    if (action and status != CONFLICT_STATUS) or \
            not (status in FREE_STATUSES or status.startswith("error_final")):
        return "аккаунт сейчас в работе — повторите, когда закончится"
    return ""


def plan(conn, profiles, names=None) -> dict:
    """{"rename": [{name, new, resumes}], "skipped": [{name, new, why}], "same": [имена]}.
    names=None — все аккаунты: тогда в skipped только те, чьё имя расходится. resumes —
    после переименования остановленная замена продолжится сама.

    Свой профиль — по id из базы. Панель id не помнит (аккаунт завели списком) — по номеру
    в той же папке, если такой профиль там один и отчество то же.

    drops — пустые записи-дубли под новым именем (заявку на имя с другим числом пробелов
    отменили, см. db.is_blank): при переименовании они убираются, иначе имя занято."""
    norm = undetectable.norm_name
    profiles = [p for p in profiles or [] if isinstance(p, dict) and clean(p.get("name"))]
    by_id = {str(p[k]): p for k in ("cloud_id", "id") for p in profiles if p.get(k)}
    by_name = {norm(p["name"]): p for p in profiles}
    by_place = defaultdict(list)
    for p in profiles:
        by_place[_code(p["name"]), norm(undetectable._folder_of(p))].append(p)

    rows = db.list_accounts(conn)
    alive = [a for a in rows if not db.is_removed(a)]
    owners = Counter(i for a in alive for i in {str(a[k]) for k in ("profile_id", "cloud_id")
                                                if a.get(k)})
    taken = defaultdict(list)
    for a in rows:
        taken[norm(a["name"])].append(a)
    editing, held = db.vk_edit_busy(conn), manual_hold.held()
    wanted = None if names is None else {norm(n) for n in names if norm(n)}

    rename, skipped, same = [], [], []
    for a in alive:
        name = a["name"]
        if wanted is not None and norm(name) not in wanted:
            continue
        say = lambda why, new="": skipped.append({"name": name, "new": new, "why": why})  # noqa: E731,B023
        ids = [str(a[k]) for k in ("profile_id", "cloud_id") if a.get(k)]
        own = next((by_id[i] for i in ids if i in by_id), None)
        p = by_name.get(norm(name)) or own
        if not p and not ids and _code(name) and clean(a.get("folder")):
            near = by_place.get((_code(name), norm(a["folder"])), [])
            if len(near) == 1 and norm(near[0]["name"]).split()[-1] == norm(name).split()[-1]:
                p = near[0]
        if not p:
            if wanted is not None:
                say("профиль этого аккаунта в антике не нашёлся")
            continue
        new = clean(p["name"])
        if new == name:
            same.append(name)
            continue
        pid = {str(p[k]) for k in ("id", "cloud_id") if p.get(k)}
        others = [o for o in taken[norm(new)] if o["name"] != name]
        drops = [o["name"] for o in others if db.is_blank(o) and o["name"] not in editing | held]
        others = [o for o in others if o["name"] not in drops]
        if norm(new) != norm(name) and (not _code(name) or _code(new) != _code(name)):
            say("номер другой — профиль могли отдать другому аккаунту", new)
        elif others:
            say(f"в панели уже есть запись «{others[0]['name']}»"
                + (" (удалённая)" if db.is_removed(others[0]) else ""), new)
        elif any(owners[i] > (i in ids) for i in pid):
            say("этот профиль привязан в панели и к другому аккаунту", new)
        elif (why := _busy(a, editing, held)):
            say(why, new)
        else:
            rename.append({"name": name, "new": new,
                           "resumes": a.get("status") == CONFLICT_STATUS,
                           **({"drops": drops} if drops else {})})
    twice = {n for n, c in Counter(norm(r["new"]) for r in rename).items() if c > 1}
    for r in [r for r in rename if norm(r["new"]) in twice]:
        rename.remove(r)
        skipped.append({"name": r["name"], "new": r["new"],
                        "why": "так же назвался бы ещё один аккаунт"})
    if wanted is not None:
        known = {norm(a["name"]) for a in alive}
        skipped += [{"name": n, "new": "", "why": "в панели такого аккаунта нет"}
                    for n in dict.fromkeys(names) if norm(n) and norm(n) not in known]
    return {"rename": rename, "skipped": skipped, "same": same}


def take(conn, profiles, pairs, by: str = "") -> dict:
    """pairs — [(имя в панели, новое имя)], как их показал plan(). Всё проверяется заново:
    с тех пор профиль могли переименовать ещё раз или взять аккаунт в работу."""
    pairs = {str(n): clean(new) for n, new in pairs}
    db.lock_writes(conn)                 # бот не начнёт вход между проверкой и записью
    got = plan(conn, profiles, list(pairs))
    done, skipped = [], [s for s in got["skipped"] if s["name"] in pairs]
    for r in got["rename"]:
        if r["name"] not in pairs:
            continue
        if r["new"] != pairs[r["name"]]:
            skipped.append({"name": r["name"], "new": r["new"],
                            "why": "имя в антике уже другое — посмотрите список ещё раз"})
            continue
        for twin in r.get("drops", ()):
            db.delete_account(conn, twin)       # её история перейдёт к этому аккаунту
        db.rename_account(conn, r["name"], r["new"])
        db.log_event(conn, r["new"], "note", f"имя взято из антика, раньше — «{r['name']}»"
                     + (f" ({by})" if by else ""))
        done.append(r)
    return {"renamed": done, "skipped": skipped, "same": [n for n in got["same"] if n in pairs]}
