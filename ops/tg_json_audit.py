"""Сверка JSON уже загруженных Telegram-аккаунтов с правилами сайта.

Сайт проверяет JSON при загрузке, но аккаунты, загруженные раньше, этой проверки не
проходили. Скрипт показывает, что с ними: кому нужно дописать название поля
(`system_lang_pack` рядом с `system_lang_code` и т.п.), а у кого JSON для работы не
годится и почему.

По умолчанию НИЧЕГО НЕ МЕНЯЕТ — только считает. Запуск на сервере:

    python ops\\tg_json_audit.py              # сводка
    python ops\\tg_json_audit.py --list       # то же и поимённо
    python ops\\tg_json_audit.py --apply      # дописать поля и обновить статусы на сайте

`--apply` только дописывает недостающие названия в JSON (существующие поля не
трогает) и приводит статус аккаунта на сайте к тому, что реально лежит на диске.
Аккаунты, над которыми сейчас идёт фоновая задача, он не трогает; файл, занятый в
этот момент сайтом (у аккаунта берут код), останется как был и попадёт в строку
«не удалось записать» — тогда просто запустите ещё раз позже.
Сессии, пароли и прокси скрипт не печатает.
"""

from __future__ import annotations

import os
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db            # noqa: E402
from tg import tg_config     # noqa: E402
from tg import tg_store      # noqa: E402

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass


def audit(conn, apply: bool = False) -> dict:
    """Проходит по аккаунтам из базы. Возвращает сводку; при apply — ещё и правит."""
    out = {"total": 0, "clean": 0, "no_owner": 0,
           "to_fill": [],        # (аккаунт, [названия полей])
           "broken": [],         # (аккаунт, причина)
           "status_changes": [],  # (аккаунт, было, станет)
           "odd": [],            # (аккаунт, что подозрительно) — работать не мешает
           "write_failed": [],   # (аккаунт, почему) — при apply файл записать не вышло
           "busy": 0,            # идёт фоновая задача — при apply не трогали
           "systems": Counter(),  # sdk из JSON: от него зависит пересоздание сессий
           "apps": Counter(),     # app_id из JSON
           "fields": Counter()}
    busy = db.tg_busy_clients(conn)
    for g in db.tg_groups(conn):
        owner, number, title = g.get("owner"), g["number"], g.get("title") or ""
        for c in db.tg_clients(conn, g["id"]):
            out["total"] += 1
            label = f"{owner or '—'} / группа {number} / {c['name']}"
            if not owner:                       # у ничьей группы нет папки
                out["no_owner"] += 1
                continue
            folder = tg_store.client_dir(owner, number, c["name"], title)
            json_path = tg_store.file_path(folder, "json")
            try:
                raw = tg_config.read(json_path)
                add = sorted(tg_config.additions(raw))
                out["odd"] += [(label, w) for w in tg_config.warnings(raw)]
                out["systems"][str(raw.get("sdk") or "—").strip()[:40] or "—"] += 1
                out["apps"][str(raw.get("app_id", raw.get("api_id", "—")))[:20]] += 1
            except tg_config.ConfigError:
                add = []
            if apply and c["id"] in busy:        # файл сессии сейчас открыт скриптом
                out["busy"] += 1
                continue
            if add:
                written = True
                if apply:
                    try:
                        tg_config.fill_file(json_path)
                    except (tg_config.ConfigError, OSError, ValueError) as exc:
                        written = False
                        out["write_failed"].append((label, type(exc).__name__))
                if written:
                    out["to_fill"].append((label, add))
                    out["fields"].update(add)
            status, error = tg_store.client_state(folder)
            if status != "ready":
                out["broken"].append((label, error))
            elif not add:
                out["clean"] += 1
            was = (c.get("status") or "", c.get("error") or "")
            if was != (status, error):
                out["status_changes"].append((label, was[0], status))
                if apply:
                    db.tg_upsert_client(conn, g["id"], c["name"], status, error)
    return out


def report(res: dict, apply: bool, names: bool) -> str:
    done = "дописано" if apply else "нужно дописать"
    lines = [
        f"Аккаунтов в базе: {res['total']}",
        f"  в порядке, менять нечего: {res['clean']}",
        f"  {done} названия полей: {len(res['to_fill'])}",
    ]
    for field, n in sorted(res["fields"].items()):
        lines.append(f"      {field}: {n}")
    lines.append(f"  JSON не годится для работы: {len(res['broken'])}")
    for reason, n in Counter(r for _, r in res["broken"]).most_common():
        lines.append(f"      {n} × {reason}")
    if res["write_failed"]:
        lines.append(f"  не удалось записать (файл занят?): {len(res['write_failed'])}")
    if res["busy"]:
        lines.append(f"  пропущено — идёт фоновая задача: {res['busy']}")
    if res["odd"]:
        lines.append(f"  работают, но в JSON тип приложения вместо языка: {len(res['odd'])}")
    if res["no_owner"]:
        lines.append(f"  в группах без сотрудника (файлов нет): {res['no_owner']}")
    verb = "изменён" if apply else "изменится"
    lines.append(f"  статус на сайте {verb}: {len(res['status_changes'])}")
    for (was, now), n in Counter((w, s) for _, w, s in res["status_changes"]).most_common():
        lines.append(f"      {was or '—'} → {now}: {n}")
    if res["systems"]:
        win = sum(n for s, n in res["systems"].items() if tg_config.desktop_system({"sdk": s}))
        rest = [(s, n) for s, n in res["systems"].most_common()
                if not tg_config.desktop_system({"sdk": s})]
        lines.append("  система в JSON (от неё зависит пересоздание сессий):")
        lines.append(f"      Windows — устройство сменится на новое: {win}")
        lines.append(f"      не Windows — устройство останется прежним: {sum(n for _, n in rest)}")
        lines += [f"          {n} × {s}" for s, n in rest[:15]]
        lines.append("  app_id в JSON: " + ", ".join(
            f"{a} — {n}" for a, n in res["apps"].most_common(10)))
    if names:
        for title, rows in (("Дописать поля", [(a, ", ".join(f)) for a, f in res["to_fill"]]),
                            ("Не годятся", res["broken"]),
                            ("Подозрительно", res["odd"]),
                            ("Не записаны", res["write_failed"])):
            if rows:
                lines.append(f"\n{title}:")
                lines += [f"  {a}: {what}" for a, what in rows]
    if not apply and (res["to_fill"] or res["status_changes"]):
        lines.append("\nНичего не изменено. Чтобы применить: python ops\\tg_json_audit.py --apply")
    return "\n".join(lines)


def main() -> int:
    args = set(sys.argv[1:])
    unknown = args - {"--apply", "--list"}
    if unknown:
        print(__doc__)
        return 1
    apply = "--apply" in args
    with db.connect() as conn:
        res = audit(conn, apply=apply)
    print(report(res, apply, "--list" in args))
    return 0


if __name__ == "__main__":
    sys.exit(main())
