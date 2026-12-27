"""База не должна быть заблокирована, пока код ходит в Undetectable.

Почему это отдельный файл с необычным приёмом. Функции db.* не коммитят сами —
запись фиксируется только на выходе из `with db.connect()`. Значит любой сетевой
вызов внутри такого блока держит единственный слот писателя SQLite всё время
ожидания ответа. Второй процесс (бот или веб) ждёт свой busy_timeout и падает с
'database is locked': в панели это ошибка 500 и откат уже введённых данных.

Проверяем прямо: подменяем сетевой вызов на функцию, которая ПЫТАЕТСЯ ПИСАТЬ в ту
же базу из отдельного соединения с коротким таймаутом. Если запись не проходит —
транзакция всё ещё открыта, и тест падает. Обычный тест поведения такую регрессию
не поймает: ответ эндпоинта в обоих случаях одинаковый.
"""

import sqlite3

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient   # noqa: E402

from service import bot                                   # noqa: E402
from core import db                                    # noqa: E402
from core import undetectable                          # noqa: E402
from panel import webapp                                # noqa: E402
from panel import webauth                               # noqa: E402

TOKEN = "123456:TEST_TOKEN_abcDEF"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    for env in ("TELEGRAM_ADMINS", "TELEGRAM_ISSUERS", "TELEGRAM_USERS"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setattr(bot, "ADMINS_FILE", tmp_path / "noadm.txt")
    monkeypatch.setattr(bot, "ISSUERS_FILE", tmp_path / "noiss.txt")
    monkeypatch.setattr(bot, "USERS_FILE", tmp_path / "nousr.txt")
    monkeypatch.setattr(webapp, "_bot_token", lambda: TOKEN)
    with db.connect() as c:
        db.set_role(c, "999", "admin")
        db.upsert_account(c, {"name": "1.2.3 Иван", "vk_login": "+7", "vk_password": "p"})
        db.upsert_account(c, {"name": "1.2.4 Пётр", "vk_login": "+7", "vk_password": "p"})
    return TestClient(webapp.app, base_url="https://testserver")


def _hdr():
    return {"X-Telegram-Init-Data": webauth.build_init_data(TOKEN, {"id": 999})}


@pytest.fixture
def writes_while_called(monkeypatch, tmp_path):
    """Возвращает (спай, отчёт). Спай изображает сетевой вызов и заодно пробует
    записать в базу из ДРУГОГО соединения — как это сделал бы бот в тот же момент."""
    report = {"calls": 0, "blocked": []}

    def spy(*args, **kwargs):
        report["calls"] += 1
        other = sqlite3.connect(str(db.DB_PATH), timeout=0.5)
        other.execute("PRAGMA busy_timeout=500")            # не ждём 30 секунд в тесте
        try:
            other.execute("UPDATE accounts SET status='от бота' WHERE name='1.2.3 Иван'")
            other.commit()
        except sqlite3.OperationalError as exc:
            report["blocked"].append(str(exc))
        finally:
            other.close()
        return {}

    monkeypatch.setattr(undetectable, "resolve_profile_id", lambda n: "PID")
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [
        {"id": "PID", "name": "1.2.3 Иван"}, {"id": "PID9", "name": "1.2.9 Сосед"}])
    for fn in ("to_cloud", "update_profile", "set_saved_password"):
        monkeypatch.setattr(undetectable, fn, spy)
    return report


def test_set_proxy_does_not_hold_the_lock(client, writes_while_called):
    r = client.post("/api/profiles/set_proxy",
                    json={"items": [{"name": "1.2.3 Иван", "proxy": "1.2.3.4:80:u:p"},
                                    {"name": "1.2.4 Пётр", "proxy": "1.2.3.4:80:u:p"}]},
                    headers=_hdr())
    assert r.status_code == 200 and r.json()["done"]
    assert writes_while_called["calls"] == 1          # сеть дёрнули (у 1.2.4 профиля нет — к нему не ходим)
    assert writes_while_called["blocked"] == []       # и база при этом была свободна


def test_folder_does_not_hold_the_lock(client, writes_while_called):
    r = client.post("/api/profiles/assign_folder",
                    json={"names": ["1.2.3 Иван"], "group": "Пачка 2"}, headers=_hdr())
    assert r.status_code == 200
    assert writes_while_called["calls"] == 1
    assert writes_while_called["blocked"] == []


def test_handoff_does_not_hold_the_lock(client, writes_while_called):
    r = client.post("/api/handoff", json={"names": ["1.2.3 Иван", "1.2.4 Пётр"]},
                    headers=_hdr())
    assert r.status_code == 200 and r.json()["done"]
    assert writes_while_called["calls"] == 2
    assert writes_while_called["blocked"] == []


def test_proxy_autofill_does_not_hold_the_lock(client, writes_while_called, monkeypatch):
    """Прокси берётся у аккаунта с тем же A.C из другой пачки — заводим такую пару."""
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [{"id": "PID5", "name": "1.5.3 Клон"}])
    with db.connect() as c:
        db.set_proxy(c, "1.2.3 Иван", "9.9.9.9:80:u:p")
        db.upsert_account(c, {"name": "1.5.3 Клон", "vk_login": "+7", "vk_password": "p"})
    r = client.post("/api/proxy_autofill", json={"names": ["1.5.3 Клон"]}, headers=_hdr())
    assert r.status_code == 200 and r.json()["filled"] == ["1.5.3 Клон"]
    assert writes_while_called["calls"] == 1
    assert writes_while_called["blocked"] == []


def test_folder_autofill_does_not_hold_the_lock(client, writes_while_called):
    with db.connect() as c:
        db.set_folder(c, "1.2.3 Иван", "Пачка 2")
        db.upsert_account(c, {"name": "1.2.9 Сосед", "vk_login": "+7", "vk_password": "p"})
    r = client.post("/api/folder_autofill", json={"names": ["1.2.9 Сосед"]}, headers=_hdr())
    assert r.status_code == 200 and r.json()["filled"] == ["1.2.9 Сосед"]
    assert writes_while_called["calls"] == 1
    assert writes_while_called["blocked"] == []


def test_the_probe_itself_detects_a_held_lock(client, monkeypatch, writes_while_called):
    """Проверяем сам детектор: с намеренно открытой транзакцией он обязан сработать.
    Иначе зелёные тесты выше ничего не доказывают."""
    with db.connect() as holding:
        holding.execute("UPDATE accounts SET status='держим' WHERE name='1.2.4 Пётр'")
        undetectable.to_cloud(["PID"], group="X")
    assert writes_while_called["blocked"], "детектор не увидел удержанную блокировку"
