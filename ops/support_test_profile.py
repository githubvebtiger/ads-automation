"""Создаёт ТЕСТОВЫЙ профиль ровно так же, как это делает прод — для тикета в поддержку.

Отличие от make_test_profiles.py: ничего не пишет в нашу БД, зато печатает полный
запрос и полный ответ Undetectable (id, cloud_id, отпечаток) — это и прикладывают
в обращение.

Запуск на сервере:
    python ops\\support_test_profile.py
    python ops\\support_test_profile.py --proxy 1.2.3.4:8000:user:pass
    python ops\\support_test_profile.py --group "Горилла 1 пачка"   # ещё и в облако
    python ops\\support_test_profile.py --delete support-test-1     # убрать за собой
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from profiles import sync_profiles  # noqa: E402  (берём оттуда список разрешений — чтобы совпадало с продом)
from core import undetectable  # noqa: E402

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

# те же значения, что в проде (sync_profiles._do_create)
PROXY_TYPE = os.environ.get("VK_PROXY_TYPE", "http")
SAVED_SITE = os.environ.get("VK_SAVED_SITE", "https://vk.ru/")
DEFAULT_NAME = "support-test-1"


def _arg(flag: str, default: str = "") -> str:
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else default


def show(title: str, obj) -> None:
    print(f"\n=== {title} ===")
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def main() -> None:
    if "--delete" in sys.argv:
        name = _arg("--delete", DEFAULT_NAME)
        undetectable.delete_profile_by_name(name, confirm=True)
        print(f"Профиль {name!r} удалён.")
        return

    name = _arg("--name", DEFAULT_NAME)
    proxy = _arg("--proxy", os.environ.get("VK_TEST_PROXY", "").strip())
    group = _arg("--group")

    # ровно тот конфиг, что уходит в бой
    config = {"name": name, "os": "Windows", "browser": "Chrome"}
    _screen = sync_profiles.pick_screen()
    if _screen:
        config["screen"] = _screen
        config["resolution"] = _screen      # новое имя поля (см. sync_profiles._do_create)
    if proxy:
        config["proxy"] = f"{PROXY_TYPE}://{proxy}"
    config["accounts"] = [{"website": SAVED_SITE,
                           "username": "+79990000000", "password": "TestPass123"}]

    print(f"Undetectable Local API: {undetectable.BASE_URL}")
    show("ЗАПРОС POST /profile/create", config)

    try:
        pid = undetectable.create_profile(config)
    except Exception as exc:
        print(f"\n!!! СОЗДАНИЕ УПАЛО: {exc.__class__.__name__}: {exc}")
        print("Этот текст ошибки тоже приложите в тикет.")
        sys.exit(1)

    print(f"\nprofile_id = {pid}")

    if group:
        try:
            undetectable.to_cloud([pid], group=group)
            print(f"перенесён в облачную папку: {group!r}")
        except Exception as exc:
            print(f"tocloud не удался: {exc.__class__.__name__}: {exc}")

    try:
        show("ОТВЕТ getinfo (что реально получилось: отпечаток, экран, ЦПУ, память)",
             undetectable.get_profile_info(pid))
    except Exception as exc:
        print(f"getinfo не удался: {exc.__class__.__name__}: {exc}")

    print("\n→ В тикет приложите: имя профиля, profile_id, блок ЗАПРОС и блок getinfo.")
    print(f"→ Убрать за собой: python ops\\support_test_profile.py --delete {name}")


if __name__ == "__main__":
    main()
