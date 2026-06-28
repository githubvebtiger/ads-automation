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
    """host:port:user:pass → type://user:pass@host:port (или None, если формат не тот)."""
    parts = proxy.split(":")
    if len(parts) == 4:
        host, port, user, pw = parts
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
