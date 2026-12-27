"""Быстрая проверка прокси — живой ли (можно ли через него выйти в интернет).

Используется при добавлении аккаунтов: мёртвый прокси отклоняется сразу, чтобы
не заводить профиль, который всё равно не залогинится (ERR_TUNNEL_CONNECTION_FAILED).
"""

import os
from concurrent.futures import ThreadPoolExecutor

# Нейтральный эндпоинт (возвращает IP) — не VK, чтобы не ловить блокировки.
CHECK_URL = os.environ.get("VK_PROXY_CHECK_URL", "https://api.ipify.org?format=json")
CHECK_TIMEOUT = int(os.environ.get("VK_PROXY_CHECK_TIMEOUT", "12"))
PROXY_TYPE = os.environ.get("VK_PROXY_TYPE", "http")


def _proxy_url(proxy: str, proxy_type: str) -> str | None:
    """`[type://]host:port[:user:pass]` → `type://[user:pass@]host:port` (или None).

    Если в строке есть префикс схемы (`http://`, `socks5://` — формат getinfo),
    берём тип из него, а не из proxy_type. Пароль может содержать ':' — всё после
    3-го поля считаем паролем."""
    proxy = (proxy or "").strip()
    if "://" in proxy:                       # строка из getinfo: type://host:port:user:pass
        scheme, proxy = proxy.split("://", 1)
        if scheme:
            proxy_type = scheme              # тип из префикса важнее дефолта
    parts = proxy.split(":")
    if len(parts) >= 4:
        host, port, user = parts[0], parts[1], parts[2]
        pw = ":".join(parts[3:])
        return f"{proxy_type}://{user}:{pw}@{host}:{port}"
    if len(parts) == 2:
        host, port = parts
        return f"{proxy_type}://{host}:{port}"
    return None


def is_alive(proxy: str, proxy_type: str = PROXY_TYPE, timeout: int = CHECK_TIMEOUT) -> bool:
    """True, если через прокси удаётся достучаться до CHECK_URL."""
    url = _proxy_url(proxy or "", proxy_type)
    if not url:
        return False
    import requests
    try:
        r = requests.get(CHECK_URL, proxies={"http": url, "https": url}, timeout=timeout)
        return r.status_code < 400
    except Exception:
        return False


def filter_alive(accounts, proxy_type: str = PROXY_TYPE, timeout: int = CHECK_TIMEOUT,
                 workers: int = 8):
    """Делит аккаунты на (живые, мёртвые) по доступности их прокси (параллельно)."""
    def check(acc):
        return acc, is_alive(acc.get("proxy", ""), proxy_type, timeout)

    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        checked = list(ex.map(check, accounts))
    good = [a for a, ok in checked if ok]
    bad = [a for a, ok in checked if not ok]
    return good, bad


def main() -> None:
    """Проверка прокси у уже заведённых аккаунтов БД.
        python -m core.proxy_check          # все аккаунты с прокси
        python -m core.proxy_check --bot    # только добавленные через бота
    """
    import sys

    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    from core import db
    only_bot = "--bot" in sys.argv[1:]
    with db.connect() as conn:
        accounts = [a for a in db.list_accounts(conn) if a.get("proxy")]
    if only_bot:
        accounts = [a for a in accounts if (a.get("sheet") or "").startswith("bot:")]
    if not accounts:
        print("Нет аккаунтов с прокси для проверки.")
        return
    print(f"Проверяю прокси: {len(accounts)}…")
    good, bad = filter_alive(accounts)
    print(f"✅ Живых: {len(good)}")
    print(f"⛔ Мёртвых: {len(bad)}")
    for a in bad:
        print(f"   {a['name']} — {a.get('proxy')}")


if __name__ == "__main__":
    main()
