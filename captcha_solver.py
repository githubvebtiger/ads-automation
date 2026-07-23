"""Клиент Rucaptcha/2captcha для VKCaptchaTask (not_robot iframe).

Ключ: RUCAPTCHA_API_KEY или CAPTCHA_API_KEY (env).
Прокси обязателен и должен совпадать с прокси профиля Undetectable.

Документация: https://rucaptcha.com/api-docs/vk-captcha
"""

from __future__ import annotations

import os
import time
from typing import Any

import requests

# Rucaptcha и 2captcha — один API, разные хосты.
API_BASE = os.environ.get("CAPTCHA_API_BASE", "https://api.rucaptcha.com")
CREATE_URL = f"{API_BASE}/createTask"
RESULT_URL = f"{API_BASE}/getTaskResult"
POLL_INTERVAL_SEC = 5
DEFAULT_TIMEOUT_SEC = 120


class CaptchaSolverError(RuntimeError):
    """Ошибка сервиса распознавания или разбора ответа."""


def get_api_key() -> str | None:
    """API-ключ из окружения. Не логируем значение."""
    return (
        os.environ.get("RUCAPTCHA_API_KEY")
        or os.environ.get("CAPTCHA_API_KEY")
        or os.environ.get("TWOCAPTCHA_API_KEY")
        or None
    )


def parse_proxy(proxy: str) -> dict[str, Any]:
    """Разбирает строку из accounts.json: host:port:login:pass → поля API.

    Допускает также login:pass@host:port (на всякий случай).
    """
    proxy = (proxy or "").strip()
    if not proxy:
        raise CaptchaSolverError("Пустая строка proxy")

    if "@" in proxy:
        # login:pass@host:port
        auth, hostport = proxy.rsplit("@", 1)
        login, password = auth.split(":", 1) if ":" in auth else (auth, "")
        host, port_s = hostport.rsplit(":", 1)
        return {
            "proxyAddress": host,
            "proxyPort": int(port_s),
            "proxyLogin": login,
            "proxyPassword": password,
        }

    parts = proxy.split(":")
    if len(parts) == 4:
        host, port_s, login, password = parts
        return {
            "proxyAddress": host,
            "proxyPort": int(port_s),
            "proxyLogin": login,
            "proxyPassword": password,
        }
    if len(parts) == 2:
        host, port_s = parts
        return {
            "proxyAddress": host,
            "proxyPort": int(port_s),
        }
    raise CaptchaSolverError(
        f"Неверный формат proxy (ожидается host:port:login:pass): {proxy[:40]}…"
    )


def solve_vk_captcha(
    redirect_uri: str,
    user_agent: str,
    proxy: str,
    proxy_type: str = "http",
    api_key: str | None = None,
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
) -> str:
    """Решает VK not_robot капчу. Возвращает token из solution.

    Raises CaptchaSolverError при любой ошибке сервиса/таймауте.
    """
    key = api_key or get_api_key()
    if not key:
        raise CaptchaSolverError(
            "Нет API-ключа: задай RUCAPTCHA_API_KEY (или CAPTCHA_API_KEY) в окружении"
        )
    if not redirect_uri or "http" not in redirect_uri:
        raise CaptchaSolverError(f"Некорректный redirectUri: {redirect_uri!r}")
    if not user_agent:
        raise CaptchaSolverError("Пустой userAgent")

    proxy_fields = parse_proxy(proxy)
    ptype = (proxy_type or "http").lower()
    if ptype not in ("http", "https", "socks4", "socks5"):
        ptype = "http"

    task: dict[str, Any] = {
        "type": "VKCaptchaTask",
        "redirectUri": redirect_uri,
        "userAgent": user_agent,
        "proxyType": ptype,
        **proxy_fields,
    }
    payload = {"clientKey": key, "task": task}

    try:
        resp = requests.post(CREATE_URL, json=payload, timeout=30)
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        raise CaptchaSolverError(f"createTask сеть/JSON: {exc}") from exc

    if data.get("errorId"):
        raise CaptchaSolverError(
            f"createTask error {data.get('errorId')}: {data.get('errorDescription') or data}"
        )
    task_id = data.get("taskId")
    if not task_id:
        raise CaptchaSolverError(f"createTask без taskId: {data}")

    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        time.sleep(POLL_INTERVAL_SEC)
        try:
            result = requests.post(
                RESULT_URL,
                json={"clientKey": key, "taskId": task_id},
                timeout=30,
            ).json()
        except (requests.RequestException, ValueError) as exc:
            raise CaptchaSolverError(f"getTaskResult сеть/JSON: {exc}") from exc

        if result.get("errorId"):
            raise CaptchaSolverError(
                f"getTaskResult error {result.get('errorId')}: "
                f"{result.get('errorDescription') or result}"
            )
        status = result.get("status")
        if status == "ready":
            token = (result.get("solution") or {}).get("token")
            if not token:
                raise CaptchaSolverError(f"ready без token: {result}")
            return str(token)
        if status == "processing":
            continue

    raise CaptchaSolverError(f"Таймаут {timeout_sec}s ожидания решения (taskId={task_id})")
