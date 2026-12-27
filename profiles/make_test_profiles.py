"""Создаёт/удаляет тестовые профили для проверки конвейера замен.

Создаёт N профилей test-1..test-N в Undetectable, переносит в облачную тест-группу
(по умолчанию существующая «Default Group») и заводит их в БД — чтобы можно было
запросить по ним замену через бота по имени.

Запуск (на VPS, где работает Undetectable):
    python -m profiles.make_test_profiles 10                  # создать 10 в «Default Group»
    python -m profiles.make_test_profiles 10 "Имя группы"     # своя СУЩЕСТВУЮЩАЯ облачная группа
    python -m profiles.make_test_profiles --delete 10         # удалить test-1..test-10
    python -m profiles.make_test_profiles --local 10          # создать локально (без облака)

Прокси тестовым профилям (чтобы при замене наследовались):
    * файл test-proxies.txt рядом со скриптом — по одному на строку,
      формат host:port:login:pass (если профилей больше, прокси идут по кругу);
    * либо VK_TEST_PROXY=host:port:login:pass — один прокси на всех;
    * без прокси профиль создаётся, но реальный вход, скорее всего, не пройдёт.
VK_PROXY_TYPE задаёт тип прокси (по умолчанию http).

ВАЖНО: группа должна СУЩЕСТВОВАТЬ в Undetectable, иначе tocloud даст 'Unknown group'.
Список существующих групп: python -c "from core import undetectable as u; print(u.list_folders())"
"""

import os
import sys

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

from core import db, undetectable
from core.paths import ROOT

PREFIX = "test-"
PROXY_TYPE = os.environ.get("VK_PROXY_TYPE", "http")
PROXY_FILE = ROOT / "test-proxies.txt"
DEFAULT_GROUP = "Default Group"


def _load_proxies() -> list[str]:
    """Прокси из файла test-proxies.txt или из VK_TEST_PROXY (один на всех)."""
    if PROXY_FILE.exists():
        return [ln.strip() for ln in PROXY_FILE.read_text(encoding="utf-8").splitlines()
                if ln.strip() and not ln.strip().startswith("#")]
    one = os.environ.get("VK_TEST_PROXY", "").strip()
    return [one] if one else []


def create(count: int, group: str | None) -> None:
    proxies = _load_proxies()
    if not proxies:
        print("⚠️  Прокси не заданы (нет test-proxies.txt и VK_TEST_PROXY) — создаю без прокси.")
    if group and group not in undetectable.list_folders():
        print(f"⚠️  Группа {group!r} не найдена среди существующих — tocloud может дать "
              f"'Unknown group'. Существующие: {sorted(undetectable.list_folders())}")
    with db.connect() as conn:
        for i in range(1, count + 1):
            name = f"{PREFIX}{i}"
            if undetectable.find_profiles_by_name(name):
                print(f"  пропуск {name}: уже существует")
                continue
            proxy = proxies[(i - 1) % len(proxies)] if proxies else ""
            cfg = {"name": name, "os": "Windows", "browser": "Chrome"}
            if proxy:
                cfg["proxy"] = f"{PROXY_TYPE}://{proxy}"
            pid = undetectable.create_profile(cfg)
            if group:
                undetectable.to_cloud([pid], group=group)
            db.upsert_account(conn, {"name": name, "vk_login": "", "vk_password": "",
                                     "proxy": proxy, "action": "", "sheet": "test"})
            conn.commit()
            where = f" → облако/{group}" if group else " (локально)"
            print(f"  создан {name} (id {pid}){where}")
    print(f"→ Готово. Запроси по ним замену через бота (имена {PREFIX}1..{PREFIX}{count}).")


def delete(count: int) -> None:
    for i in range(1, count + 1):
        name = f"{PREFIX}{i}"
        try:
            undetectable.delete_profile_by_name(name, confirm=True)
            print(f"  удалён {name}")
        except undetectable.UndetectableError as exc:
            print(f"  пропуск {name}: {exc}")
    print("→ Удаление завершено. (Записи в БД остаются — это нормально для теста.)")


def main() -> None:
    args = sys.argv[1:]
    if args and args[0] == "--delete":
        delete(int(args[1]) if len(args) > 1 else 10)
        return
    local = False
    if args and args[0] == "--local":
        local = True
        args = args[1:]
    count = int(args[0]) if args else 10
    group = None if local else (args[1] if len(args) > 1 else DEFAULT_GROUP)
    create(count, group)


if __name__ == "__main__":
    main()
