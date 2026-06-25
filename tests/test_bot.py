"""Тесты чистой логики бота — без python-telegram-bot и сети."""

import pytest

import bot


# --- load_token ---------------------------------------------------------------

def test_load_token_explicit_wins(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "ENV")
    assert bot.load_token("  EXPLICIT ") == "EXPLICIT"


def test_load_token_env(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", " ENVTOK ")
    assert bot.load_token() == "ENVTOK"


def test_load_token_file(monkeypatch, tmp_path):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    f = tmp_path / "telegram-token.txt"
    f.write_text("FILETOK\n", encoding="utf-8")
    monkeypatch.setattr(bot, "TOKEN_FILE", f)
    assert bot.load_token() == "FILETOK"


def test_load_token_missing_raises(monkeypatch, tmp_path):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setattr(bot, "TOKEN_FILE", tmp_path / "nope.txt")
    with pytest.raises(RuntimeError):
        bot.load_token()


# --- admin_ids / is_admin -----------------------------------------------------

def test_admin_ids_parsing():
    assert bot.admin_ids("111, 222 ; -100333") == {111, 222, -100333}
    assert bot.admin_ids("") == set()
    assert bot.admin_ids("junk, 5") == {5}


def test_admin_ids_from_file(monkeypatch, tmp_path):
    monkeypatch.delenv("TELEGRAM_ADMINS", raising=False)
    f = tmp_path / "telegram-admins.txt"
    f.write_text("111\n222\n", encoding="utf-8")     # по id на строку
    monkeypatch.setattr(bot, "ADMINS_FILE", f)
    assert bot.admin_ids() == {111, 222}


def test_admin_ids_env_beats_file(monkeypatch, tmp_path):
    f = tmp_path / "telegram-admins.txt"
    f.write_text("999", encoding="utf-8")
    monkeypatch.setattr(bot, "ADMINS_FILE", f)
    monkeypatch.setenv("TELEGRAM_ADMINS", "111")
    assert bot.admin_ids() == {111}                  # env приоритетнее файла


def test_is_admin():
    admins = {111, 222}
    assert bot.is_admin(111, admins) is True
    assert bot.is_admin("222", admins) is True      # строковый id тоже ок
    assert bot.is_admin(999, admins) is False


# --- summarize ----------------------------------------------------------------

def test_summarize_counts():
    accounts = [
        {"status": "logged_in", "action": ""},
        {"status": "logged_in", "action": ""},
        {"status": "skipped_not_found", "action": "create"},
        {"status": None, "action": ""},
    ]
    text = bot.summarize(accounts)
    assert "Всего аккаунтов: 4" in text
    assert "В очереди замен: 1" in text
    assert "logged_in: 2" in text
    assert "skipped_not_found: 1" in text
    assert "—: 1" in text                           # пустой статус
