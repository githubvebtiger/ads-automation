"""Скрытие секретов и путей сервера в текстах, которые уходят наружу: агенту по MCP
(agent_mcp.py) и в файл итогов проверки аккаунтов (ops/check_vk.py)."""
from __future__ import annotations

import re

HIDDEN = "[скрыто]"
SECRETS = (re.compile(r"\S+://\S*@\S+"),                            # схема://логин:пароль@хост
           re.compile(r"[^\s:/@]+:\S+@[\w.-]+(:\d+)?"),             # логин:пароль@хост:порт
           re.compile(r"[\w.-]+:\d{2,5}:[^\s:]+:[^\s:]+"))          # хост:порт:логин:пароль (антик)
URL_TAIL = re.compile(r"(\bhttps?://[^\s?#]+)[?#]\S*")               # ?a=… и #access_token=…
WIN_PATH = re.compile(r"(?:(?<![\w])[A-Za-z]:[\\/]|\\\\)[^,;«»\n'\"]*")


def secrets(text) -> str:
    s = str(text or "")
    for rx in SECRETS:
        s = rx.sub(HIDDEN, s)
    return URL_TAIL.sub(r"\1?" + HIDDEN, s)


def clean(text, path: str = "[путь]") -> str:
    """Без секретов, хвостов адресов и путей на сервере (с пробелами — до знака препинания)."""
    return WIN_PATH.sub(path, secrets(text)).strip()
