"""Тесты очистки аккаунтов — на временной БД и без сети (Undetectable замокан)."""

from profiles import cleanup_accounts
from core import db, undetectable


def _seed(monkeypatch, tmp_path, no_profiles=True):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    if no_profiles:
        monkeypatch.setattr(undetectable, "find_profiles_by_name", lambda n: [])
    with db.connect() as c:
        db.upsert_account(c, {"name": "vk-1", "vk_login": "+1", "vk_password": "p",
                              "proxy": "", "action": "create", "sheet": "bot:x"}, now="T1")
        db.upsert_account(c, {"name": "vk-2", "vk_login": "+2", "vk_password": "p",
                              "proxy": "", "action": "", "sheet": "emp1"}, now="T1")


def test_bot_added_names(monkeypatch, tmp_path):
    _seed(monkeypatch, tmp_path)
    assert cleanup_accounts.bot_added_names() == ["vk-1"]   # только sheet LIKE 'bot:%'


def test_delete_accounts_removes_db_rows(monkeypatch, tmp_path):
    _seed(monkeypatch, tmp_path)
    res = cleanup_accounts.delete_accounts(["vk-1"])
    assert res == {"vk-1": 0}                                # профилей в Undetectable не было
    with db.connect() as c:
        assert db.get_account(c, "vk-1") is None             # строка удалена
        assert db.get_account(c, "vk-2") is not None         # чужую не тронули


def test_remove_from_queue_keeps_profiles(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    # если бы трогали Undetectable — упали бы (функция не должна вызываться)
    def boom(*a, **k):
        raise AssertionError("Undetectable не должен вызываться при remove_from_queue")
    monkeypatch.setattr(undetectable, "find_profiles_by_name", boom)
    with db.connect() as c:
        db.upsert_account(c, {"name": "vk-1", "vk_login": "+1", "vk_password": "p",
                              "proxy": "", "action": "", "sheet": "bot:x"}, now="T1")
    removed = cleanup_accounts.remove_from_queue(["vk-1", "vk-missing"])
    assert removed == 1                                   # только существующая строка
    with db.connect() as c:
        assert db.get_account(c, "vk-1") is None          # из БД ушла
        assert db.list_accounts(c) == []                  # профиль Undetectable не трогали


def test_delete_accounts_keeps_row_if_profile_delete_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(undetectable, "find_profiles_by_name",
                        lambda n: [{"id": "P1", "status": "Available"}])

    def boom(pid):
        raise undetectable.UndetectableError("API down")
    monkeypatch.setattr(undetectable, "delete_profile", boom)
    with db.connect() as c:
        db.upsert_account(c, {"name": "vk-1", "vk_login": "+1", "vk_password": "p",
                              "proxy": "", "action": "", "sheet": "bot:x"}, now="T1")
    res = cleanup_accounts.delete_accounts(["vk-1"])
    assert res == {"vk-1": 0}                                 # профиль не удалён
    with db.connect() as c:
        assert db.get_account(c, "vk-1") is not None          # строку оставили (не осиротили профиль)
    # с force — удаляем строку всё равно
    cleanup_accounts.delete_accounts(["vk-1"], force=True)
    with db.connect() as c:
        assert db.get_account(c, "vk-1") is None


def test_delete_accounts_stops_and_deletes_profiles(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    events = []
    monkeypatch.setattr(undetectable, "find_profiles_by_name",
                        lambda n: [{"id": "P1", "status": "Started"}, {"id": "P2", "status": "Available"}])
    monkeypatch.setattr(undetectable, "stop_profile", lambda pid: events.append(("stop", pid)))
    monkeypatch.setattr(undetectable, "delete_profile", lambda pid: events.append(("del", pid)))
    with db.connect() as c:
        db.upsert_account(c, {"name": "vk-1", "vk_login": "+1", "vk_password": "p",
                              "proxy": "", "action": "create", "sheet": "bot:x"}, now="T1")
    res = cleanup_accounts.delete_accounts(["vk-1"])
    assert res == {"vk-1": 2}                                # удалено 2 профиля (дубли)
    assert ("stop", "P1") in events                          # запущенный остановлен
    assert ("del", "P1") in events and ("del", "P2") in events
