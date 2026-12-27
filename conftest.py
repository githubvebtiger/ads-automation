"""Гарантирует, что корень проекта в sys.path, чтобы тесты импортировали модули."""

import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent))


@pytest.fixture(autouse=True)
def _disable_roles_cache():
    """Тесты меняют роли напрямую через db и ждут мгновенного эффекта в _role().
    Кэш ролей бота это бы ломал — в тестах отключаем (TTL=0) и чистим перед каждым."""
    try:
        from service import bot
    except Exception:
        return
    bot.ROLES_CACHE_TTL = 0
    bot._ROLES_CACHE["data"] = None
    yield
