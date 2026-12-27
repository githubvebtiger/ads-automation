"""Записи панели, у которых нет профиля в антике: что пропало, а что просто старое.

Ничего не меняет ни в панели, ни в антике. Сводка по папкам — на экран, полный список —
в data/lost_profiles.csv (открывается в Excel). Логинов, паролей и прокси в нём нет.

Запуск на сервере:
    python ops\\lost_profiles.py
"""

import csv
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from service import bot            # noqa: E402
from core import db             # noqa: E402
from profiles import folder_check   # noqa: E402
from core import undetectable   # noqa: E402

CHECK_CSV = ROOT / "data" / "vk_check.csv"
OUT_CSV = ROOT / "data" / "lost_profiles.csv"
SHOW = 60                                   # пропавших на экран; остальные — в файле


def check_results(path: Path) -> dict:
    """{норм. имя: итог последней проверки}."""
    if not path.exists():
        return {}
    with path.open(encoding="utf-8-sig", newline="") as f:      # дописывается по порядку
        return {undetectable.norm_name(r.get("аккаунт")): r.get("итог") or ""
                for r in csv.DictReader(f, delimiter=";")}


def _day(ts: str) -> str:
    try:
        d = datetime.fromisoformat(ts)
    except ValueError:
        return ""
    d = d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    return d.astimezone().strftime("%d.%m.%Y")


def save(items, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["вывод", "папка", "аккаунт", "кто занял номер или логин", "статус в панели",
                    "последний вход", "проверка", "сотрудник", "есть данные", "есть прокси"])
        for x in items:
            w.writerow([folder_check.KINDS[x["kind"]], x["folder"], x["name"], x["note"],
                        bot.status_label(x["status"]), _day(x["entered"]), x["check"], x["employee"],
                        "да" if x["has_credentials"] else "нет", "да" if x["has_proxy"] else "нет"])


def main() -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    try:
        profiles = undetectable.list_profiles()
    except undetectable.UndetectableError as exc:
        print(f"Антик не отвечает: {exc.__class__.__name__}. Повторите позже.")
        return 1
    if not profiles:
        print("Антик вернул пустой список профилей. Повторите позже.")
        return 1
    with db.connect() as conn:
        r = folder_check.lost(conn, profiles, check_results(CHECK_CSV))
    items = r["items"]
    print(f"Профилей в антике: {len(profiles)}. Записей панели без профиля: {len(items)}\n")
    if r["suspicious"]:
        print("! Таких записей слишком много: похоже, антик отдал не весь список. Повторите позже,\n"
              "  а этим выводам пока не верьте.\n")
    for kind, text in folder_check.KINDS.items():
        print(f"{sum(x['kind'] == kind for x in items):5}  {text}")
    print("\nПо папкам (пропали / разобрать / ждут выдачи / похоже, не нужны):")
    for folder, c in folder_check.by_folder(items):
        print(f"{c['lost']:5} /{c['unclear']:4} /{c['waiting']:4} /"
              f"{sum(c[k] for k in folder_check.SPARE):4}   {folder}")
    lost = [x for x in items if x["kind"] == folder_check.LOST]
    if lost:
        print("\nПропали:")
        for x in lost[:SHOW]:
            print(f"  {x['folder']}: {x['name']}  (вход {_day(x['entered']) or 'не записан'})")
        if len(lost) > SHOW:
            print(f"  ...и ещё {len(lost) - SHOW}, все - в файле")
    try:
        save(items, OUT_CSV)
    except PermissionError:
        print(f"\nФайл {OUT_CSV} открыт в Excel: закройте его и запустите ещё раз.")
        return 1
    print(f"\nПолный список: {OUT_CSV}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
