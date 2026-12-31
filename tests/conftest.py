"""Общие настройки тестов.

Тесты не должны разговаривать с НАСТОЯЩИМ Undetectable. На машине, где он запущен,
guard-проверки («а есть ли живой профиль?») получают реальный ответ — пустой список
профилей — и восемь тестов падают; на машине без него те же тесты зелёные. Результат
прогона не должен зависеть от того, открыт ли сейчас антидетект.

Уводим Local API на заведомо мёртвый адрес: клиент получает отказ соединения, ведёт
себя как «антик недоступен» (именно этот путь и подразумевают тесты) и не делает
сетевых запросов наружу. Тесты, которым нужен конкретный ответ антика, как и раньше
подменяют его функции своими заглушками — эта фикстура им не мешает.
"""

import pytest

from core import undetectable


def _refuse(*args, **kwargs):
    raise undetectable.requests.ConnectionError("в тестах живого Undetectable нет")


@pytest.fixture(autouse=True)
def _no_live_undetectable(monkeypatch, tmp_path):
    monkeypatch.setattr(undetectable, "BASE_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("UNDETECTABLE_OPEN_DIR", str(tmp_path / "antik-open"))
    # Отказ — сразу, без сетевой попытки: на Windows отказ закрытого порта приходит
    # только через ~2с, и каждый тест с проверкой «есть ли профиль» ждал бы их зря.
    # Тесты, которым нужен ответ HTTP-слоя, подменяют requests.request своей заглушкой.
    monkeypatch.setattr(undetectable.requests, "request", _refuse)
    # проверка переноса в группу перечитывает /list с паузой — в тестах без пауз
    monkeypatch.setattr(undetectable, "MOVE_VERIFY_PAUSE", 0)


@pytest.fixture(autouse=True)
def _no_shared_profile_list(monkeypatch):
    """Список профилей, запомненный для доски, не должен переходить из теста в тест."""
    from panel import webapp
    monkeypatch.setattr(webapp, "_list_job", None)
    monkeypatch.setattr(webapp, "_list_last", None)
    monkeypatch.setattr(webapp, "_folder_moves", {})
    # повтор прокси на профиль — в тестах без пауз
    monkeypatch.setattr(webapp, "PROXY_RETRY_PAUSES", (0, 0, 0))


@pytest.fixture(autouse=True)
def _webapp_log_in_tmp(monkeypatch, tmp_path):
    from panel import webapp
    monkeypatch.setattr(webapp, "LOG_FILE", tmp_path / "logs" / "webapp.log")


@pytest.fixture(autouse=True)
def _vk_edit_logs_in_tmp(monkeypatch, tmp_path):
    """Журналы правок профилей — в папку теста, а не в logs/ проекта."""
    from vk import vk_edit
    monkeypatch.setattr(vk_edit, "LOG_DIR", tmp_path / "vk_edit_logs")


@pytest.fixture(autouse=True)
def _tg_locks_in_tmp(monkeypatch, tmp_path):
    """Замки Telegram-аккаунтов (tg_lock) — в папку теста, а не в общую системную:
    иначе параллельный прогон или живой сайт на этой машине мешали бы тестам."""
    monkeypatch.setenv("VK_TG_LOCK_DIR", str(tmp_path / "tg-locks"))


@pytest.fixture(autouse=True)
def _profile_slots_in_tmp(monkeypatch, tmp_path):
    """Общий счёт открытых профилей (profile_slots) — у каждого теста свой, и настоящий
    антик на машине разработчика о его окнах не спрашиваем."""
    from profiles import profile_slots
    monkeypatch.setenv("VK_SLOTS_DIR", str(tmp_path / "antik-slots"))
    monkeypatch.setattr(profile_slots, "_started", lambda: [])
