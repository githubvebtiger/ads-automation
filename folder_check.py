"""Состав папки антика: кто в ней лежит, каких слотов не хватает и куда делись те, кто был.

Антик отдаёт профили с именами и папками, а панель знает только аккаунты, прошедшие через
неё. Пропажу ищем по трём следам: папка в панели, журнал аккаунта, проверки аккаунтов.
Только читает. Список профилей (сеть) получает вызывающий — до соединения с базой.
"""

import re
from collections import Counter, defaultdict

import db
import undetectable

norm = undetectable.norm_name
_SYNC = re.compile(r"^папка из антика: (?P<new>.*) \(в панели было: (?P<old>.*)\)$")


def _nat(s) -> list:
    return [(0, int(x), "") if x.isdigit() else (1, 0, x) for x in re.split(r"(\d+)", norm(s)) if x]


def slot(name) -> str:
    """«2.2.1  Имя», «2.2.1. Имя» и слитное «2.2.1Имя» → «2.2.1»; имя без номера → ""."""
    m = re.match(r"\d+(?:\.\d+)+(?!\d|\.\d)", undetectable.clean_name(name))
    return m.group(0) if m else ""


def _series(folder) -> str:
    """«[Гоблин] Демвос 2» → «[гоблин] демвос»: соседние папки одной серии."""
    return re.sub(r"\s*\d+$", "", norm(folder))


def missing_slots(by_folder: dict, folder: str) -> dict:
    """{слот: почему ждали}. Дырка в нумерации (есть 2.2.1 и 2.2.3) либо слот, который
    есть больше чем в половине соседних папок серии: так виден и пропавший последний."""
    have = {s for s in map(slot, by_folder.get(folder, ())) if s}
    out, last = {}, defaultdict(set)
    for s in have:
        head, _, n = s.rpartition(".")
        last[head].add(int(n))
    for head, ns in last.items():
        for n in range(1, max(ns)):
            if n not in ns:
                out[f"{head}.{n}"] = "дырка в нумерации"
    sisters = [f for f in by_folder if f and f != folder and _series(f) == _series(folder)
               and re.search(r"\d$", f)]
    if len(sisters) > 1:
        seen = Counter(s for f in sisters for s in {slot(n) for n in by_folder[f]} if s)
        for s, k in seen.items():
            if s not in have and k * 2 > len(sisters):
                out.setdefault(s, f"есть в соседних папках ({k} из {len(sisters)})")
    return dict(sorted(out.items(), key=lambda kv: _nat(kv[0])))


def _were_here(conn, folder: str, checked) -> dict:
    """{норм. имя: (имя, откуда знаем)} — кто числился в папке раньше."""
    want, out = norm(folder), {}

    def add(name, src):
        if name and norm(name) not in out:
            out[norm(name)] = (name, src)
    for a in db.list_accounts(conn):
        if norm(a.get("folder")) == want:
            add(a["name"], "записан в панели")
    for r in conn.execute("SELECT name, detail FROM account_log WHERE kind IN "
                          "('folder', 'folder_sync') ORDER BY id DESC"):
        d = r[1] or ""
        m = _SYNC.match(d)
        was = (m["new"], m["old"]) if m else (d[len("папка: "):],) if d.startswith("папка: ") else ()
        if want in map(norm, was):
            add(r[0], "журнал панели")
    for name, f in checked:
        if norm(f) == want:
            add(name, "проверка аккаунтов")
    return out


def report(conn, profiles, folder: str, checked=()) -> dict:
    """folder — точное название из антика; checked — [(имя, папка)] из прошлых проверок."""
    profiles = [p for p in profiles if isinstance(p, dict)]
    by_folder, by_name, by_id = defaultdict(list), defaultdict(list), {}
    for p in profiles:
        by_folder[undetectable._folder_of(p)].append(p.get("name") or "")
        by_name[norm(p.get("name"))].append(p)
        for k in ("id", "cloud_id"):
            if p.get(k):
                by_id[str(p[k])] = p
    names = sorted(by_folder.get(folder, ()), key=_nat)
    slots = {slot(n) for n in names} - {""}

    gone, same_slot = [], 0
    for key, (name, src) in _were_here(conn, folder, checked).items():
        a = db.get_account(conn, name) or {}
        live = by_name.get(key) or [p for p in (by_id.get(str(a.get(k) or ""))
                                               for k in ("profile_id", "cloud_id")) if p][:1]
        at = [undetectable._folder_of(p) for p in live]
        if folder in at:
            continue
        if slot(name) in slots:             # слот занят: сменили имя или человека, не пропажа
            same_slot += 1
            continue
        gone.append({"name": name, "slot": slot(name), "known_from": src,
                     "now": ("в папке «" + "», «".join(f or "без папки" for f in at) + "»"
                             if any(at) else "без папки" if live else "профиля в антике нет"),
                     "account": a})
    gone.sort(key=lambda g: _nat(g["name"]))

    loose = defaultdict(list)               # профили без папки с тем же номером
    for n in by_folder.get("", ()):
        loose[slot(n)].append(n)
    miss = [{"slot": s, "why": why, "was": [g["name"] for g in gone if g["slot"] == s],
             "without_folder": loose.get(s, [])}
            for s, why in missing_slots(by_folder, folder).items()]
    twins = sorted(n for n, k in Counter(slot(n) for n in names).items() if n and k > 1)
    return {"names": names, "missing": miss, "gone": gone, "same_slot": same_slot,
            "double_slots": twins}
