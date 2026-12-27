"""Тесты веб-API Mini App. Требуют FastAPI (на CI есть; локально — пропускаются)."""

import time

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient   # noqa: E402

from service import bot                                   # noqa: E402
from core import db                                    # noqa: E402
from core import undetectable                          # noqa: E402
from service import worker                                # noqa: E402
from panel import webauth                               # noqa: E402
from panel import webapp                                # noqa: E402

TOKEN = "123456:TEST_TOKEN_abcDEF"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    # никаких файловых/env ролей — только то, что зададим в БД
    for env in ("TELEGRAM_ADMINS", "TELEGRAM_ISSUERS", "TELEGRAM_USERS"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setattr(bot, "ADMINS_FILE", tmp_path / "noadm.txt")
    monkeypatch.setattr(bot, "ISSUERS_FILE", tmp_path / "noiss.txt")
    monkeypatch.setattr(bot, "USERS_FILE", tmp_path / "nousr.txt")
    monkeypatch.setattr(webapp, "_bot_token", lambda: TOKEN)
    # https base_url, иначе Secure-cookie сессии не сохранится в тест-клиенте
    return TestClient(webapp.app, base_url="https://testserver")


def _hdr(user):
    return {"X-Telegram-Init-Data": webauth.build_init_data(TOKEN, user)}


def test_index_served(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "Замены аккаунтов" in r.text          # страница Mini App отдаётся


def test_me_returns_role(client):
    with db.connect() as c:
        db.set_role(c, "555", "admin")
    r = client.get("/api/me", headers=_hdr({"id": 555, "username": "ivan"}))
    assert r.status_code == 200
    assert r.json()["role"] == "admin"


def test_favicon_is_served_without_login(client):
    r = client.get("/favicon.ico")
    assert r.status_code == 200 and r.headers["content-type"] == "image/x-icon"
    assert client.get("/static/favicon.svg").status_code == 200
    assert client.get("/static/apple-touch-icon.png").status_code == 200


def test_no_initdata_is_401(client):
    assert client.get("/api/me").status_code == 401


def test_auth_tg_link_logs_in(client):
    with db.connect() as c:
        db.set_role(c, "555", "admin")
    secret = webauth.session_secret(TOKEN)
    tok = webauth.make_session({"chat_id": 555, "username": "boss"}, secret)
    r = client.get("/auth/tg", params={"s": tok}, follow_redirects=False)
    assert r.status_code == 302                         # ссылка принята, cookie поставлена
    me = client.get("/api/me")
    assert me.status_code == 200 and me.json()["role"] == "admin"


def test_session_lasts_beyond_a_day_and_renews(client, monkeypatch):
    """Сессия сайта не кончается через сутки: старше суток, но моложе SESSION_MAX_AGE —
    пускает и перевыпускает cookie со свежим временем. Старше SESSION_MAX_AGE — 401."""
    with db.connect() as c:
        db.set_role(c, "555", "admin")
    secret = webauth.session_secret(TOKEN)
    now = int(time.time())
    client.cookies.set(webapp.COOKIE, webauth.make_session({"chat_id": 555, "username": "boss", "kind": "web"},
                                                           secret, now=now - 3 * 86400))
    r = client.get("/api/me")
    assert r.status_code == 200 and r.json()["role"] == "admin"
    renewed = (r.cookies.get(webapp.COOKIE) or "").strip('"')      # значение приходит в кавычках
    assert renewed and webauth.read_session(renewed, secret, 60)["chat_id"] == 555   # ts — свежий
    # свежую сессию не перевыпускаем на каждом запросе
    client.cookies.clear()                  # в банке клиента осталась и cookie из ответа
    client.cookies.set(webapp.COOKIE, renewed)
    assert client.get("/api/me").cookies.get(webapp.COOKIE) is None
    client.cookies.clear()
    client.cookies.set(webapp.COOKIE, webauth.make_session(
        {"chat_id": 555, "kind": "web"}, secret, now=now - webapp.SESSION_MAX_AGE - 10))
    assert client.get("/api/me").status_code == 401


def test_session_without_kind_lives_only_a_day_and_is_not_renewed(client):
    """Токен без kind=web (cookie до продления сессий или ссылка из бота, вставленная
    вместо cookie) — как раньше: не дольше суток и без продления, иначе утёкшая ссылка
    из бота превращалась бы в вечную сессию."""
    with db.connect() as c:
        db.set_role(c, "555", "admin")
    secret = webauth.session_secret(TOKEN)
    now = int(time.time())
    client.cookies.set(webapp.COOKIE, webauth.make_session({"chat_id": 555}, secret, now=now - 2 * 86400))
    assert client.get("/api/me").status_code == 401
    client.cookies.clear()
    client.cookies.set(webapp.COOKIE, webauth.make_session({"chat_id": 555}, secret, now=now - 13 * 3600))
    r = client.get("/api/me")
    assert r.status_code == 200 and r.cookies.get(webapp.COOKIE) is None


def test_logout_revokes_all_web_sessions_of_the_user(client):
    """«Выйти» гасит и скопированную сессию: поколение сессий человека растёт."""
    with db.connect() as c:
        db.set_role(c, "555", "admin")
    secret = webauth.session_secret(TOKEN)
    tok = webauth.make_session({"chat_id": 555, "kind": "web", "g": 0}, secret)
    client.cookies.set(webapp.COOKIE, tok)
    assert client.get("/api/me").status_code == 200
    client.get("/auth/logout", follow_redirects=False)
    client.cookies.clear()
    client.cookies.set(webapp.COOKIE, tok)                 # копия старой cookie
    assert client.get("/api/me").status_code == 401
    # новый вход после выхода работает
    client.cookies.clear()
    r = client.get("/auth/tg", params={"s": webauth.make_session({"chat_id": 555}, secret)},
                   follow_redirects=False)
    client.cookies.set(webapp.COOKIE, (r.cookies.get(webapp.COOKIE) or "").strip('"'))
    assert client.get("/api/me").status_code == 200


def test_session_is_not_renewed_without_role(client):
    """Роль сняли — сессию не продлеваем (иначе она жила бы вечно на опросах с 403)."""
    secret = webauth.session_secret(TOKEN)
    client.cookies.set(webapp.COOKIE, webauth.make_session(
        {"chat_id": 556, "kind": "web"}, secret, now=int(time.time()) - 3 * 86400))
    assert client.get("/api/me").cookies.get(webapp.COOKIE) is None


def test_auth_tg_link_sets_web_session(client):
    with db.connect() as c:
        db.set_role(c, "555", "admin")
    secret = webauth.session_secret(TOKEN)
    r = client.get("/auth/tg", params={"s": webauth.make_session({"chat_id": 555}, secret)},
                   follow_redirects=False)
    s = webauth.read_session((r.cookies.get(webapp.COOKIE) or "").strip('"'), secret, 60)
    assert s["chat_id"] == 555 and s["kind"] == "web"


def test_logout_is_not_undone_by_renewal(client):
    """Выход стирает cookie; продление не должно тут же поставить её обратно (сессия
    живая и уже просится на продление)."""
    with db.connect() as c:
        db.set_role(c, "555", "admin")
    secret = webauth.session_secret(TOKEN)
    client.cookies.set(webapp.COOKIE, webauth.make_session(
        {"chat_id": 555, "kind": "web"}, secret, now=int(time.time()) - 13 * 3600))
    r = client.get("/auth/logout", follow_redirects=False)
    sc = r.headers.get_list("set-cookie") if hasattr(r.headers, "get_list") else [r.headers.get("set-cookie", "")]
    assert len(sc) == 1 and ('Max-Age=0' in sc[0] or 'expires=' in sc[0].lower())


def test_auth_tg_rejects_expired_and_garbage(client):
    secret = webauth.session_secret(TOKEN)
    old = webauth.make_session({"chat_id": 555}, secret, now=1)   # ts глубоко в прошлом
    assert client.get("/auth/tg", params={"s": old},
                      follow_redirects=False).status_code == 401
    assert client.get("/auth/tg", params={"s": "nope"},
                      follow_redirects=False).status_code == 401


def test_config_returns_bot_username(client, monkeypatch):
    monkeypatch.setattr(webapp, "BOT_USERNAME", "zamenaakkovbot")
    assert client.get("/api/config").json()["bot_username"] == "zamenaakkovbot"


def test_user_role_can_request_and_see_own_board(client):
    """Сотрудник (user) подаёт заявку на сайте (на себя) и видит только свои заявки;
    аккаунты/статистика ему закрыты (403)."""
    with db.connect() as c:
        db.set_role(c, "555", "user")
        db.set_role(c, "900", "user")
        db.request_replacement(c, "vk-other", requested_by="@other", requested_chat="900")
    h = _hdr({"id": 555, "username": "ivan"})
    # заявка требует причину — без неё 400
    assert client.post("/api/request", json={"names": "vk-1"}, headers=h).status_code == 400
    r = client.post("/api/request",
                    json={"names": "vk-1", "reason": "ban_hook", "target": "900"}, headers=h)
    assert r.status_code == 200 and r.json()["created"] == 1
    board = client.get("/api/board", headers=h).json()["items"]
    # target проигнорирован — заявка на себя; чужую (vk-other) не видит
    assert {i["name"] for i in board} == {"vk-1"}
    with db.connect() as c:
        acc = db.get_account(c, "vk-1")
    assert acc["requested_chat"] == "555" and acc["reason"] == "ban_hook"
    # закрытые для сотрудника разделы
    assert client.get("/api/accounts", headers=h).status_code == 403
    assert client.get("/api/status", headers=h).status_code == 403
    me = client.get("/api/me", headers=h)
    assert me.status_code == 200 and me.json()["role"] == "user"


def test_issuer_request_and_board_flow(client):
    """Заявки и доска доступны выдающему (и админу)."""
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
    h = _hdr({"id": 555, "username": "ivan"})
    # по одному имени в строке (имя может содержать пробелы)
    r = client.post("/api/request", json={"names": "vk-1\nvk-2", "reason": "ban_hook"}, headers=h)
    assert r.status_code == 200 and r.json()["created"] == 2
    board = client.get("/api/board", headers=h).json()["items"]
    assert {i["name"] for i in board} == {"vk-1", "vk-2"}
    assert all(i["label"] for i in board)            # есть человекочитаемый статус


def test_request_remembers_order_of_names(client):
    """Место имени в заявке (req_pos) — как вписали, а не по номеру пачки: сайт
    показывает заявку в этом порядке. Перезапрос берёт место из новой заявки."""
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
    h = _hdr({"id": 555, "username": "ivan"})
    client.post("/api/request", json={"names": "3.2.1 Глеб\n1.2.1 Кирилл\n3.2.1 Глеб\n2.2.2 Роман",
                                      "reason": "ban_hook"}, headers=h)
    pos = {i["name"]: i["req_pos"] for i in client.get("/api/accounts", headers=h).json()["items"]}
    assert pos == {"3.2.1 Глеб": 0, "1.2.1 Кирилл": 1, "2.2.2 Роман": 2}   # повтор не сдвигает
    board = {i["name"]: i["req_pos"] for i in client.get("/api/board", headers=h).json()["items"]}
    assert board == pos
    client.post("/api/request", json={"names": "2.2.2 Роман", "reason": "ban_hook"}, headers=h)
    pos = {i["name"]: i["req_pos"] for i in client.get("/api/accounts", headers=h).json()["items"]}
    assert pos["2.2.2 Роман"] == 0


def test_pending_request_exposes_old_login_key(client):
    """Пока заявка открыта, сайту отдаются нормализованный логин заменяемого аккаунта и
    отпечаток его пароля (не сам пароль) — по ним подсвечиваются старые креды. Тот же
    логин с новым паролем — уже не старые. Вне заявки (и у импорта со status='requested',
    где креды уже окончательные) — пусто."""
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
        c.execute("INSERT INTO accounts(name, vk_login, vk_password) VALUES('a', '+7 999 000-11-22', 'p')")
        c.execute("INSERT INTO accounts(name, vk_login, vk_password) VALUES('b', 'x@y.ru', 'p')")
    h = _hdr({"id": 555, "username": "ivan"})
    client.post("/api/request", json={"names": "a", "reason": "ban_hook"}, headers=h)
    acc = {i["name"]: i for i in client.get("/api/accounts", headers=h).json()["items"]}
    assert acc["a"]["old_key"] == "79990001122" and acc["a"]["login"] == "+7 999 000-11-22"
    assert acc["a"]["old_pw"] == db.pw_print("a", "p") and "p" not in acc["a"]["old_pw"]
    assert acc["a"]["creds_old"] is True
    assert acc["b"]["old_key"] == "" and acc["b"]["creds_old"] is False      # не в заявке
    client.post("/api/draft", json={"items": [{"name": "a", "login": "79990001122", "password": "new"}]},
                headers=h)
    acc = {i["name"]: i for i in client.get("/api/accounts", headers=h).json()["items"]}
    assert acc["a"]["creds_old"] is False               # тот же логин, новый пароль — новые данные
    with db.connect() as c:
        c.execute("INSERT INTO accounts(name, vk_login, old_login, status) VALUES('imp', 'l', 'l', 'requested')")
    acc = {i["name"]: i for i in client.get("/api/accounts", headers=h).json()["items"]}
    assert acc["imp"]["old_key"] == "" and acc["imp"]["creds_old"] is False


@pytest.mark.parametrize("path,key,paused", [("/api/retry", "retried", False),
                                             ("/api/resume", "resumed", True)])
def test_stopped_replacement_returns_to_replacement_not_login(client, path, key, paused):
    """Замена остановлена из-за чужого профиля: «Повторить»/«Продолжить» не должны
    отправить аккаунт во вход — новые данные попали бы в чужой профиль."""
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
        c.execute("INSERT INTO accounts(name, vk_login, vk_password, action, profile_id) "
                  "VALUES('a', 'l', 'p', 'replace', 'P')")
        db.set_status(c, "a", "profile_conflict")
        if paused:
            db.pause_account(c, "a")
    h = _hdr({"id": 555, "username": "ivan"})
    assert client.post(path, json={"names": ["a"]}, headers=h).json()[key] == ["a"]
    with db.connect() as c:
        assert db.get_account(c, "a")["action"] == "replace"
        assert db.accounts_needing_login(c) == []


def test_request_keeps_names_with_spaces(client):
    """Имя профиля с пробелами не режется — одна строка = одна заявка."""
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
    h = _hdr({"id": 555, "username": "ivan"})
    r = client.post("/api/request",
                    json={"names": "1.1.1 Виктор Антонович\n1.1.2 Виктор Дмитриевич",
                          "reason": "suspicious"}, headers=h)
    assert r.status_code == 200 and r.json()["created"] == 2
    board = {i["name"] for i in client.get("/api/board", headers=h).json()["items"]}
    assert board == {"1.1.1 Виктор Антонович", "1.1.2 Виктор Дмитриевич"}


def test_delete_request_removes_junk_and_unlinks_real(client):
    """Удаление заявки: мусорная (без профиля) — целиком, на реальный профиль —
    снятие с доски (аккаунт и профиль остаются, привязка к заявителю убирается)."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.request_replacement(c, "1.1.1 Виктор Антонович", requested_by="@x", requested_chat="555")
        db.request_replacement(c, "vk-real", requested_by="@x", requested_chat="555")
        db.set_cloud_id(c, "vk-real", "cloud-123")     # реальный профиль
    h = _hdr({"id": 777})
    r = client.post("/api/request/delete",
                    json={"names": ["1.1.1 Виктор Антонович", "vk-real"]}, headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["deleted"] == ["1.1.1 Виктор Антонович"] and body["cancelled"] == ["vk-real"]
    with db.connect() as c:
        assert db.get_account(c, "1.1.1 Виктор Антонович") is None    # мусор удалён целиком
        real = db.get_account(c, "vk-real")
    # аккаунт+профиль остались, но снят с доски (нет привязки к заявителю)
    assert real is not None and real["request"] is None and real["requested_chat"] is None
    assert real["cloud_id"] == "cloud-123"


def test_name_from_tg_shown_instead_of_username(client):
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
    # initData с именем из ТГ-профиля
    h = {"X-Telegram-Init-Data": webauth.build_init_data(
        TOKEN, {"id": 555, "username": "ivan", "first_name": "Иван", "last_name": "П"})}
    me = client.get("/api/me", headers=h)
    assert me.status_code == 200 and me.json()["name"] == "Иван П"
    # заявка → в списке аккаунтов заявитель показан именем, а не @ником
    client.post("/api/request", json={"names": "vk-nm", "reason": "ban_hook"}, headers=h)
    accs = client.get("/api/accounts", headers=h).json()["items"]
    row = next(i for i in accs if i["name"] == "vk-nm")
    assert row["requested_by"] == "Иван П" and row["requested_chat"] == "555"


def test_fulfill_sets_replace_action(client):
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        # заявка пришла от сотрудника через бота (не через сайт)
        db.request_replacement(c, "vk-9", requested_by="@ivan", requested_chat="555")
    # выдающий вписывает креды на сайте
    r = client.post("/api/fulfill",
                    json={"items": [{"name": "vk-9", "login": "79990000000", "password": "p"}]},
                    headers=_hdr({"id": 777, "username": "issuer1"}))
    assert r.status_code == 200 and r.json()["done"] == ["vk-9"]
    with db.connect() as c:
        acc = db.get_account(c, "vk-9")
    assert acc["action"] == "replace" and acc["vk_login"] == "+79990000000"


def test_request_on_behalf_of_employee(client):
    """Выдающий оформляет заявку на конкретного сотрудника (target) — она ложится
    под сотрудника, а не под выдающего."""
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
        db.set_role(c, "900", "user")
        db.set_name(c, "900", "Иван Иванов")
    h = _hdr({"id": 555, "username": "iss"})
    r = client.post("/api/request",
                    json={"names": "vk-x", "target": "900", "reason": "ban_hook"}, headers=h)
    assert r.status_code == 200 and r.json()["created"] == 1
    accs = client.get("/api/accounts", headers=h).json()["items"]
    row = next(i for i in accs if i["name"] == "vk-x")
    assert row["requested_chat"] == "900" and row["requested_by"] == "Иван Иванов"
    # панель сразу открывает созданную заявку: у кого она и её id
    assert r.json()["chat"] == "900" and r.json()["ticket"] == row["ticket"] != ""


def test_request_with_proxy_sets_account_proxy(client):
    """Заявка со строкой «имя прокси» сохраняет прокси на аккаунт (для создания
    профиля с ним), имя с пробелами сохраняется целиком."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
    r = client.post("/api/request",
                    json={"names": "1.1.2 Виктор Дмитриевич 1.2.3.4:8000:u:p",
                          "reason": "suspicious"},
                    headers=_hdr({"id": 777}))
    assert r.status_code == 200 and r.json()["created"] == 1
    with db.connect() as c:
        acc = db.get_account(c, "1.1.2 Виктор Дмитриевич")
    assert acc is not None and acc["proxy"] == "1.2.3.4:8000:u:p"
    assert acc["request"] == "requested" and acc["proxy_guess"] == 0   # указан явно


@pytest.mark.parametrize("proxy,ok", [
    ("1.2.3.4:8000", True), ("1.2.3.4:8000:u:p", True), ("proxy.example.com:8000:u:p", True),
    ("1.2.3.4:8000:u:pa:ss", False),      # 5 полей не разберёт решатель капчи
    ("1.2.3.4:8²", False), ("1.2.3.4:٨٠", False),   # не-ASCII «цифры» порта
    ("79991234567:Passw0rd", False),      # логин:пароль от VK вместо прокси
    ("10:30", False), ("1.2.3:8000:u:p", False), ("1.2.3.400:8000", False),
    ("1.2.3.4:80000", False), ("1.2.3.4:8000:u", False), ("1.2.3.4:8000:u:", False),
    ("http://1.2.3.4:8000", False)])
def test_valid_proxy_format(proxy, ok):
    assert webapp._valid_proxy(proxy) is ok


def test_request_with_bad_proxy_is_rejected_whole(client):
    """Последнее слово с двоеточием, но не прокси (здесь логин:пароль VK) — заявку не
    принимаем целиком: иначе мусор лёг бы в БД вместо прокси, и профиль при замене
    создался бы с ним. Сам «прокси» в ответ не повторяем."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        c.execute("INSERT INTO accounts(name, proxy) VALUES('1.1.1 Иван', '1.2.3.4:8000:u:p')")
    r = client.post("/api/request",
                    json={"names": "1.1.2 Пётр\n1.1.1 Иван 79991234567:Passw0rd",
                          "reason": "ban_hook"}, headers=_hdr({"id": 777}))
    assert r.status_code == 400 and "1.1.1 Иван" in r.json()["detail"]
    assert "Passw0rd" not in r.json()["detail"]
    with db.connect() as c:
        assert db.get_account(c, "1.1.1 Иван")["proxy"] == "1.2.3.4:8000:u:p"
        assert db.get_account(c, "1.1.2 Пётр") is None          # пачка не записана частично


@pytest.mark.parametrize("line, expected", [
    ("1.1.1 Иван Петрович", ("1.1.1 Иван Петрович", "", "", "1.1.1 Иван Петрович")),
    ("1.1.1 Иван 1.2.3.4:8000:u:p", ("1.1.1 Иван", "1.2.3.4:8000:u:p", "", "1.1.1 Иван 1.2.3.4:8000:u:p")),
    ("vk-79990000000 proxy.example.com:8000",
     ("vk-79990000000", "proxy.example.com:8000", "", "vk-79990000000 proxy.example.com:8000")),
    # невидимые символы из таблиц и мессенджеров ничего не меняют и слова не склеивают
    ("1.1.1\u200bИван 1.2.3.4:8000:u:p\u202c", ("1.1.1 Иван", "1.2.3.4:8000:u:p", "", "1.1.1 Иван 1.2.3.4:8000:u:p")),
    # логин и пароль после имени — не прокси и не часть имени; исправление — одно имя
    ("1.1.1 Иван 79001234567:S3cret!", ("1.1.1 Иван", "", "creds", "1.1.1 Иван")),
    ("1.1.1 Иван 79001234567:S3cret!: :", ("1.1.1 Иван", "", "creds", "1.1.1 Иван")),
    ("1.1.1 Иван 79001234567:S3cret!: : \u200b", ("1.1.1 Иван", "", "creds", "1.1.1 Иван")),
    ("1.1.1 Иван mail@x.ru:pass", ("1.1.1 Иван", "", "creds", "1.1.1 Иван")),
    ("1.1.1 Иван ivan.petrov:Pass1", ("1.1.1 Иван", "", "creds", "1.1.1 Иван")),
    ("1.1.1 Иван 12:30", ("1.1.1 Иван", "", "creds", "1.1.1 Иван")),
    # …а верный прокси, стоящий после них, при исправлении остаётся
    ("1.1.1 Иван 79001234567:pw 9.9.9.9:80:x:y", ("1.1.1 Иван", "", "creds", "1.1.1 Иван 9.9.9.9:80:x:y")),
    # прокси, но записан неверно — сам не исправляется: угадывать прокси нельзя
    ("1.1.1 Иван 1.2.3.4:99999", ("1.1.1 Иван", "", "proxy", "")),
    ("1.1.1 Иван 1.2.3.4:8000:u", ("1.1.1 Иван", "", "proxy", "")),
    ("1.1.1 Иван http://1.2.3.4:8000", ("1.1.1 Иван", "", "proxy", "")),
    ("1.1.1 Иван user:pass@1.2.3.4:8000", ("1.1.1 Иван", "", "proxy", "")),
    ("1.1.1 Иван localhost:8000", ("1.1.1 Иван", "", "proxy", "")),
    ("1.1.1 Иван 1.2.3.4:8000 user:pass", ("1.1.1 Иван", "", "proxy", "")),          # через пробел
    ("1.1.1 Иван 1.2.3.4:8000:u:p 5.6.7.8:8000:u:p", ("1.1.1 Иван", "", "proxy", "")),  # два прокси
    # двоеточие отдельно от слов: границу имени не угадываем и имя не отдаём
    ("1.1.1 Иван 79001234567 : S3cret!", ("", "", "unclear", "")),
    ("1.1.1 Иван 1.2.3.4 : 8000", ("", "", "unclear", "")),
    ("1.1.1 Иван: 1.2.3.4:8000", ("", "", "unclear", "")),
    ("79001234567:pass", ("", "", "noname", "")),
    ("1.2.3.4:8000:u:p", ("", "", "noname", "")),
    ("   ", ("", "", "", "")),
])
def test_request_line_is_a_name_and_at_most_one_proxy(line, expected):
    assert webapp._parse_request_line(line) == expected


def test_request_with_credentials_after_the_name_is_refused_and_nothing_is_saved(client):
    """Строка «имя логин:пароль: :» раньше целиком становилась именем профиля — с
    паролем внутри. Теперь заявка не создаётся, а в ответе пароля нет."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
    names = "1.1.1 Иван 79001234567:S3cret!: : \u200b\n1.1.2 Пётр"
    r = client.post("/api/request", json={"names": names, "reason": "ban_hook"},
                    headers=_hdr({"id": 777}))
    assert r.status_code == 400
    assert "1.1.1 Иван" in r.json()["detail"] and "S3cret" not in r.text
    assert "79001234567" not in r.text
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0


def test_request_with_a_detached_colon_is_refused_without_echoing_the_line(client):
    """«логин : пароль» через пробелы: где кончается имя, не понять — в ответе только
    номер строки, логин в него попасть не должен."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
    r = client.post("/api/request", headers=_hdr({"id": 777}),
                    json={"names": "1.1.2 Пётр\n1.1.1 Иван 79001234567 : S3cret!", "reason": "ban_hook"})
    assert r.status_code == 400 and "строка 2" in r.json()["detail"]
    assert "79001234567" not in r.text and "S3cret" not in r.text
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0


def test_request_preview_names_the_wrong_lines_and_offers_the_cleaned_text(client):
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
    names = ("1.1.1 Иван 79001234567:S3cret!: :\n"
             "1.1.2 Пётр 1.2.3.4:8000:u:p\n"
             "1.1.3 Олег 5.6.7.8:99999\n"
             "\n"
             "79009998877:pass\n"
             "1.1.4 Глеб 79001112233:pw 9.9.9.9:80:x:y\n"
             "1.1.5 Егор\n"
             "1.1.6 Захар 79003334455 : pw")
    r = client.post("/api/request/preview", json={"names": names}, headers=_hdr({"id": 777}))
    body = r.json()
    assert body["wrong"] == [
        {"line": 1, "name": "1.1.1 Иван", "kind": "creds"},
        {"line": 3, "name": "1.1.3 Олег", "kind": "proxy"},
        {"line": 5, "name": "", "kind": "noname"},
        {"line": 6, "name": "1.1.4 Глеб", "kind": "creds"},
        {"line": 8, "name": "", "kind": "unclear"},
    ]
    # исправленный текст: у строк с логином и паролем — имя и прокси; остальное человек
    # правит сам, эти строки возвращаются как набраны
    assert body["fixed"] == ("1.1.1 Иван\n1.1.2 Пётр 1.2.3.4:8000:u:p\n1.1.3 Олег 5.6.7.8:99999\n"
                             "79009998877:pass\n1.1.4 Глеб 9.9.9.9:80:x:y\n1.1.5 Егор\n"
                             "1.1.6 Захар 79003334455 : pw")
    assert "S3cret" not in r.text and "79001112233" not in r.text
    assert body["bad"] == ["1.1.1 Иван", "1.1.3 Олег", "1.1.4 Глеб"]
    # после исправления остаются только строки для ручной правки
    again = client.post("/api/request/preview", json={"names": body["fixed"]},
                        headers=_hdr({"id": 777})).json()
    assert [w["kind"] for w in again["wrong"]] == ["proxy", "noname", "unclear"]


def test_request_preview_of_a_clean_request_has_nothing_to_fix(client):
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
    body = client.post("/api/request/preview", json={"names": "1.1.1 Иван 1.2.3.4:8000:u:p"},
                       headers=_hdr({"id": 777})).json()
    assert body["wrong"] == [] and body["fixed"] == "" and body["bad"] == []


def test_request_preview_shows_change_and_shared(client):
    """Предпросмотр: прокси сменится (было → станет) и такой же уже стоит у других —
    и в базе, и в самой заявке. Ничего не пишет."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        c.execute("INSERT INTO accounts(name, proxy) VALUES('1.1.1 Иван', '1.1.1.1:80:a:b')")
        c.execute("INSERT INTO accounts(name, proxy) VALUES('1.3.1 Олег', '9.9.9.9:80:x:y')")
        c.execute("INSERT INTO accounts(name, proxy, status) VALUES('1.5.1 Снят', '9.9.9.9:80:x:y', 'deleted')")
    r = client.post("/api/request/preview",
                    json={"names": "1.1.1 Иван 9.9.9.9:80:x:y\n1.7.1 Пётр 9.9.9.9:80:x:y"},
                    headers=_hdr({"id": 777}))
    body = r.json()
    assert body["bad"] == []
    assert body["changes"] == [{"name": "1.1.1 Иван", "old": "1.1.1.1:80", "new": "9.9.9.9:80",
                                "same_host": False}]
    shared = {s["name"]: s for s in body["shared"]}
    assert shared["1.1.1 Иван"]["with"] == ["1.7.1 Пётр", "1.3.1 Олег"]   # снятый не в счёт
    assert shared["1.7.1 Пётр"]["with"] == ["1.1.1 Иван", "1.3.1 Олег"]
    with db.connect() as c:
        assert db.get_account(c, "1.1.1 Иван")["proxy"] == "1.1.1.1:80:a:b"


def test_request_preview_hides_staff_data_from_employee(client):
    """Сотруднику: прежний прокси не показываем, чужие аккаунты на том же прокси —
    ни именем, ни счётом; свои (папка с его ником или закреплён за ним) — по имени."""
    with db.connect() as c:
        db.set_role(c, "900", "user")
        db.set_nick(c, "900", "зевс")
        c.execute("INSERT INTO accounts(name, proxy, folder) VALUES('1.1.1 Иван', '1.1.1.1:80:a:b', '[Декстер] Зевс 1')")
        c.execute("INSERT INTO accounts(name, proxy, folder) VALUES('1.3.1 Свой', '9.9.9.9:80:x:y', '[Декстер] Зевс 3')")
        c.execute("INSERT INTO accounts(name, proxy, folder) VALUES('4.4.4 Чужой', '9.9.9.9:80:x:y', 'Дарси 5 пачка')")
        c.execute("INSERT INTO accounts(name, proxy, folder, requested_chat) "
                  "VALUES('6.6.6 Закреплён', '9.9.9.9:80:x:y', 'Новые 2', '900')")
        c.execute("INSERT INTO accounts(name, proxy, folder, requested_chat) "
                  "VALUES('5.5.5 Чужой', '7.7.7.7:80:s:t', 'Дарси 5 пачка', '111')")
    body = client.post("/api/request/preview",
                       json={"names": "1.1.1 Иван 9.9.9.9:80:x:y\n5.5.5 Чужой 7.7.7.7:80:s:t"},
                       headers=_hdr({"id": 900})).json()
    # чужую строку не разбираем вовсе — по ответу не угадать чужой прокси
    assert body["changes"] == [{"name": "1.1.1 Иван", "old": "", "new": "9.9.9.9:80",
                                "same_host": False}]
    assert body["shared"] == [{"name": "1.1.1 Иван", "proxy": "9.9.9.9:80",
                               "with": ["1.3.1 Свой", "6.6.6 Закреплён"]}]


def test_set_proxy_skips_bad_format_and_reports_shared(client, monkeypatch):
    """Неверный формат не сохраняем (bad), правильные из той же пачки — сохраняем;
    общий прокси — предупреждение с именами, не запрет."""
    monkeypatch.setattr(undetectable, "resolve_profile_id",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no api")))
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        c.execute("INSERT INTO accounts(name, proxy) VALUES('a', '1.1.1.1:80:a:b')")
        c.execute("INSERT INTO accounts(name, proxy) VALUES('b', '2.2.2.2:80:a:b')")
        c.execute("INSERT INTO accounts(name, proxy) VALUES('c', '3.3.3.3:80:a:b')")
    h = _hdr({"id": 777})
    r = client.post("/api/profiles/set_proxy", json={"items": [
        {"name": "a", "proxy": "2.2.2.2:80:u:p"}, {"name": "c", "proxy": "10:30"}]}, headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["done"] == ["a"] and body["bad"] == ["c"]
    assert body["shared"] == [{"name": "a", "proxy": "2.2.2.2:80", "with": ["b"]}]
    with db.connect() as c:
        assert db.get_account(c, "a")["proxy"] == "2.2.2.2:80:u:p"
        assert db.get_account(c, "c")["proxy"] == "3.3.3.3:80:a:b"     # мусор не записали


def test_set_proxy_strips_spaces(client, monkeypatch):
    """«ip : порт : логин : пароль» из чата — тот же прокси, без пробелов, а не ошибка."""
    monkeypatch.setattr(undetectable, "resolve_profile_id",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no api")))
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        c.execute("INSERT INTO accounts(name, proxy) VALUES('a', '1.1.1.1:80:a:b')")
    r = client.post("/api/profiles/set_proxy", json={"items": [
        {"name": "a", "proxy": " 2.2.2.2 : 80 :\tu : p "}]}, headers=_hdr({"id": 777}))
    assert r.json()["done"] == ["a"] and r.json()["bad"] == []
    with db.connect() as c:
        assert db.get_account(c, "a")["proxy"] == "2.2.2.2:80:u:p"


def test_set_proxy_swap_is_not_reported_as_shared(client, monkeypatch):
    """Два аккаунта меняются прокси в одной пачке — после записи общих нет, и
    предупреждать не о чем (их старые прокси в БД держателями не считаем)."""
    monkeypatch.setattr(undetectable, "resolve_profile_id",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no api")))
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        c.execute("INSERT INTO accounts(name, proxy) VALUES('a', '1.1.1.1:80:a:b')")
        c.execute("INSERT INTO accounts(name, proxy) VALUES('b', '2.2.2.2:80:a:b')")
    r = client.post("/api/profiles/set_proxy", json={"items": [
        {"name": "a", "proxy": "2.2.2.2:80:a:b"}, {"name": "b", "proxy": "1.1.1.1:80:a:b"}]},
        headers=_hdr({"id": 777}))
    assert r.json()["shared"] == []


def test_set_proxy_preview_reports_changes_and_writes_nothing(client, monkeypatch):
    """Проверка до записи: у кого уже стоит другой прокси (было -> станет), общий и
    неверный формат. В базу и в антик ничего не уходит."""
    called = []
    monkeypatch.setattr(undetectable, "resolve_profile_id", lambda *a, **k: called.append(a) or "1")
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        c.execute("INSERT INTO accounts(name, proxy) VALUES('a', '1.1.1.1:80:a:b')")
        c.execute("INSERT INTO accounts(name, proxy) VALUES('b', '2.2.2.2:80:a:b')")
        c.execute("INSERT INTO accounts(name, proxy) VALUES('c', '3.3.3.3:80:a:b')")
        c.execute("INSERT INTO accounts(name) VALUES('d')")
    r = client.post("/api/profiles/set_proxy/preview", json={"items": [
        {"name": "a", "proxy": "9.9.9.9:80:u:p"},          # другой адрес
        {"name": "b", "proxy": "2.2.2.2:80:a:zzz"},        # тот же адрес, другой пароль
        {"name": "c", "proxy": "3.3.3.3:80:a:b"},          # тот же — не смена
        {"name": "d", "proxy": "2.2.2.2:80:a:b"},          # прежнего не было; общий с b
        {"name": "e", "proxy": "10:30"}]}, headers=_hdr({"id": 777}))
    assert r.status_code == 200
    body = r.json()
    assert body["bad"] == ["e"]
    assert body["changes"] == [
        {"name": "a", "old": "1.1.1.1:80", "new": "9.9.9.9:80", "same_host": False},
        {"name": "b", "old": "2.2.2.2:80", "new": "2.2.2.2:80", "same_host": True}]
    assert {"name": "d", "proxy": "2.2.2.2:80", "with": ["b"]} in body["shared"]
    assert not called
    with db.connect() as c:
        assert db.get_account(c, "a")["proxy"] == "1.1.1.1:80:a:b"
        assert not db.get_account(c, "d")["proxy"]


def test_set_proxy_preview_uses_shown_when_db_is_empty(client):
    """Прокси стоит только на профиле в антике (в базе пусто): панель присылает то, что
    показывала в поле, и смену видно. Если в базе прокси есть — верим базе, не клиенту.
    Мусор в shown не принимаем."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        c.execute("INSERT INTO accounts(name) VALUES('a')")
        c.execute("INSERT INTO accounts(name, proxy) VALUES('b', '2.2.2.2:80:a:b')")
        c.execute("INSERT INTO accounts(name) VALUES('c')")
        c.execute("INSERT INTO accounts(name) VALUES('d')")
    body = client.post("/api/profiles/set_proxy/preview", json={"items": [
        {"name": "a", "proxy": "9.9.9.9:80:u:p", "shown": "u:p@1.1.1.1:80"},
        {"name": "b", "proxy": "9.9.9.8:80:u:p", "shown": "7.7.7.7:80:x:y"},
        {"name": "c", "proxy": "9.9.9.7:80:u:p", "shown": "9.9.9.7:80:u:p"},
        {"name": "d", "proxy": "9.9.9.6:80:u:p", "shown": "не прокси"}]},
        headers=_hdr({"id": 777})).json()
    assert body["changes"] == [
        {"name": "a", "old": "1.1.1.1:80", "new": "9.9.9.9:80", "same_host": False},
        {"name": "b", "old": "2.2.2.2:80", "new": "9.9.9.8:80", "same_host": False}]


def test_set_proxy_returns_changes_with_prev_for_undo(client, monkeypatch):
    """Запись возвращает, что стояло до неё: панель показывает «было -> стало» и по
    кнопке возвращает прежний прокси целиком (prev)."""
    monkeypatch.setattr(undetectable, "resolve_profile_id",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no api")))
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        c.execute("INSERT INTO accounts(name, proxy) VALUES('a', '1.1.1.1:80:a:b')")
        c.execute("INSERT INTO accounts(name) VALUES('b')")
    h = _hdr({"id": 777})
    body = client.post("/api/profiles/set_proxy", json={"items": [
        {"name": "a", "proxy": "9.9.9.9:80:u:p"}, {"name": "b", "proxy": "8.8.8.8:80:u:p"}]},
        headers=h).json()
    assert body["done"] == ["a", "b"]
    assert body["changes"] == [{"name": "a", "old": "1.1.1.1:80", "new": "9.9.9.9:80",
                                "same_host": False, "prev": "1.1.1.1:80:a:b", "guess": False}]
    back = client.post("/api/profiles/set_proxy", json={"items": [
        {"name": "a", "proxy": body["changes"][0]["prev"]}]}, headers=h).json()
    assert back["done"] == ["a"]
    with db.connect() as c:
        assert db.get_account(c, "a")["proxy"] == "1.1.1.1:80:a:b"


def test_set_proxy_undo_keeps_guess_flag_and_plain_format(client, monkeypatch):
    """Прежний прокси был догадкой из пачки и записан как login:pass@host:port: prev
    приходит в виде, который принимает назначение, а возврат сохраняет пометку «проверьте»."""
    monkeypatch.setattr(undetectable, "resolve_profile_id",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no api")))
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        c.execute("INSERT INTO accounts(name, proxy, proxy_guess) VALUES('a', 'u:p@1.1.1.1:80', 1)")
    h = _hdr({"id": 777})
    ch = client.post("/api/profiles/set_proxy", json={"items": [
        {"name": "a", "proxy": "9.9.9.9:80:x:y"}]}, headers=h).json()["changes"][0]
    assert ch["prev"] == "1.1.1.1:80:u:p" and ch["guess"] is True
    with db.connect() as c:
        assert db.get_account(c, "a")["proxy_guess"] == 0          # ручная правка — подтверждён
    client.post("/api/profiles/set_proxy", json={"items": [
        {"name": "a", "proxy": ch["prev"], "guess": ch["guess"]}]}, headers=h)
    with db.connect() as c:
        acc = db.get_account(c, "a")
        assert acc["proxy"] == "1.1.1.1:80:u:p" and acc["proxy_guess"] == 1


def test_set_proxy_repeated_name_counts_the_row_that_is_written(client, monkeypatch):
    """Имя дважды в одной пачке: пишется последняя строка, по ней и считаем смену."""
    monkeypatch.setattr(undetectable, "resolve_profile_id",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no api")))
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        c.execute("INSERT INTO accounts(name, proxy) VALUES('a', '1.1.1.1:80:a:b')")
    body = client.post("/api/profiles/set_proxy", json={"items": [
        {"name": "a", "proxy": "9.9.9.9:80:u:p"}, {"name": "a", "proxy": "1.1.1.1:80:a:b"}]},
        headers=_hdr({"id": 777})).json()
    assert body["done"] == ["a"] and body["changes"] == [] and body["shared"] == []
    with db.connect() as c:
        assert db.get_account(c, "a")["proxy"] == "1.1.1.1:80:a:b"


def test_set_proxy_reports_profiles_where_proxy_did_not_apply(client, monkeypatch):
    """Прокси в базе записан всегда; на профиль в антике — у кого вышло. Не вышло —
    отдаём имя (раньше молча глотали). Профиля нет — не ошибка: прокси возьмёт создание."""
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [
        {"id": "P1", "name": "a"}, {"id": "P2", "name": "b"}])
    applied = []

    def upd(pid, cfg):
        if pid == "P2":
            raise undetectable.UndetectableError("отказ")
        applied.append((pid, cfg["proxy"]))
        return {}
    monkeypatch.setattr(undetectable, "update_profile", upd)
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        for n in ("a", "b", "c"):
            c.execute("INSERT INTO accounts(name) VALUES(?)", (n,))
    body = client.post("/api/profiles/set_proxy", json={"items": [
        {"name": n, "proxy": "9.9.9.9:80:u:p"} for n in ("a", "b", "c")]},
        headers=_hdr({"id": 777})).json()
    assert body["done"] == ["a", "b", "c"]
    assert body["profile_failed"] == ["b"] and body["antik_down"] is False
    assert [p for p, _ in applied] == ["P1"]
    with db.connect() as c:
        assert all(db.get_account(c, n)["proxy"] == "9.9.9.9:80:u:p" for n in ("a", "b", "c"))


def test_set_proxy_antik_down_marks_all_as_not_applied(client):
    """Антик не ответил на /list (в тестах он всегда недоступен) — не знаем, у кого есть
    профиль, поэтому «не встал» у всех; в базу записано."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        c.execute("INSERT INTO accounts(name) VALUES('a')")
    body = client.post("/api/profiles/set_proxy", json={"items": [
        {"name": "a", "proxy": "9.9.9.9:80:u:p"}]}, headers=_hdr({"id": 777})).json()
    assert body["profile_failed"] == ["a"] and body["antik_down"] is True
    with db.connect() as c:
        assert db.get_account(c, "a")["proxy"] == "9.9.9.9:80:u:p"


def test_proxy_autofill_reports_failed_profiles_and_normalizes(client, monkeypatch):
    """Прокси из пачки (у соседа записан как login:pass@host) встаёт на профиль в виде
    host:port:login:pass; не встал — имя в profile_failed."""
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [
        {"id": "P1", "name": "1.2.3 Б"}, {"id": "P2", "name": "1.2.4 В"}])
    sent = []

    def upd(pid, cfg):
        if pid == "P2":
            raise undetectable.UndetectableError("x")
        sent.append(cfg["proxy"])
        return {}
    monkeypatch.setattr(undetectable, "update_profile", upd)
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        c.execute("INSERT INTO accounts(name, proxy) VALUES('1.1.3 А', 'a:b@1.1.1.1:80')")
        c.execute("INSERT INTO accounts(name, proxy) VALUES('1.1.4 Г', '2.2.2.2:80:a:b')")
        c.execute("INSERT INTO accounts(name) VALUES('1.2.3 Б')")
        c.execute("INSERT INTO accounts(name) VALUES('1.2.4 В')")
    body = client.post("/api/proxy_autofill", json={"names": ["1.2.3 Б", "1.2.4 В"]},
                       headers=_hdr({"id": 777})).json()
    assert body["filled"] == ["1.2.3 Б", "1.2.4 В"] and body["profile_failed"] == ["1.2.4 В"]
    assert sent == ["http://1.1.1.1:80:a:b"]


def test_proxy_not_applied_is_retried_with_current_db_value(client, monkeypatch, capsys):
    """Антик отказал на пару секунд — повторяем сами (раньше человек жал «Повторить»). За
    паузу прокси сменили — ставим новый. Уже вставшим второй раз не ставим."""
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [
        {"id": "P1", "name": "a"}, {"id": "P2", "name": "b"}])
    calls, naps = [], []

    def upd(pid, cfg):
        calls.append((pid, cfg["proxy"]))
        if pid == "P2" and len([c for c in calls if c[0] == "P2"]) == 1:
            raise undetectable.UndetectableError("busy")
        return {}

    def nap(s):
        naps.append(s)
        with db.connect() as c:
            db.set_proxy(c, "b", "5.5.5.5:80:u:p")
    monkeypatch.setattr(undetectable, "update_profile", upd)
    monkeypatch.setattr(webapp, "PROXY_RETRY_PAUSES", (2, 4))
    monkeypatch.setattr(webapp.time, "sleep", nap)
    with db.connect() as c:
        for n in ("a", "b"):
            c.execute("INSERT INTO accounts(name, proxy) VALUES(?, '9.9.9.9:80:u:p')", (n,))
    r = webapp._apply_profile_proxies([("a", "9.9.9.9:80:u:p"), ("b", "9.9.9.9:80:u:p")], "http")
    assert r == ([], False) and naps == [2]
    assert calls == [("P1", "http://9.9.9.9:80:u:p"), ("P2", "http://9.9.9.9:80:u:p"),
                     ("P2", "http://5.5.5.5:80:u:p")]


def test_proxy_retry_gives_up_and_logs_reason_without_secrets(client, monkeypatch):
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [{"id": "P1", "name": "a"}])
    calls = []

    def upd(pid, cfg):
        calls.append(pid)
        raise undetectable.UndetectableError("Profile is locked " + cfg["proxy"])
    monkeypatch.setattr(undetectable, "update_profile", upd)
    monkeypatch.setattr(webapp, "PROXY_RETRY_PAUSES", (0, 0))
    assert webapp._apply_profile_proxies([("a", "9.9.9.9:80:user1:secret1")], "http") == (["a"], False)
    out = webapp.LOG_FILE.read_text(encoding="utf-8")
    assert len(calls) == 3 and "Profile is locked" in out and "secret1" not in out
    # время вышло (антик висит) — больше не повторяем
    calls.clear()
    monkeypatch.setattr(webapp, "PROXY_RETRY_BUDGET", -1)
    assert webapp._apply_profile_proxies([("a", "9.9.9.9:80:u:p")], "http")[0] == ["a"]
    assert len(calls) == 1


def test_reapply_proxy_uses_current_db_value_and_never_writes(client, monkeypatch):
    """«Повторить» ставит на профиль то, что в базе сейчас (его могли сменить, пока окно
    было открыто), и базу не трогает: пометка «догадка» остаётся."""
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [{"id": "P1", "name": "a"}])
    sent = []
    monkeypatch.setattr(undetectable, "update_profile", lambda pid, cfg: sent.append((pid, cfg["proxy"])) or {})
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        c.execute("INSERT INTO accounts(name, proxy, proxy_guess) VALUES('a', '3.3.3.3:80:u:p', 1)")
        c.execute("INSERT INTO accounts(name) VALUES('b')")
    body = client.post("/api/profiles/reapply_proxy", json={"names": ["a", "b"]},
                       headers=_hdr({"id": 777})).json()
    assert body == {"applied": ["a"], "noproxy": ["b"], "profile_failed": [], "antik_down": False}
    assert sent == [("P1", "http://3.3.3.3:80:u:p")]
    with db.connect() as c:
        acc = db.get_account(c, "a")
        assert acc["proxy"] == "3.3.3.3:80:u:p" and acc["proxy_guess"] == 1


def test_set_proxy_preview_is_staff_only(client):
    with db.connect() as c:
        db.set_role(c, "555", "user")
    r = client.post("/api/profiles/set_proxy/preview",
                    json={"items": [{"name": "a", "proxy": "9.9.9.9:80:u:p"}]}, headers=_hdr({"id": 555}))
    assert r.status_code == 403
    r = client.post("/api/profiles/reapply_proxy", json={"names": ["a"]}, headers=_hdr({"id": 555}))
    assert r.status_code == 403


def test_request_preview_marks_same_host_change(client):
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        c.execute("INSERT INTO accounts(name, proxy) VALUES('1.1.1 Иван', '1.1.1.1:80:a:b')")
    body = client.post("/api/request/preview", json={"names": "1.1.1 Иван 1.1.1.1:80:a:c"},
                       headers=_hdr({"id": 777})).json()
    assert body["changes"] == [{"name": "1.1.1 Иван", "old": "1.1.1.1:80", "new": "1.1.1.1:80",
                                "same_host": True}]


def test_request_without_proxy_still_works(client):
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
    r = client.post("/api/request", json={"names": "1.1.2 Виктор Дмитриевич", "reason": "ban_hook"},
                    headers=_hdr({"id": 777}))
    assert r.json()["created"] == 1
    with db.connect() as c:
        acc = db.get_account(c, "1.1.2 Виктор Дмитриевич")
    assert acc["request"] == "requested" and not (acc["proxy"] or "")   # имя целиком, прокси нет


def test_issuer_orders_and_fulfills_own(client):
    """Выдающий сам заказывает замену на себя и сам же её выдаёт (self-serve)."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
    h = _hdr({"id": 777, "username": "iss"})
    # заказ на себя
    r = client.post("/api/request", json={"names": "vk-self", "reason": "ban_hook"}, headers=h)
    assert r.status_code == 200 and r.json()["created"] == 1
    # заявка числится за ним самим (его chat_id) и ждёт выдачи
    accs = client.get("/api/accounts", headers=h).json()["items"]
    row = next(i for i in accs if i["name"] == "vk-self")
    assert row["requested_chat"] == "777" and row["status"] == "requested"
    # он же её выдаёт — та же ручка /api/fulfill
    f = client.post("/api/fulfill",
                    json={"items": [{"name": "vk-self", "login": "79990000000", "password": "p"}]},
                    headers=h)
    assert f.status_code == 200 and f.json()["done"] == ["vk-self"]
    with db.connect() as c:
        acc = db.get_account(c, "vk-self")
    assert acc["action"] == "replace" and acc["status"] == "fulfilled"


def test_draft_saves_creds_without_issuing(client):
    """Черновик кредов под заявку: пишется в аккаунт (виден всем выдающим), но
    выдачу НЕ запускает — статус остаётся requested, action не ставится."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
    h = _hdr({"id": 777, "username": "iss"})
    client.post("/api/request", json={"names": "vk-d", "reason": "ban_hook"}, headers=h)
    r = client.post("/api/draft",
                    json={"items": [{"name": "vk-d", "login": "79990000000", "password": "pw"}]},
                    headers=h)
    assert r.status_code == 200 and r.json()["saved"] == ["vk-d"]
    accs = client.get("/api/accounts", headers=h).json()["items"]
    row = next(i for i in accs if i["name"] == "vk-d")
    assert row["login"] == "79990000000" and row["password"] == "pw"   # подтянется у всех
    with db.connect() as c:
        acc = db.get_account(c, "vk-d")
    assert acc["status"] == "requested" and not (acc["action"] or "")   # выдача не запущена


def test_draft_ignored_for_non_request(client):
    """Черновик не перезаписывает креды аккаунта вне заявки (request != 'requested')."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.queue_replacement(c, "vk-live", "orig_login", "orig_pw")   # выдан, request=NULL
    r = client.post("/api/draft",
                    json={"items": [{"name": "vk-live", "login": "hack", "password": "hack"}]},
                    headers=_hdr({"id": 777}))
    assert r.json()["saved"] == []
    with db.connect() as c:
        acc = db.get_account(c, "vk-live")
    assert acc["vk_login"] == "orig_login"   # не тронуто


def test_account_log_records_events(client):
    """Per-account лог пишет заявку, выдачу и смены статуса; у статуса есть label."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
    h = _hdr({"id": 777})
    client.post("/api/request", json={"names": "vk-log", "reason": "ban_hook"}, headers=h)
    client.post("/api/fulfill",
                json={"items": [{"name": "vk-log", "login": "79990000000", "password": "p"}]},
                headers=h)
    with db.connect() as c:
        db.set_status(c, "vk-log", "flood_control")
    r = client.get("/api/account_log?name=vk-log", headers=h)
    assert r.status_code == 200
    items = r.json()["items"]
    kinds = {it["kind"] for it in items}
    assert {"request", "fulfilled", "status"} <= kinds
    st = next(it for it in items if it["kind"] == "status")
    assert st.get("label")            # человекочитаемый ярлык статуса


def test_set_proxy_saves_to_db(client, monkeypatch):
    """Назначение прокси пачкой пишет прокси в БД (даже если профиля в Undetectable нет)."""
    from core import undetectable

    def _no_api(*a, **k):
        raise RuntimeError("no undetectable in tests")
    monkeypatch.setattr(undetectable, "resolve_profile_id", _no_api)
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        c.execute("INSERT INTO accounts(name) VALUES('vk-p')")
    r = client.post("/api/profiles/set_proxy",
                    json={"items": [{"name": "vk-p", "proxy": "1.2.3.4:8000:u:p"}]},
                    headers=_hdr({"id": 777}))
    assert r.status_code == 200 and r.json()["done"] == ["vk-p"]
    with db.connect() as c:
        row = db.get_account(c, "vk-p")
    assert row["proxy"] == "1.2.3.4:8000:u:p" and row["proxy_guess"] == 0   # ручной = подтверждён


def test_proxy_autofill_from_same_number_other_pack(client, monkeypatch):
    """Автозаполнение прокси: тот же A и C (номер+подаккаунт), другая пачка B —
    1.1.2 берёт прокси у 1.5.2 и помечается флагом «проверить»."""
    from core import undetectable

    def _no_api(*a, **k):
        raise RuntimeError("no api")
    monkeypatch.setattr(undetectable, "resolve_profile_id", _no_api)
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        c.execute("INSERT INTO accounts(name, proxy) VALUES('1.5.2 Иван','1.2.3.4:8000:u:p')")
        c.execute("INSERT INTO accounts(name) VALUES('1.1.2 Пётр')")   # тот же A=1,C=2, B другой
    r = client.post("/api/proxy_autofill", json={"names": ["1.1.2 Пётр"]},
                    headers=_hdr({"id": 777}))
    assert r.status_code == 200 and r.json()["filled"] == ["1.1.2 Пётр"]
    with db.connect() as c:
        row = db.get_account(c, "1.1.2 Пётр")
    assert row["proxy"] == "1.2.3.4:8000:u:p" and row["proxy_guess"] == 1   # флаг «проверить»


# --- причина замены + очередь уведомлений ------------------------------------

def test_request_rejects_missing_or_bad_reason(client):
    """Причина обязательна: пусто/«Другое без текста» → 400."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
    h = _hdr({"id": 777})
    assert client.post("/api/request", json={"names": "vk-1"}, headers=h).status_code == 400
    assert client.post("/api/request", json={"names": "vk-1", "reason": ""},
                       headers=h).status_code == 400
    assert client.post("/api/request", json={"names": "vk-1", "reason": "other"},
                       headers=h).status_code == 400          # «Другое» без текста
    assert client.post("/api/request", json={"names": "vk-1", "reason": "wat"},
                       headers=h).status_code == 400          # неизвестный код


def test_reason_saved_to_account_and_replacement(client):
    """Причина пишется и в accounts, и в replacements; «Другое» — с текстом."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
    h = _hdr({"id": 777})
    client.post("/api/request", json={"names": "vk-r", "reason": "suspicious"}, headers=h)
    client.post("/api/request", json={"names": "vk-o", "reason": "other:залил не то"}, headers=h)
    with db.connect() as c:
        assert db.get_account(c, "vk-r")["reason"] == "suspicious"
        assert db.get_account(c, "vk-o")["reason"] == "other:залил не то"
        rr = db.replacements_for(c, "vk-r")
    assert rr and rr[0]["reason"] == "suspicious"
    # человекочитаемая подпись в ворклисте
    accs = client.get("/api/accounts", headers=h).json()["items"]
    assert next(i for i in accs if i["name"] == "vk-r")["reason_label"] == bot.reason_label("suspicious")


def test_request_does_not_enqueue_staff_notification(client):
    """Новая заявка НЕ шлёт уведомление штату (убрали как лишний шум)."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")          # штат = он сам (issuer)
    h = _hdr({"id": 777})
    client.post("/api/request", json={"names": "vk-n", "reason": "ban_hook"}, headers=h)
    with db.connect() as c:
        pend = db.take_unsent(c)
    assert not any("vk-n" in n["text"] for n in pend)


def test_fulfill_no_notification_but_login_notifies_ready(client):
    """«Взято в работу» (fulfill) больше НЕ шлём; «замена готова» (logged_in) — шлём."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.request_replacement(c, "vk-f", requested_by="@u", requested_chat="555", reason="ban_hook")
    client.post("/api/fulfill",
                json={"items": [{"name": "vk-f", "login": "79990000000", "password": "p"}]},
                headers=_hdr({"id": 777}))
    with db.connect() as c:
        pend = db.take_unsent(c)
        assert not any("работу" in n["text"] for n in pend)   # «взято в работу» убрано
        if pend:
            db.mark_sent(c, [n["id"] for n in pend])
        db.set_status(c, "vk-f", "logged_in")             # успешный вход
        pend2 = db.take_unsent(c)
    assert any(n["chat_id"] == "555" and "готова" in n["text"] for n in pend2)


def test_take_unsent_and_mark_sent(client):
    """mark_sent убирает из очереди неотправленных."""
    with db.connect() as c:
        db.enqueue_notify(c, "555", "hi")
        first = db.take_unsent(c)
        assert len(first) == 1
        db.mark_sent(c, [first[0]["id"]])
        assert db.take_unsent(c) == []


def test_take_unsent_reserves_batch(client):
    """take_unsent резервирует пачку (taken_at): повторный вызов сразу её не отдаёт —
    защита от дублей, если бот упал между отправкой и пометкой."""
    with db.connect() as c:
        db.enqueue_notify(c, "555", "one")
        assert len(db.take_unsent(c)) == 1
        assert db.take_unsent(c) == []                 # уже взято в работу


def test_failed_notification_is_retried_then_dropped(client):
    """Временный сбой отправки НЕ теряет уведомление: возвращается в очередь и
    повторяется, а после исчерпания попыток больше не берётся."""
    with db.connect() as c:
        db.enqueue_notify(c, "555", "retry me")
        for i in range(db.NOTIFY_MAX_ATTEMPTS):
            batch = db.take_unsent(c)
            assert len(batch) == 1, f"пропало на попытке {i+1}"
            db.mark_failed(c, [batch[0]["id"]], "TimedOut")
        assert db.take_unsent(c) == []                 # попытки исчерпаны
        row = c.execute("SELECT sent_at, attempts, last_error FROM notifications").fetchone()
    assert row["sent_at"] is None and row["attempts"] == db.NOTIFY_MAX_ATTEMPTS
    assert "TimedOut" in (row["last_error"] or "")


def test_permanent_failure_is_dropped_at_once(client):
    """Безнадёжная ошибка (бот заблокирован) гасит запись сразу, без повторов."""
    with db.connect() as c:
        db.enqueue_notify(c, "555", "blocked")
        batch = db.take_unsent(c)
        db.mark_failed(c, [batch[0]["id"]], "Forbidden", exhaust=True)
        assert db.take_unsent(c) == []


def test_purge_notifications_keeps_recent(client):
    """Чистка убирает старые отправленные, свежие и неотправленные не трогает."""
    with db.connect() as c:
        db.enqueue_notify(c, "555", "old sent", now="2020-01-01T00:00:00+00:00")
        db.mark_sent(c, [1], now="2020-01-01T00:00:00+00:00")
        db.enqueue_notify(c, "555", "fresh unsent")
        gone = db.purge_notifications(c, keep_days=14)
        left = [r["text"] for r in c.execute("SELECT text FROM notifications")]
    assert gone == 1 and left == ["fresh unsent"]


def test_done_notified_once_per_replacement(client):
    """«Замена готова» уходит один раз за замену: повторный вход того же аккаунта
    (ретрай через недели) сотрудника больше не дёргает."""
    with db.connect() as c:
        db.request_replacement(c, "acc-d", requested_by="@u", requested_chat="555", reason="ban_hook")
        db.fulfill_request(c, "acc-d", "+79990000000", "pw")
        db.set_status(c, "acc-d", "logged_in")            # замена закрыта
        db.set_status(c, "acc-d", "failed")
        db.set_status(c, "acc-d", "logged_in")            # повторный вход вне заявки
        texts = [r["text"] for r in c.execute("SELECT text FROM notifications ORDER BY id")]
    assert sum(1 for t in texts if "готова" in t) == 1


def test_batch_replacement_does_not_notify_taken(client):
    """Пакетная вставка больше НЕ шлёт «взято в работу» (убрали как лишний шум)."""
    with db.connect() as c:
        db.request_replacement(c, "acc-b", requested_by="@u", requested_chat="555", reason="ban_hook")
        db.queue_replacement(c, "acc-b", "+79990000000", "pw")
        texts = [r["text"] for r in c.execute("SELECT text FROM notifications WHERE chat_id='555'")]
    assert not any("работу" in t for t in texts)


def test_user_cannot_hijack_foreign_account(client):
    """Сотрудник не может заявкой перехватить чужой аккаунт и прочитать его креды."""
    with db.connect() as c:
        db.set_role(c, "555", "user")
        db.queue_replacement(c, "victim", "+79990000000", "SECRET")   # чужой, с кредами
        c.execute("UPDATE accounts SET requested_chat='200' WHERE name='victim'")
    h = _hdr({"id": 555})
    r = client.post("/api/request", json={"names": "victim", "reason": "ban_hook"}, headers=h)
    assert r.status_code == 403                       # перехват запрещён
    with db.connect() as c:
        acc = db.get_account(c, "victim")
    assert acc["requested_chat"] == "200"             # владелец не изменился
    assert acc["vk_password"] == "SECRET"             # креды на месте
    assert client.get("/api/board", headers=h).json()["items"] == []   # чужого не видит


def test_board_hides_creds_from_employee(client):
    """Сотруднику доска отдаёт статусы, но НЕ логин/пароль/прокси."""
    with db.connect() as c:
        db.set_role(c, "555", "user")
        db.set_role(c, "777", "issuer")
        db.request_replacement(c, "mine", requested_by="@u", requested_chat="555", reason="ban_hook")
        db.save_draft(c, "mine", "+79990000001", "pw")
    emp = client.get("/api/board", headers=_hdr({"id": 555})).json()["items"][0]
    assert "password" not in emp and "login" not in emp and "proxy" not in emp
    assert emp["status"] == "requested"                # статус виден
    with db.connect() as c:                            # у выдающего своя заявка с кредами
        db.request_replacement(c, "iss", requested_by="@i", requested_chat="777", reason="ban_hook")
        db.save_draft(c, "iss", "+79990000002", "pw2")
    iss = client.get("/api/board", headers=_hdr({"id": 777})).json()["items"][0]
    assert iss["password"] == "pw2"                    # выдающему креды нужны


def test_request_clears_pending_action(client):
    """Новая заявка снимает незавершённую команду (replace), чтобы воркер не
    пересоздал живой профиль под заявкой."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.queue_replacement(c, "acc-a", "+79990000000", "pw")   # action='replace'
        assert db.get_account(c, "acc-a")["action"] == "replace"
    r = client.post("/api/request", json={"names": "acc-a", "reason": "ban_hook"},
                    headers=_hdr({"id": 777}))
    assert r.status_code == 200
    with db.connect() as c:
        acc = db.get_account(c, "acc-a")
    assert not (acc["action"] or "") and acc["status"] == "requested"


def test_request_warns_about_unknown_profile_names(client, monkeypatch):
    """Опечатку в имени ловим сразу при создании заявки: имя, которого нет в
    Undetectable, возвращается в `unknown` (заявка при этом создаётся)."""
    monkeypatch.setattr(bot, "_unknown_profiles", lambda names: {n for n in names if "typo" in n})
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
    r = client.post("/api/request", json={"names": "good-acc\ntypo-acc", "reason": "ban_hook"},
                    headers=_hdr({"id": 777}))
    assert r.status_code == 200
    body = r.json()
    assert body["created"] == 2 and body["unknown"] == ["typo-acc"]


def test_request_unknown_check_survives_undetectable_outage(client, monkeypatch):
    """Если Undetectable недоступен — проверка имён не ломает создание заявки."""
    def boom(names):
        raise RuntimeError("no antidetect")
    monkeypatch.setattr(undetectable, "find_profiles_by_name", boom)
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
    r = client.post("/api/request", json={"names": "acc-x", "reason": "ban_hook"},
                    headers=_hdr({"id": 777}))
    assert r.status_code == 200 and r.json()["created"] == 1


def test_fulfill_blocked_when_no_profile_and_no_proxy(client, monkeypatch):
    """Профиля в антике нет и прокси не задан → выдачу не запускаем: создавать профиль
    не из чего, а раньше это уводило аккаунт в цикл «профиль не найден»."""
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [])   # антик пуст
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.request_replacement(c, "no-prof", requested_by="@u", requested_chat="555",
                               reason="ban_hook")
    r = client.post("/api/fulfill",
                    json={"items": [{"name": "no-prof", "login": "79990000000", "password": "p"}]},
                    headers=_hdr({"id": 777}))
    assert r.status_code == 200
    assert r.json()["need_proxy"] == ["no-prof"] and r.json()["done"] == []
    with db.connect() as c:
        acc = db.get_account(c, "no-prof")
    assert not (acc["action"] or "") and acc["status"] == "requested"   # замена не поставлена


def test_fulfill_allowed_when_proxy_given(client, monkeypatch):
    """С прокси выдача проходит — профиль создастся при замене."""
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [])
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.request_replacement(c, "with-px", requested_by="@u", requested_chat="555",
                               reason="ban_hook")
        db.set_proxy(c, "with-px", "1.2.3.4:8000:u:p")
    r = client.post("/api/fulfill",
                    json={"items": [{"name": "with-px", "login": "79990000000", "password": "p"}]},
                    headers=_hdr({"id": 777}))
    assert r.json()["done"] == ["with-px"] and r.json()["need_proxy"] == []


def test_fulfill_not_blocked_when_antidetect_down(client, monkeypatch):
    """Undetectable недоступен — проверять нечем, выдачу не блокируем."""
    def boom():
        raise RuntimeError("no antidetect")
    monkeypatch.setattr(undetectable, "list_profiles", boom)
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.request_replacement(c, "acc-q", requested_by="@u", requested_chat="555",
                               reason="ban_hook")
    r = client.post("/api/fulfill",
                    json={"items": [{"name": "acc-q", "login": "79990000000", "password": "p"}]},
                    headers=_hdr({"id": 777}))
    assert r.json()["done"] == ["acc-q"]


def test_retry_and_resume_refuse_account_without_profile(client, monkeypatch):
    """Без профиля «Повторить вход»/«Продолжить» не ставят аккаунт в очередь на вход —
    иначе он опять упирается в «профиль не найден». Нужен «Заменить»."""
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [{"id": "1", "name": "other"}])
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.request_replacement(c, "ghost", requested_by="@u", requested_chat="555",
                               reason="ban_hook")
        db.set_status(c, "ghost", "no_profile")
    h = _hdr({"id": 777})
    r = client.post("/api/retry", json={"names": ["ghost"]}, headers=h).json()
    assert r["retried"] == [] and r["no_profile"] == ["ghost"]
    with db.connect() as c:
        assert db.get_account(c, "ghost")["status"] == "no_profile"   # в вход не ушёл
        db.pause_account(c, "ghost")
    r2 = client.post("/api/resume", json={"names": ["ghost"]}, headers=h).json()
    assert r2["resumed"] == [] and r2["no_profile"] == ["ghost"]


def test_retry_works_when_profile_exists(client, monkeypatch):
    """С живым профилем повтор входа работает как раньше."""
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [{"id": "1", "name": "real"}])
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.request_replacement(c, "real", requested_by="@u", requested_chat="555",
                               reason="ban_hook")
        db.set_status(c, "real", "failed")
    r = client.post("/api/retry", json={"names": ["real"]}, headers=_hdr({"id": 777})).json()
    assert r["retried"] == ["real"]
    with db.connect() as c:
        assert db.get_account(c, "real")["status"] == "created"


def test_board_scope_limit_and_counts(client):
    """Доска: по умолчанию только активные заявки, counts — по ВСЕМ; scope=all
    добавляет завершённые; limit обрезает и выставляет has_more."""
    with db.connect() as c:
        db.set_role(c, "555", "user")
        db.request_replacement(c, "a1", requested_by="@u", requested_chat="555", reason="ban_hook")
        db.request_replacement(c, "a2", requested_by="@u", requested_chat="555", reason="ban_hook")
        db.fulfill_request(c, "a2", "+79990000000", "p")
        db.set_status(c, "a2", "logged_in")            # завершена
    h = _hdr({"id": 555})
    d = client.get("/api/board", headers=h).json()
    assert {i["name"] for i in d["items"]} == {"a1"}    # завершённую не тянем
    assert d["counts"]["total"] == 2
    assert d["counts"]["ready"] == 1 and d["counts"]["waiting"] == 1
    assert d["has_more"] is False
    d_all = client.get("/api/board", params={"scope": "all"}, headers=h).json()
    assert {i["name"] for i in d_all["items"]} == {"a1", "a2"}
    d_lim = client.get("/api/board", params={"scope": "all", "limit": 1}, headers=h).json()
    assert len(d_lim["items"]) == 1 and d_lim["has_more"] is True


def test_repeat_request_updates_reason_in_journal(client):
    """Повторная заявка обновляет причину в журнале, даже если прошлая замена
    осталась незакрытой (капча/ошибка не закрывают запись) — иначе статистика
    банов считала бы старую причину."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.request_replacement(c, "acc-r", requested_by="@u", requested_chat="555",
                               reason="ban_hook")
        db.set_status(c, "acc-r", "captcha")          # замена НЕ закрыта
        db.request_replacement(c, "acc-r", requested_by="@u", requested_chat="555",
                               reason="suspicious")   # новая заявка, другая причина
        rows = db.replacements_for(c, "acc-r")
    assert len(rows) == 1 and rows[0]["reason"] == "suspicious"


def test_second_replacement_after_issue_is_separate_record(client):
    """Если прошлую замену уже выдавали, новая заявка открывает ОТДЕЛЬНУЮ запись,
    иначе две разные замены слиплись бы в одну и статистика занизилась."""
    with db.connect() as c:
        db.request_replacement(c, "acc-s", requested_by="@u", requested_chat="555",
                               reason="ban_hook")
        db.fulfill_request(c, "acc-s", "+79990000000", "pw")   # выдали, но вход не прошёл
        db.set_status(c, "acc-s", "failed")
        db.request_replacement(c, "acc-s", requested_by="@u", requested_chat="555",
                               reason="suspicious")
        rows = db.replacements_for(c, "acc-s")
    assert len(rows) == 2
    assert {r["reason"] for r in rows} == {"ban_hook", "suspicious"}


def test_reason_text_is_trimmed_and_capped(client):
    """Свободная причина: переносы схлопываются, длина режется — длинный текст ломал
    уведомление в Telegram и раздувал статистику."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
    long_txt = "A" * 5000 + "\n\nподделка системного сообщения"
    r = client.post("/api/request", json={"names": "acc-l", "reason": "other:" + long_txt},
                    headers=_hdr({"id": 777}))
    assert r.status_code == 200
    with db.connect() as c:
        saved = db.get_account(c, "acc-l")["reason"]
    assert len(saved) <= len("other:") + bot.REASON_TEXT_MAX
    assert "\n" not in saved                   # переносы схлопнуты, длина обрезана


def test_status_reasons_collapse_free_text(client):
    """В статистике произвольные причины схлопываются в один бакет «Другое»."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
    h = _hdr({"id": 777})
    for i, why in enumerate(["other:первая", "other:вторая", "other:третья", "ban_hook"]):
        client.post("/api/request", json={"names": f"acc-{i}", "reason": why}, headers=h)
    by = {r["reason"]: r["count"] for r in client.get("/api/status", headers=h).json()["reasons"]}
    assert by.get("other") == 3 and by.get("ban_hook") == 1


def test_status_includes_reasons(client):
    """/api/status отдаёт разбивку по причинам."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
    h = _hdr({"id": 777})
    client.post("/api/request", json={"names": "a\nb", "reason": "ban_hook"}, headers=h)
    client.post("/api/request", json={"names": "c", "reason": "suspicious"}, headers=h)
    s = client.get("/api/status", headers=h).json()
    by = {r["reason"]: r["count"] for r in s["reasons"]}
    assert by.get("ban_hook") == 2 and by.get("suspicious") == 1
    assert s["requested_week"] >= 3


def test_proxy_autofill_nofound_other_number(client, monkeypatch):
    """Другой номер аккаунта (A) — не совпадает по (A,C), берём только своих."""
    from core import undetectable

    def _no_api(*a, **k):
        raise RuntimeError("no api")
    monkeypatch.setattr(undetectable, "resolve_profile_id", _no_api)
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        c.execute("INSERT INTO accounts(name, proxy) VALUES('3.1.2 Иван','1.2.3.4:8000:u:p')")
        c.execute("INSERT INTO accounts(name) VALUES('1.1.2 Пётр')")   # A=1 vs 3 — не совпало
    r = client.post("/api/proxy_autofill", json={"names": ["1.1.2 Пётр"]},
                    headers=_hdr({"id": 777}))
    assert r.json()["nofound"] == ["1.1.2 Пётр"]


def test_replace_batch_without_prior_request(client):
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
    # ни одной заявки заранее — прямая пакетная замена всё равно ставит в очередь
    r = client.post("/api/replace", headers=_hdr({"id": 777}), json={"items": [
        {"name": "vk-a", "login": "79990000000", "password": "p1"},
        {"name": "vk-b", "login": "79991112222", "password": "p2"},
    ]})
    assert r.status_code == 200 and r.json()["done"] == ["vk-a", "vk-b"]
    with db.connect() as c:
        a, b = db.get_account(c, "vk-a"), db.get_account(c, "vk-b")
    assert a["action"] == "replace" and a["vk_login"] == "+79990000000" and a["status"] == "fulfilled"
    assert b["action"] == "replace" and b["vk_password"] == "p2"


def test_replace_skips_incomplete_lines(client):
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
    r = client.post("/api/replace", headers=_hdr({"id": 777}), json={"items": [
        {"name": "vk-ok", "login": "79990000000", "password": "p"},
        {"name": "vk-nopass", "login": "79991112222", "password": ""},
    ]})
    body = r.json()
    assert body["done"] == ["vk-ok"] and "vk-nopass" in body["bad"]


def test_replace_refuses_login_already_issued_to_another_account(client):
    """Логин уже выдан 1.1.1 A — выдать его же 1.7.1 B нельзя; остальные строки
    пачки выдаются как обычно, отказ виден в ответе (taken)."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.queue_replacement(c, "1.1.1 A", "+79990000000", "pw")
    body = client.post("/api/replace", headers=_hdr({"id": 777}), json={"items": [
        {"name": "1.7.1 B", "login": "79990000000", "password": "x"},
        {"name": "1.7.2 C", "login": "79991112222", "password": "x"},
    ]}).json()
    assert body["done"] == ["1.7.2 C"]
    assert len(body["taken"]) == 1
    assert body["taken"][0].startswith("1.7.1 B") and "1.1.1 A" in body["taken"][0]
    with db.connect() as c:
        assert db.get_account(c, "1.7.1 B") is None           # дубль не завели


def test_replace_refuses_same_login_twice_in_one_batch(client):
    """Один логин дважды в одной пачке: первая строка выдаётся, вторая — отказ."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
    body = client.post("/api/replace", headers=_hdr({"id": 777}), json={"items": [
        {"name": "1.1.1 A", "login": "79990000000", "password": "x"},
        {"name": "1.7.1 B", "login": "+79990000000", "password": "x"},
    ]}).json()
    assert body["done"] == ["1.1.1 A"] and len(body["taken"]) == 1


def test_fulfill_refuses_login_already_issued_to_another_account(client):
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.queue_replacement(c, "1.1.1 A", "+79990000000", "pw")
        db.request_replacement(c, "1.7.1 B")
    body = client.post("/api/fulfill", headers=_hdr({"id": 777}), json={"items": [
        {"name": "1.7.1 B", "login": "79990000000", "password": "x"},
    ]}).json()
    assert body["done"] == [] and len(body["taken"]) == 1


def test_replace_requires_issuer_or_admin(client):
    with db.connect() as c:
        db.set_role(c, "555", "user")
    assert client.post("/api/replace", headers=_hdr({"id": 555}),
                       json={"items": [{"name": "vk-x", "login": "7999", "password": "p"}]}
                       ).status_code == 403


def test_accounts_list_requires_role(client):
    with db.connect() as c:
        db.set_role(c, "555", "user")
        db.request_replacement(c, "vk-1")
        db.set_status(c, "vk-1", "failed")
    # сотрудник не видит общий список
    assert client.get("/api/accounts", headers=_hdr({"id": 555})).status_code == 403
    # выдающему — можно, и статус классифицирован
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
    r = client.get("/api/accounts", headers=_hdr({"id": 777}))
    assert r.status_code == 200
    item = next(i for i in r.json()["items"] if i["name"] == "vk-1")
    assert item["cls"] == "problem" and item["label"]


def test_retry_only_problem_status(client):
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.request_replacement(c, "vk-bad")
        db.set_status(c, "vk-bad", "failed")
        db.increment_attempts(c, "vk-bad")
        db.request_replacement(c, "vk-ok")            # requested → не проблема
    r = client.post("/api/retry", json={"names": ["vk-bad", "vk-ok"]},
                    headers=_hdr({"id": 777}))
    body = r.json()
    assert body["retried"] == ["vk-bad"] and "vk-ok" in body["skipped"]
    with db.connect() as c:
        acc = db.get_account(c, "vk-bad")
    assert acc["status"] == "created" and (acc["attempts"] or 0) == 0


def test_account_shots_and_serve(client, monkeypatch, tmp_path):
    from panel import webapp
    monkeypatch.setattr(webapp, "LOGS_DIR", tmp_path)
    (tmp_path / "1.1.1 Иван_03_after_login.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (tmp_path / "1.1.1 Иван_03_after_login_dom.txt").write_text("dom")   # не png — не в списке
    (tmp_path / "другой_01.png").write_bytes(b"x")                        # другой аккаунт
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
    h = _hdr({"id": 555})
    shots = client.get("/api/account_shots?name=1.1.1 Иван", headers=h).json()["shots"]
    assert len(shots) == 1 and shots[0]["file"] == "1.1.1 Иван_03_after_login.png"
    assert shots[0]["step"] == "03 after login"
    r = client.get("/api/shot?file=1.1.1 Иван_03_after_login.png", headers=h)
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/png")
    # обход пути и не-png заблокированы
    assert client.get("/api/shot?file=../webapp.py", headers=h).status_code == 400
    assert client.get("/api/shot?file=нет.png", headers=h).status_code == 404


def test_pause_and_resume(client):
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.request_replacement(c, "vk-work")
        db.set_status(c, "vk-work", "flood_control")
    r = client.post("/api/pause", json={"names": ["vk-work"]}, headers=_hdr({"id": 777}))
    assert r.json()["paused"] == ["vk-work"]
    with db.connect() as c:
        assert db.get_account(c, "vk-work")["status"] == "paused"
    # продолжить → снова в очереди на вход
    r = client.post("/api/resume", json={"names": ["vk-work"]}, headers=_hdr({"id": 777}))
    assert r.json()["resumed"] == ["vk-work"]
    with db.connect() as c:
        a = db.get_account(c, "vk-work")
    assert a["status"] == "created" and (a["attempts"] or 0) == 0
    # resume не из paused → skipped
    r = client.post("/api/resume", json={"names": ["vk-work"]}, headers=_hdr({"id": 777}))
    assert "vk-work" in r.json()["skipped"]


def test_pause_requires_role(client):
    with db.connect() as c:
        db.set_role(c, "888", "user")
        db.request_replacement(c, "vk-x")
    assert client.post("/api/pause", json={"names": ["vk-x"]},
                       headers=_hdr({"id": 888})).status_code == 403


def test_cancel_request(client):
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.request_replacement(c, "vk-cancel")
    r = client.post("/api/cancel", json={"names": ["vk-cancel"]}, headers=_hdr({"id": 777}))
    assert r.json()["cancelled"] == ["vk-cancel"]
    with db.connect() as c:
        acc = db.get_account(c, "vk-cancel")
    assert acc["status"] == "cancelled" and not acc["request"]


def test_roles_crud_admin_only(client):
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.set_role(c, "777", "issuer")
    admin = _hdr({"id": 555, "username": "boss"})
    # выдающий не имеет доступа к управлению ролями
    assert client.get("/api/roles", headers=_hdr({"id": 777})).status_code == 403
    # выдать по @username
    r = client.post("/api/roles/set", json={"subject": "@ivan", "role": "user"}, headers=admin)
    assert r.status_code == 200 and r.json()["applied"]
    roles = client.get("/api/roles", headers=admin).json()
    assert any(i["subject"] == "ivan" and i["role"] == "user" for i in roles["items"])
    # убрать
    rm = client.post("/api/roles/remove", json={"subject": "@ivan"}, headers=admin)
    assert rm.status_code == 200
    roles2 = client.get("/api/roles", headers=admin).json()
    assert not any(i["subject"] == "ivan" for i in roles2["items"])


def test_status_expanded_metrics(client):
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
        db.request_replacement(c, "vk-ok", requested_by="ivan", requested_chat="5")
        db.fulfill_request(c, "vk-ok", "+79990000000", "p")
        db.set_status(c, "vk-ok", "logged_in")          # успешная замена завершена сегодня
        db.request_replacement(c, "vk-bad")
        db.set_status(c, "vk-bad", "captcha")            # проблемный аккаунт
    s = client.get("/api/status", headers=_hdr({"id": 555})).json()
    assert s["issued_today"] >= 1 and s["issued_week"] >= 1
    assert any(p["status"] == "captcha" for p in s["problems_by_type"])
    assert any(r["count"] >= 1 for r in s["load_by_person"])


def test_replacements_history_endpoint(client):
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.request_replacement(c, "vk-h", requested_by="ivan", requested_chat="5")
        db.fulfill_request(c, "vk-h", "+79990000000", "p")
        db.set_status(c, "vk-h", "logged_in")
    r = client.get("/api/replacements", params={"name": "vk-h"}, headers=_hdr({"id": 777}))
    assert r.status_code == 200
    body = r.json()
    assert body["items"] and body["items"][0]["result"] == "logged_in"
    assert body["items"][0]["fulfilled_at"] and body["items"][0]["result_label"]
    # сотрудник не имеет доступа к истории
    with db.connect() as c:
        db.set_role(c, "555", "user")
    assert client.get("/api/replacements", params={"name": "vk-h"},
                      headers=_hdr({"id": 555})).status_code == 403


def test_roles_set_rejects_garbage(client):
    with db.connect() as c:
        db.set_role(c, "555", "admin")
    admin = _hdr({"id": 555})
    assert client.post("/api/roles/set", json={"subject": "!!!", "role": "user"},
                       headers=admin).status_code == 400
    assert client.post("/api/roles/set", json={"subject": "@ivan", "role": "king"},
                       headers=admin).status_code == 400


def _fake_undetectable(monkeypatch):
    """Подменяет Undetectable: два профиля — один в папке с прокси, один локальный без."""
    profiles = [
        {"id": "p1", "name": "1.1.1 Виктор Антонович", "cloud_group": "Папка A"},
        {"id": "p2", "name": "1.1.2 Виктор Дмитриевич"},   # локальный, без папки
    ]
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: profiles)
    monkeypatch.setattr(undetectable, "list_folders", lambda: {"Папка A": 1, "Папка B": 0, "": 1})
    monkeypatch.setattr(undetectable, "get_profile_info",
                        lambda pid: {"proxy": "http://1.2.3.4:8080"} if pid == "p1" else {})
    monkeypatch.setattr(undetectable, "resolve_profile_id",
                        lambda ref: next(p["id"] for p in profiles if p["name"] == ref))
    calls = []
    monkeypatch.setattr(undetectable, "to_cloud", lambda ids, group=None: calls.append((ids, group)))
    return calls


def test_folders_list(client, monkeypatch):
    _fake_undetectable(monkeypatch)
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
    r = client.get("/api/folders", headers=_hdr({"id": 555}))
    assert r.status_code == 200 and r.json()["folders"] == ["Папка A", "Папка B"]   # "" отброшено


def test_profiles_status(client, monkeypatch):
    _fake_undetectable(monkeypatch)
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
    r = client.post("/api/profiles/status",
                    json={"names": ["1.1.1 Виктор Антонович", "1.1.2 Виктор Дмитриевич", "нет-такого"]},
                    headers=_hdr({"id": 555}))
    items = r.json()["items"]
    # прокси профиля — строка host:port (схема http:// срезана); '' если нет; null если нет профиля
    assert items["1.1.1 Виктор Антонович"] == {"exists": True, "folder": "Папка A", "proxy": "1.2.3.4:8080"}
    assert items["1.1.2 Виктор Дмитриевич"] == {"exists": True, "folder": None, "proxy": ""}
    assert items["нет-такого"] == {"exists": False, "folder": None, "proxy": None}


def test_accounts_include_live_cloud_folder(client, monkeypatch):
    """/api/accounts сразу отдаёт облачную папку профиля (одним list_profiles),
    чтобы папка была видна без догрузки; если Undetectable недоступен — пусто."""
    monkeypatch.setattr(undetectable, "list_profiles",
                        lambda: [{"id": "p1", "name": "9.2.1 Илья", "cloud_group": "Фред"}])
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
        db.upsert_account(c, {"name": "9.2.1 Илья"})
        db.upsert_account(c, {"name": "9.9.9 Без Профиля"})
    items = {a["name"]: a for a in client.get("/api/accounts", headers=_hdr({"id": 555})).json()["items"]}
    assert items["9.2.1 Илья"]["cloud_folder"] == "Фред"
    assert items["9.9.9 Без Профиля"]["cloud_folder"] == ""


def test_accounts_match_profile_with_extra_space_or_suffix(client, monkeypatch):
    """Папка находится, даже если у профиля лишний пробел или хвостовой индекс."""
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [
        {"id": "p1", "name": "9.2.1  Илья", "cloud_group": "Фред"},        # двойной пробел
        {"id": "p2", "name": "9.9.9 Пётр 2", "cloud_group": "Рилликс"},   # дубль-индекс
    ])
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
        db.upsert_account(c, {"name": "9.2.1 Илья"})
        db.upsert_account(c, {"name": "9.9.9 Пётр"})
    items = {a["name"]: a for a in client.get("/api/accounts", headers=_hdr({"id": 555})).json()["items"]}
    assert items["9.2.1 Илья"]["cloud_folder"] == "Фред"
    assert items["9.9.9 Пётр"]["cloud_folder"] == "Рилликс"


def test_accounts_survive_undetectable_down(client, monkeypatch):
    def boom():
        raise undetectable.UndetectableError("нет связи")
    monkeypatch.setattr(undetectable, "list_profiles", boom)
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
        db.upsert_account(c, {"name": "9.2.1 Илья"})
    r = client.get("/api/accounts", headers=_hdr({"id": 555}))
    assert r.status_code == 200 and r.json()["items"][0]["cloud_folder"] == ""


def test_board_does_not_wait_for_a_stuck_antik(client, monkeypatch):
    """Антик завис на /list — доска всё равно отдаёт свежие статусы и прошлые папки,
    а второй запрос к нему не уходит."""
    import threading
    from panel import webapp as w
    monkeypatch.setattr(w, "LIST_WAIT", 0.2)
    monkeypatch.setattr(w, "LIST_REUSE", 0)
    monkeypatch.setattr(w, "LIST_STALE", 0)
    monkeypatch.setattr(undetectable, "list_profiles",
                        lambda: [{"id": "p1", "name": "1.1 А", "cloud_group": "Фред"}])
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
        db.upsert_account(c, {"name": "1.1 А"})
    get = lambda: client.get("/api/accounts", headers=_hdr({"id": 555})).json()["items"][0]  # noqa: E731
    assert get()["cloud_folder"] == "Фред"
    stuck, calls = threading.Event(), []

    def hang():
        calls.append(1)
        stuck.wait(10)
        return [{"id": "p1", "name": "1.1 А", "cloud_group": "Фред"}]
    monkeypatch.setattr(undetectable, "list_profiles", hang)
    try:
        get()
        with db.connect() as c:
            db.set_status(c, "1.1 А", "logged_in")
        item = get()
        assert item["status"] == "logged_in" and item["cloud_folder"] == "Фред"
        assert len(calls) == 1
        # папку сменили из панели, а список ещё прежний — показываем новую
        w._folder_moves["1.1 А"] = (w.time.monotonic(), "Дарси")
        assert get()["cloud_folder"] == "Дарси"
    finally:
        stuck.set()
        w._list_job.result(timeout=5)


def test_profile_proxy_str_formats():
    from panel import webapp as w
    assert w._profile_proxy_str({"proxy": "http://1.2.3.4:8080:u:p"}) == "1.2.3.4:8080:u:p"
    assert w._profile_proxy_str({"proxy": "1.2.3.4:8080"}) == "1.2.3.4:8080"
    assert w._profile_proxy_str({"proxy": {"host": "5.6.7.8", "port": 11223,
                                           "username": "u", "password": "p"}}) == "5.6.7.8:11223:u:p"
    assert w._profile_proxy_str({"proxy": {"host": "5.6.7.8", "port": 80}}) == "5.6.7.8:80"
    assert w._profile_proxy_str({}) == ""
    assert w._profile_proxy_str({"proxy": None}) == ""


def test_profiles_status_degrades_when_undetectable_down(client, monkeypatch):
    def boom():
        raise undetectable.UndetectableError("нет связи")
    monkeypatch.setattr(undetectable, "list_profiles", boom)
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
    r = client.post("/api/profiles/status", json={"names": ["vk-1"]}, headers=_hdr({"id": 555}))
    assert r.status_code == 200 and r.json()["items"]["vk-1"] == {"exists": None}


def test_assign_folder(client, monkeypatch):
    calls = _fake_undetectable(monkeypatch)
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
        db.upsert_account(c, {"name": "1.1.2 Виктор Дмитриевич"})
    r = client.post("/api/profiles/assign_folder",
                    json={"names": ["1.1.2 Виктор Дмитриевич"], "group": "Папка A"},
                    headers=_hdr({"id": 555}))
    assert r.status_code == 200 and r.json()["assigned"] == ["1.1.2 Виктор Дмитриевич"]
    assert calls == [(["p2"], "Папка A")]                 # to_cloud вызван с id профиля
    with db.connect() as c:                               # выбор папки записан в БД
        assert db.get_account(c, "1.1.2 Виктор Дмитриевич")["folder"] == "Папка A"
    # без папки — 400
    assert client.post("/api/profiles/assign_folder", json={"names": ["x"], "group": ""},
                       headers=_hdr({"id": 555})).status_code == 400


def test_folder_autofill_by_pack(client, monkeypatch):
    """Папка угадывается по средней цифре B: сосед 1.1.1 лежит в «Папка A» (B=1),
    значит новый 3.1.5 (тоже B=1) без папки → «Папка A» с флагом folder_guess."""
    _fake_undetectable(monkeypatch)
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
        db.upsert_account(c, {"name": "3.1.5 Новый Аккаунт"})     # B=1, папки нет
        db.upsert_account(c, {"name": "7.9.9 Без Соседей"})       # B=9, соседей нет
    r = client.post("/api/folder_autofill",
                    json={"names": ["3.1.5 Новый Аккаунт", "7.9.9 Без Соседей"]},
                    headers=_hdr({"id": 555}))
    body = r.json()
    assert body["filled"] == ["3.1.5 Новый Аккаунт"]
    assert "7.9.9 Без Соседей" in body["nofound"]
    with db.connect() as c:
        a = db.get_account(c, "3.1.5 Новый Аккаунт")
    assert a["folder"] == "Папка A" and a["folder_guess"] == 1


def test_folder_autofill_ignores_guessed_source(client, monkeypatch):
    """Догадка (folder_guess=1) не должна быть источником для новых догадок."""
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [])   # живых профилей нет
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
        db.upsert_account(c, {"name": "1.4.1 Сосед Догадка"})
        db.set_folder(c, "1.4.1 Сосед Догадка", "Папка X", guess=True)   # сам угадан
        db.upsert_account(c, {"name": "1.4.2 Новый"})                     # B=4, без папки
    r = client.post("/api/folder_autofill", json={"names": ["1.4.2 Новый"]},
                    headers=_hdr({"id": 555}))
    assert r.json()["filled"] == []                     # источник — догадка → не берём
    with db.connect() as c:
        assert (db.get_account(c, "1.4.2 Новый")["folder"] or "") == ""


def test_fulfill_rejects_empty_password(client):
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.request_replacement(c, "vk-x")
    r = client.post("/api/fulfill",
                    json={"items": [{"name": "vk-x", "login": "+79990001122", "password": ""}]},
                    headers=_hdr({"id": 777}))
    assert "vk-x" in r.json()["missing"]
    with db.connect() as c:
        a = db.get_account(c, "vk-x")
    assert (a["action"] or "") == "" and a["status"] != "fulfilled"   # replace НЕ поставлен


def test_folder_autofill_skips_account_with_folder(client, monkeypatch):
    _fake_undetectable(monkeypatch)
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
        db.upsert_account(c, {"name": "3.1.5 Уже С Папкой"})
        db.set_folder(c, "3.1.5 Уже С Папкой", "Папка B")        # выбрана вручную
    r = client.post("/api/folder_autofill", json={"names": ["3.1.5 Уже С Папкой"]},
                    headers=_hdr({"id": 555}))
    assert r.json()["filled"] == []                              # не трогаем — папка есть
    with db.connect() as c:
        a = db.get_account(c, "3.1.5 Уже С Папкой")
    assert a["folder"] == "Папка B" and a["folder_guess"] == 0


def test_assign_folder_no_profile_still_records(client, monkeypatch):
    """У аккаунта нет живого профиля — to_cloud падает, но папка ложится в БД
    (применится при создании профиля)."""
    def boom(ref):
        raise undetectable.UndetectableError("нет профиля")
    monkeypatch.setattr(undetectable, "resolve_profile_id", boom)
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
        db.upsert_account(c, {"name": "vk-без-профиля"})
    r = client.post("/api/profiles/assign_folder",
                    json={"names": ["vk-без-профиля"], "group": "Папка B"},
                    headers=_hdr({"id": 555}))
    assert r.status_code == 200 and r.json()["assigned"] == ["vk-без-профиля"]
    with db.connect() as c:
        assert db.get_account(c, "vk-без-профиля")["folder"] == "Папка B"


def test_profile_endpoints_forbidden_for_user(client, monkeypatch):
    _fake_undetectable(monkeypatch)
    with db.connect() as c:
        db.set_role(c, "555", "user")
    h = _hdr({"id": 555})
    assert client.get("/api/folders", headers=h).status_code == 403
    assert client.post("/api/profiles/status", json={"names": ["x"]}, headers=h).status_code == 403
    assert client.post("/api/profiles/assign_folder", json={"names": ["x"], "group": "A"},
                       headers=h).status_code == 403
    assert client.post("/api/employee_folders", json={"names": ["x"]}, headers=h).status_code == 403
    assert client.get("/api/employees_roster", headers=h).status_code == 403


def test_employee_folders(client, monkeypatch):
    """«Папки сотрудника» — уникальные непустые папки его аккаунтов, локальные отброшены."""
    _fake_undetectable(monkeypatch)                       # p1 → «Папка A», p2 → локальный
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
    r = client.post("/api/employee_folders",
                    json={"names": ["1.1.1 Виктор Антонович", "1.1.2 Виктор Дмитриевич"]},
                    headers=_hdr({"id": 555}))
    assert r.status_code == 200 and r.json()["folders"] == ["Папка A"]
    # только локальные имена → папок нет
    r2 = client.post("/api/employee_folders", json={"names": ["1.1.2 Виктор Дмитриевич"]},
                     headers=_hdr({"id": 555}))
    assert r2.json()["folders"] == []


def test_employees_roster(client):
    """Ростер — все сотрудники роли user (по chat_id и по @username), с именами."""
    with db.connect() as c:
        db.set_role(c, "555", "issuer")                   # не сотрудник — не в ростере
        db.set_role(c, "900", "user")
        db.set_name(c, "900", "Иван Иванов")
        db.set_role(c, "@petr", "user")                   # роль по @username
        db.set_contact(c, "petr", "901")                  # @petr ↔ chat 901
        db.set_name(c, "901", "Пётр Петров")
    items = client.get("/api/employees_roster", headers=_hdr({"id": 555})).json()["items"]
    by = {i["chat"]: i["name"] for i in items}
    assert by.get("900") == "Иван Иванов"
    assert by.get("901") == "Пётр Петров"                 # @username → chat_id + имя
    assert "555" not in by                                 # issuer не попал


def test_nick_get_set(client):
    """Ник в антике: дефолт = @username, можно задать свой и сбросить."""
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
        db.set_contact(c, "ivan", "900")                  # @ivan ↔ chat 900
    h = _hdr({"id": 555})
    g = client.get("/api/nick", params={"chat": "900"}, headers=h).json()
    assert g["nick"] == "" and g["default"] == "ivan"     # дефолт из @username
    client.post("/api/nick", json={"chat": "900", "nick": "ivan_antik"}, headers=h)
    assert client.get("/api/nick", params={"chat": "900"}, headers=h).json()["nick"] == "ivan_antik"
    client.post("/api/nick", json={"chat": "900", "nick": ""}, headers=h)   # сброс
    assert client.get("/api/nick", params={"chat": "900"}, headers=h).json()["nick"] == ""


def test_employee_all_profiles_by_nick(client, monkeypatch):
    """Профили папок сотрудника — из групп, чьё имя содержит его ник."""
    profiles = [
        {"id": "a", "name": "acc1", "cloud_group": "ivan-main"},
        {"id": "b", "name": "acc2", "cloud_group": "ivan-2"},
        {"id": "c", "name": "other", "cloud_group": "petr-main"},
    ]
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: profiles)
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
        db.set_nick(c, "900", "ivan")
    body = client.post("/api/employee_all_profiles", json={"chat": "900"},
                       headers=_hdr({"id": 555})).json()
    assert body["nick"] == "ivan"
    assert body["folders"] == ["ivan-2", "ivan-main"]
    assert {r["name"] for r in body["rows"]} == {"acc1", "acc2"}


def test_all_profiles_empty_without_nick(client, monkeypatch):
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [])
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
    assert client.post("/api/employee_all_profiles", json={"chat": "900"},
                       headers=_hdr({"id": 555})).json() == {"nick": "", "folders": [], "rows": []}


def test_accounts_expose_creds(client):
    """Логин:пароль/прокси теперь отдаются в /api/accounts (роль admin/issuer)."""
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
        db.request_replacement(c, "vk-c", requested_chat="555")
        db.fulfill_request(c, "vk-c", "+79990000000", "secret")
    accs = client.get("/api/accounts", headers=_hdr({"id": 555})).json()["items"]
    row = next(i for i in accs if i["name"] == "vk-c")
    assert row["login"] == "+79990000000" and row["password"] == "secret"


def test_nick_and_all_profiles_forbidden_for_user(client):
    with db.connect() as c:
        db.set_role(c, "555", "user")
    h = _hdr({"id": 555})
    assert client.get("/api/nick", params={"chat": "900"}, headers=h).status_code == 403
    assert client.post("/api/nick", json={"chat": "900", "nick": "x"}, headers=h).status_code == 403
    assert client.post("/api/employee_all_profiles", json={"chat": "900"}, headers=h).status_code == 403


def test_two_requests_get_separate_tickets(client):
    """Две заявки подряд (в одну минуту) не должны слипаться: у каждой свой ticket,
    и доска отдаёт его фронту для группировки."""
    with db.connect() as c:
        db.set_role(c, "555", "user")
    h = _hdr({"id": 555})
    assert client.post("/api/request", json={"names": "acc-1\nacc-2", "reason": "ban_hook"},
                       headers=h).status_code == 200
    assert client.post("/api/request", json={"names": "acc-3", "reason": "suspicious"},
                       headers=h).status_code == 200
    items = {i["name"]: i["ticket"] for i in client.get("/api/board", headers=h).json()["items"]}
    assert items["acc-1"] and items["acc-1"] == items["acc-2"]   # одна заявка — один id
    assert items["acc-3"] != items["acc-1"]                      # другая заявка — другой


def test_client_of_strips_pack_number_and_noise():
    """Клиента определяет папка: номер в ней — это ПАЧКА, а клиент во всех своих
    пачках один. «Пачка 3 Эссенс ВК» и «Рилликс 2» должны схлопнуться в клиента."""
    assert webapp._client_of("Рилликс 2") == "Рилликс"
    assert webapp._client_of("Рилликс 2 пачка") == "Рилликс"
    assert webapp._client_of("Горилла 2 пачка") == "Горилла"
    assert webapp._client_of("Альва 3 папка") == "Альва"
    assert webapp._client_of("Пачка 3 Эссенс ВК") == "Эссенс"
    assert webapp._client_of("Эльвиенто 2 пачка") == "Эльвиенто"
    assert webapp._client_of("") == ""


def test_status_counts_replacements_per_client(client):
    """Статистика по клиентам: считаем по папке аккаунта, а не по заявителю —
    заявку на всех подаёт один сотрудник."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        for name, folder in (("1.2.1 A", "Горилла 2 пачка"),
                             ("1.3.1 B", "Горилла 3 пачка"),
                             ("2.2.1 C", "Зевс 2 пачка")):
            db.request_replacement(c, name, requested_by="@i", requested_chat="777",
                                   reason="ban_hook")
            db.set_folder(c, name, folder)
    s = client.get("/api/status", headers=_hdr({"id": 777})).json()
    got = {x["client"]: x for x in s["clients"]}
    assert got["Горилла"]["total"] == 2          # две пачки одного клиента — вместе
    assert got["Зевс"]["total"] == 1
    assert got["Горилла"]["today"] == 2 and got["Горилла"]["week"] == 2
    assert [x["client"] for x in s["clients"]][0] == "Горилла"   # сверху активный


def test_status_clients_without_folder(client):
    """Аккаунт без папки не теряется — попадает в отдельную строку."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.request_replacement(c, "no-folder", requested_by="@i", requested_chat="777",
                               reason="ban_hook")
    s = client.get("/api/status", headers=_hdr({"id": 777})).json()
    assert any(x["client"] == "без папки" and x["total"] == 1 for x in s["clients"])


def test_employee_gets_creds_only_after_issue(client):
    """Заявитель видит логин/пароль по СВОИМ аккаунтам, но только когда они ВЫДАНЫ.
    Пока заявка открыта, в тех же полях лежит черновик выдающего — его нельзя."""
    with db.connect() as c:
        db.set_role(c, "555", "user")
        db.request_replacement(c, "mine", requested_by="@u", requested_chat="555",
                               reason="ban_hook")
        db.save_draft(c, "mine", "+79990000001", "draft-pw")     # выдающий ещё набирает
    h = _hdr({"id": 555})
    item = client.get("/api/board", headers=h).json()["items"][0]
    assert "password" not in item and "login" not in item        # черновик не отдаём

    with db.connect() as c:                                      # выдали по-настоящему
        db.fulfill_request(c, "mine", "+79990000001", "real-pw")
    item = client.get("/api/board", headers=h).json()["items"][0]
    assert item["login"] == "+79990000001" and item["password"] == "real-pw"
    assert "proxy" not in item                                   # прокси — дело выдающего


def test_employee_never_sees_foreign_creds(client):
    """Чужой выданный аккаунт не попадает на доску сотрудника вообще."""
    with db.connect() as c:
        db.set_role(c, "555", "user")
        db.request_replacement(c, "foreign", requested_by="@other", requested_chat="200",
                               reason="ban_hook")
        db.fulfill_request(c, "foreign", "+79990000009", "secret")
    assert client.get("/api/board", headers=_hdr({"id": 555})).json()["items"] == []


def test_issuer_still_sees_drafts_and_proxy(client):
    """Выдающему ничего не урезали: черновик и прокси на месте."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.request_replacement(c, "acc", requested_by="@i", requested_chat="777",
                               reason="ban_hook")
        db.save_draft(c, "acc", "+79990000002", "draft")
        db.set_proxy(c, "acc", "1.2.3.4:8000:u:p")
    item = client.get("/api/board", headers=_hdr({"id": 777})).json()["items"][0]
    assert item["password"] == "draft" and item["proxy"] == "1.2.3.4:8000:u:p"


def test_done_marks_problem_account_as_ready(client):
    """«Готово вручную»: аккаунт из проблем встаёт в общий ряд, как после входа."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.request_replacement(c, "acc-p", requested_by="@i", requested_chat="555",
                               reason="ban_hook")
        db.fulfill_request(c, "acc-p", "+79990000001", "pw")     # action='replace'
        db.set_status(c, "acc-p", "captcha")
    r = client.post("/api/done", json={"names": ["acc-p"]}, headers=_hdr({"id": 777}))
    assert r.json()["done"] == ["acc-p"]
    with db.connect() as c:
        a = db.get_account(c, "acc-p")
        assert bot._status_class(a["status"]) == "ok"
        assert not (a["action"] or "")        # команда снята — воркер не пересоздаст
        # заявителю ушло «замена готова», журнал замен закрыт
        assert any("готова" in t["text"] for t in db.take_unsent(c))
        assert any(e["kind"] == "manual" for e in db.account_log(c, "acc-p"))


def test_done_skips_already_ready(client):
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.request_replacement(c, "acc-ok", requested_chat="555", reason="ban_hook")
        db.fulfill_request(c, "acc-ok", "+79990000002", "pw")
        db.set_status(c, "acc-ok", "logged_in")
    r = client.post("/api/done", json={"names": ["acc-ok", "нет-такого"]},
                    headers=_hdr({"id": 777}))
    assert r.json() == {"done": [], "skipped": ["acc-ok", "нет-такого"]}


def test_done_forbidden_for_employee(client):
    with db.connect() as c:
        db.set_role(c, "555", "user")
        db.request_replacement(c, "acc-x", requested_chat="555", reason="ban_hook")
    assert client.post("/api/done", json={"names": ["acc-x"]},
                       headers=_hdr({"id": 555})).status_code == 403


def test_vkid_saved_and_returned(client):
    """ID страницы VK вписывает выдающий; заявителю он приезжает вместе с кредами."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.set_role(c, "555", "user")
        db.request_replacement(c, "acc-id", requested_by="@i", requested_chat="555",
                               reason="ban_hook")
    h = _hdr({"id": 777})
    r = client.post("/api/vkid", json={"items": [{"name": "acc-id", "vk_id": " id777888 "}]},
                    headers=h)
    assert r.json()["saved"] == ["acc-id"]
    with db.connect() as c:
        assert db.get_account(c, "acc-id")["vk_id"] == "id777888"      # пробелы срезаны
    # выдающий видит аккаунт не на своей доске, а в общем списке
    got = {i["name"]: i for i in client.get("/api/accounts", headers=h).json()["items"]}
    assert got["acc-id"]["vk_id"] == "id777888"

    emp = _hdr({"id": 555})                    # заявка ещё открыта — кредов и id нет
    assert "vk_id" not in client.get("/api/board", headers=emp).json()["items"][0]
    with db.connect() as c:
        db.fulfill_request(c, "acc-id", "+79990000001", "pw")
    assert client.get("/api/board", headers=emp).json()["items"][0]["vk_id"] == "id777888"


def test_vkid_forbidden_for_employee(client):
    with db.connect() as c:
        db.set_role(c, "555", "user")
        db.request_replacement(c, "acc-e", requested_chat="555", reason="ban_hook")
    assert client.post("/api/vkid", json={"items": [{"name": "acc-e", "vk_id": "1"}]},
                       headers=_hdr({"id": 555})).status_code == 403


def test_vkid_cleared_by_empty_value(client):
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.request_replacement(c, "acc-c", requested_chat="777", reason="ban_hook")
        db.set_vk_id(c, "acc-c", "12345")
    client.post("/api/vkid", json={"items": [{"name": "acc-c", "vk_id": ""}]},
                headers=_hdr({"id": 777}))
    with db.connect() as c:
        assert db.get_account(c, "acc-c")["vk_id"] == ""


def test_employee_may_request_account_in_own_folder(client):
    """Исторически все заявки подавал выдающий, и по прошлому заявителю владение
    определять нельзя. Свой аккаунт = аккаунт в СВОЕЙ папке (папка подписана ником)."""
    with db.connect() as c:
        db.set_role(c, "555", "user")
        db.set_nick(c, "555", "Рилликс")
        # заявку когда-то подал выдающий — аккаунт числится за ним
        db.request_replacement(c, "8.4.1 Иван", requested_by="@issuer", requested_chat="777",
                               reason="ban_hook")
        db.set_folder(c, "8.4.1 Иван", "Рилликс 4")
    r = client.post("/api/request", json={"names": "8.4.1 Иван", "reason": "ban_hook"},
                    headers=_hdr({"id": 555}))
    assert r.status_code == 200 and r.json()["created"] == 1
    with db.connect() as c:                       # владение переехало на сотрудника
        assert db.get_account(c, "8.4.1 Иван")["requested_chat"] == "555"


def test_employee_cannot_request_foreign_folder(client):
    """Чужая папка — по-прежнему отказ: иначе сотрудник вычитает чужие креды."""
    with db.connect() as c:
        db.set_role(c, "555", "user")
        db.set_nick(c, "555", "Рилликс")
        db.request_replacement(c, "8.4.2 Пётр", requested_by="@issuer", requested_chat="777",
                               reason="ban_hook")
        db.set_folder(c, "8.4.2 Пётр", "Зевс 4 пачка")
    r = client.post("/api/request", json={"names": "8.4.2 Пётр", "reason": "ban_hook"},
                    headers=_hdr({"id": 555}))
    assert r.status_code == 403
    with db.connect() as c:
        assert db.get_account(c, "8.4.2 Пётр")["requested_chat"] == "777"   # не тронут


def test_employee_without_folder_still_blocked(client):
    """Папка неизвестна — прежнее поведение: чужой аккаунт не отдаём."""
    with db.connect() as c:
        db.set_role(c, "555", "user")
        db.set_nick(c, "555", "Рилликс")
        db.request_replacement(c, "no-folder-acc", requested_chat="777", reason="ban_hook")
    assert client.post("/api/request", json={"names": "no-folder-acc", "reason": "ban_hook"},
                       headers=_hdr({"id": 555})).status_code == 403


def test_roster_includes_employees_from_the_file(client, monkeypatch, tmp_path):
    """Сотрудников заводят и файлом TELEGRAM_USERS — их тоже надо показывать.

    На проде роль user выдана именно так, и список сотрудников был пуст: телеграм-
    группу назначить не на кого, хотя люди в системе есть."""
    with db.connect() as c:
        db.set_role(c, "999", "admin")
        db.set_name(c, "444", "Пётр Иванович")
    users = tmp_path / "users.txt"
    users.write_text("444, 555", encoding="utf-8")
    monkeypatch.setattr(bot, "USERS_FILE", users)
    r = client.get("/api/employees_roster", headers=_hdr({"id": 999}))
    got = {i["chat"]: i["name"] for i in r.json()["items"]}
    assert got == {"444": "Пётр Иванович", "555": "id 555"}


def test_roster_does_not_duplicate_between_file_and_table(client, monkeypatch, tmp_path):
    with db.connect() as c:
        db.set_role(c, "999", "admin")
        db.set_role(c, "444", "user")
    users = tmp_path / "users.txt"
    users.write_text("444", encoding="utf-8")
    monkeypatch.setattr(bot, "USERS_FILE", users)
    r = client.get("/api/employees_roster", headers=_hdr({"id": 999}))
    assert [i["chat"] for i in r.json()["items"]] == ["444"]


# --- новые профили: пометка и права --------------------------------------------

def _mk_request(client, names, chat=555, role="user"):
    with db.connect() as c:
        db.set_role(c, str(chat), role)
    return client.post("/api/request", json={"names": names, "reason": "ban_hook"},
                       headers=_hdr({"id": chat}))


def test_new_profiles_flag_shows_in_worklist(client, monkeypatch):
    """Заявитель подтвердил «это новые аккаунты» — ворклист видит пометку и то,
    чего профилю не хватает (прокси и папки), чтобы выдающий не искал сам."""
    monkeypatch.setattr(bot, "_unknown_profiles", lambda names: set(names))
    _mk_request(client, "1.9.1 Новый", chat=999, role="admin")
    r = client.post("/api/request/new_profiles", json={"names": ["1.9.1 Новый"]},
                    headers=_hdr({"id": 999}))
    assert r.json() == {"marked": ["1.9.1 Новый"]}
    row = next(a for a in client.get("/api/accounts", headers=_hdr({"id": 999})).json()["items"]
               if a["name"] == "1.9.1 Новый")
    assert row["new_profile"] is True
    assert row["has_proxy"] is False and row["has_folder"] is False


def test_employee_marks_only_own_requests_as_new(client, monkeypatch):
    monkeypatch.setattr(bot, "_unknown_profiles", lambda names: set())
    _mk_request(client, "1.9.1 Мой", chat=555)
    _mk_request(client, "1.9.2 Чужой", chat=777)
    r = client.post("/api/request/new_profiles", json={"names": ["1.9.1 Мой", "1.9.2 Чужой"]},
                    headers=_hdr({"id": 555}))
    assert r.json()["marked"] == ["1.9.1 Мой"]


def test_employee_can_cancel_only_own_typo(client, monkeypatch):
    """Опечатался — снимает свою заявку сам; чужую тронуть не может."""
    monkeypatch.setattr(bot, "_unknown_profiles", lambda names: set())
    _mk_request(client, "1.9.1 Мой", chat=555)
    _mk_request(client, "1.9.2 Чужой", chat=777)
    r = client.post("/api/cancel", json={"names": ["1.9.1 Мой", "1.9.2 Чужой"]},
                    headers=_hdr({"id": 555}))
    assert r.json()["cancelled"] == ["1.9.1 Мой"]


def test_new_flag_clears_once_the_profile_logs_in(client, monkeypatch):
    """Вошёл — значит создан; подсказка «нужны прокси и папка» больше не нужна."""
    monkeypatch.setattr(bot, "_unknown_profiles", lambda names: set())
    _mk_request(client, "1.9.1 Новый", chat=999, role="admin")
    client.post("/api/request/new_profiles", json={"names": ["1.9.1 Новый"]},
                headers=_hdr({"id": 999}))
    with db.connect() as c:
        db.set_status(c, "1.9.1 Новый", "logged_in")
        assert not db.get_account(c, "1.9.1 Новый")["new_profile"]


def test_typo_removes_the_row_instead_of_leaving_a_cancelled_one(client, monkeypatch):
    """Опечатка — строка исчезает совсем. Отменённая осталась бы в «Аккаунтах» навсегда."""
    monkeypatch.setattr(bot, "_unknown_profiles", lambda names: set(names))
    _mk_request(client, "1.9.1 Опечатка", chat=555)
    r = client.post("/api/request/typo", json={"names": ["1.9.1 Опечатка"]},
                    headers=_hdr({"id": 555}))
    assert r.json() == {"removed": ["1.9.1 Опечатка"], "cancelled": []}
    with db.connect() as c:
        assert db.get_account(c, "1.9.1 Опечатка") is None


def test_typo_on_a_real_profile_only_cancels(client, monkeypatch):
    """Имя совпало с настоящим профилем — его не удаляем, только снимаем заявку."""
    monkeypatch.setattr(bot, "_unknown_profiles", lambda names: set())
    _mk_request(client, "1.2.3 Живой", chat=555)
    with db.connect() as c:
        db.set_profile_id(c, "1.2.3 Живой", "PID-1")
    r = client.post("/api/request/typo", json={"names": ["1.2.3 Живой"]}, headers=_hdr({"id": 555}))
    assert r.json() == {"removed": [], "cancelled": ["1.2.3 Живой"]}
    with db.connect() as c:
        assert db.get_account(c, "1.2.3 Живой")["status"] == "cancelled"


def test_typo_cannot_touch_someone_elses_request(client, monkeypatch):
    monkeypatch.setattr(bot, "_unknown_profiles", lambda names: set())
    _mk_request(client, "1.9.2 Чужой", chat=777)
    with db.connect() as c:
        db.set_role(c, "555", "user")
    r = client.post("/api/request/typo", json={"names": ["1.9.2 Чужой"]}, headers=_hdr({"id": 555}))
    assert r.json() == {"removed": [], "cancelled": []}
    with db.connect() as c:
        assert db.get_account(c, "1.9.2 Чужой")["request"] == "requested"   # чужая цела


def test_retry_accepts_exhausted_account(client, monkeypatch):
    """Аккаунт, у которого кончились авто-попытки, должен подниматься кнопкой
    «Повтор» — иначе его вообще нечем вернуть в строй из панели."""
    monkeypatch.setattr(undetectable, "find_profiles_by_name", lambda n: [{"id": "1"}])
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.request_replacement(c, "vk-dead", requested_by="@u", requested_chat="555",
                               reason="ban_hook")
        db.set_status(c, "vk-dead", worker.EXHAUSTED_STATUS)
        db.increment_attempts(c, "vk-dead")
    r = client.post("/api/retry", json={"names": ["vk-dead"]},
                    headers=_hdr({"id": 777})).json()
    assert r["retried"] == ["vk-dead"]
    with db.connect() as c:
        acc = db.get_account(c, "vk-dead")
    assert acc["status"] == "created" and (acc["attempts"] or 0) == 0


# --- темп и расписание входов ---------------------------------------------------

def test_login_schedule_admin_sets_issuer_reads(client):
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.set_role(c, "777", "issuer")
    body = {"interval_sec": 120, "window_on": True, "window_from": "22:00", "window_to": "06:00"}
    r = client.post("/api/login_schedule", json=body, headers=_hdr({"id": 555}))
    assert r.status_code == 200
    assert r.json()["interval_sec"] == 120 and r.json()["window_on"] is True
    got = client.get("/api/login_schedule", headers=_hdr({"id": 777})).json()
    assert got["window_from"] == "22:00" and got["window_to"] == "06:00"
    assert "open" in got and "queued" in got
    # выдающий тоже меняет
    r = client.post("/api/login_schedule", json={**body, "interval_sec": 150},
                    headers=_hdr({"id": 777}))
    assert r.status_code == 200 and r.json()["interval_sec"] == 150
    with db.connect() as c:
        row = c.execute("SELECT updated_by FROM settings WHERE key=?",
                        ("login_interval_sec",)).fetchone()
    assert row["updated_by"]                      # видно, кто поменял


def test_login_schedule_hidden_from_employees(client):
    with db.connect() as c:
        db.set_role(c, "888", "user")
    assert client.get("/api/login_schedule", headers=_hdr({"id": 888})).status_code == 403
    body = {"interval_sec": 60, "window_on": False, "window_from": "01:00", "window_to": "07:00"}
    assert client.post("/api/login_schedule", json=body,
                       headers=_hdr({"id": 888})).status_code == 403


def test_login_schedule_rejects_bad_values(client):
    with db.connect() as c:
        db.set_role(c, "555", "admin")
    bad = {"interval_sec": 90, "window_on": True, "window_from": "03:00", "window_to": "03:00"}
    r = client.post("/api/login_schedule", json=bad, headers=_hdr({"id": 555}))
    assert r.status_code == 400 and "совпадают" in r.json()["detail"]
    r = client.post("/api/login_schedule", json={**bad, "window_to": "07:00", "interval_sec": 1},
                    headers=_hdr({"id": 555}))
    assert r.status_code == 400
    # ничего не сохранилось
    with db.connect() as c:
        assert db.get_setting(c, "login_interval_sec") is None


# --- загрузка куков ------------------------------------------------------------

_NETSCAPE_OK = (
    ".vk.com\tTRUE\t/\tTRUE\t1790000000\tremixsid\tSECRET\n"
    ".vk.com\tTRUE\t/\tTRUE\t1790000000\tremixnsid\tNNN\n"
)
_NETSCAPE_NOAUTH = ".vk.com\tTRUE\t/\tTRUE\t1790000000\ttmr\tX\n"


def _ck_files(*pairs):
    return [("files", (name, body.encode("utf-8"), "text/plain")) for name, body in pairs]


def test_cookies_upload_stores_json_on_account(client):
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.request_replacement(c, "1.2.3 Иван")
    r = client.post("/api/cookies/load",
                    files=_ck_files(("1.2.3 Иван.txt", _NETSCAPE_OK)),
                    headers=_hdr({"id": 555}))
    body = r.json()
    assert body["saved"] == ["1.2.3 Иван"] and not body["errors"] and not body["no_auth"]
    with db.connect() as c:
        import json
        stored = json.loads(db.get_account(c, "1.2.3 Иван")["cookies"])
    assert {ck["name"] for ck in stored} == {"remixsid", "remixnsid"}


def test_cookies_upload_warns_when_no_auth_cookie(client):
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.request_replacement(c, "1.2.3 Иван")
    r = client.post("/api/cookies/load",
                    files=_ck_files(("1.2.3 Иван.txt", _NETSCAPE_NOAUTH)),
                    headers=_hdr({"id": 555})).json()
    assert r["saved"] == ["1.2.3 Иван"] and r["no_auth"] == ["1.2.3 Иван"]


def test_cookies_upload_reports_unknown_account_and_bad_file(client):
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.request_replacement(c, "1.2.3 Иван")
    r = client.post("/api/cookies/load", files=_ck_files(
        ("Чужой.txt", _NETSCAPE_OK),
        ("1.2.3 Иван.txt", "# только комментарий\n"),
    ), headers=_hdr({"id": 555})).json()
    assert r["saved"] == []
    assert any("аккаунт не найден" in e for e in r["errors"])    # «Чужой» — ни по имени, ни по логину
    assert any(e.startswith("1.2.3 Иван:") for e in r["errors"])  # пустой файл кук


def test_cookies_upload_forbidden_for_employee(client):
    with db.connect() as c:
        db.set_role(c, "888", "user")
    r = client.post("/api/cookies/load",
                    files=_ck_files(("x.txt", _NETSCAPE_OK)), headers=_hdr({"id": 888}))
    assert r.status_code == 403


def test_cookies_set_single_account_by_name(client):
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.request_replacement(c, "1.2.3 Иван")
    r = client.post("/api/cookies/set", json={"name": "1.2.3 Иван", "text": _NETSCAPE_OK},
                    headers=_hdr({"id": 555})).json()
    assert r["count"] == 2 and r["has_auth"] is True
    with db.connect() as c:
        assert db.get_account(c, "1.2.3 Иван")["cookies"]


def test_cookies_set_empty_text_clears(client):
    import json as _j
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.request_replacement(c, "1.2.3 Иван")
        db.set_cookies(c, "1.2.3 Иван", _j.dumps([{"name": "remixsid", "value": "x"}]))
    r = client.post("/api/cookies/set", json={"name": "1.2.3 Иван", "text": "  "},
                    headers=_hdr({"id": 555})).json()
    assert r["cleared"] is True and r["count"] == 0
    with db.connect() as c:
        assert db.get_account(c, "1.2.3 Иван")["cookies"] is None


def test_cookies_set_unknown_account_404(client):
    with db.connect() as c:
        db.set_role(c, "555", "admin")
    r = client.post("/api/cookies/set", json={"name": "Нет", "text": _NETSCAPE_OK},
                    headers=_hdr({"id": 555}))
    assert r.status_code == 404


def test_cookies_set_forbidden_for_employee(client):
    with db.connect() as c:
        db.set_role(c, "888", "user")
        db.request_replacement(c, "1.2.3 Иван")
    r = client.post("/api/cookies/set", json={"name": "1.2.3 Иван", "text": _NETSCAPE_OK},
                    headers=_hdr({"id": 888}))
    assert r.status_code == 403


def _vkt_file(*lines):
    body = "\n".join(lines).encode("utf-8")
    return [("files", ("accounts.txt", body, "text/plain"))]


def test_cookies_import_matches_by_login(client):
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.request_replacement(c, "1.2.3 Иван")
        db.set_credentials(c, "1.2.3 Иван", "+77757639638", "pw") if hasattr(db, "set_credentials") \
            else c.execute("UPDATE accounts SET vk_login=? WHERE name=?", ("+77757639638", "1.2.3 Иван"))
    line = "77757639638:pw`https:1.2.3.4:11223:u:p`UA`remixsid=S,remixnsid=N,p=P"
    r = client.post("/api/cookies/load", files=_vkt_file(line), headers=_hdr({"id": 555})).json()
    assert r["saved"] == ["1.2.3 Иван"] and r["unmatched"] == [] and r["no_auth"] == []
    with db.connect() as c:
        assert db.get_account(c, "1.2.3 Иван")["cookies"]


def test_cookies_import_reports_unmatched_and_no_auth(client):
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.request_replacement(c, "1.2.3 Иван")
        c.execute("UPDATE accounts SET vk_login=? WHERE name=?", ("77757639638", "1.2.3 Иван"))
    lines = [
        "77757639638:pw`t`UA`tmr_lvid=x,remixstid=y",       # найден, но без remixsid
        "70000000000:pw`t`UA`remixsid=S",                    # логина нет в панели
    ]
    r = client.post("/api/cookies/load", files=_vkt_file(*lines), headers=_hdr({"id": 555})).json()
    assert r["saved"] == ["1.2.3 Иван"] and r["no_auth"] == ["1.2.3 Иван"]
    assert r["unmatched"] == ["70000000000"]


def test_cookies_import_forbidden_for_employee(client):
    with db.connect() as c:
        db.set_role(c, "888", "user")
    r = client.post("/api/cookies/load",
                    files=_vkt_file("7`t`UA`remixsid=S"), headers=_hdr({"id": 888}))
    assert r.status_code == 403


def test_cookies_set_stores_without_network(client, monkeypatch):
    """Загрузка куков НЕ ходит в сеть (Undetectable) — только пишет в базу; в профиль
    они попадут при входе. Раньше 30+ файлов вешали панель сетевыми вызовами."""
    calls = []
    monkeypatch.setattr(undetectable, "set_cookies", lambda pid, cookies: calls.append(pid))
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.request_replacement(c, "1.2.3 Иван")
        c.execute("UPDATE accounts SET profile_id=? WHERE name=?", ("PID9", "1.2.3 Иван"))
    r = client.post("/api/cookies/set", json={"name": "1.2.3 Иван", "text": _NETSCAPE_OK},
                    headers=_hdr({"id": 555})).json()
    assert r["count"] == 2 and calls == []          # в сеть не ходили
    with db.connect() as c:
        assert db.get_account(c, "1.2.3 Иван")["cookies"]


def test_cookies_load_no_network(client, monkeypatch):
    calls = []
    monkeypatch.setattr(undetectable, "set_cookies", lambda pid, cookies: calls.append(pid))
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.request_replacement(c, "1.2.3 Иван")
        c.execute("UPDATE accounts SET vk_login=?, profile_id=? WHERE name=?",
                  ("77757639638", "PIDX", "1.2.3 Иван"))
    line = "77757639638:pw`t`UA`remixsid=S,remixnsid=N"
    r = client.post("/api/cookies/load", files=_vkt_file(line), headers=_hdr({"id": 555})).json()
    assert r["saved"] == ["1.2.3 Иван"] and calls == []
    with db.connect() as c:
        assert db.get_account(c, "1.2.3 Иван")["cookies"]


def test_cookies_load_netscape_matched_by_login_in_filename(client):
    """Файл вида «998702679942_N_xxx_netscape.txt» (имя не совпадает с аккаунтом) —
    берём логин из начала имени и находим аккаунт по нему, без переименования."""
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.request_replacement(c, "1.2.3 Иван")
        c.execute("UPDATE accounts SET vk_login=? WHERE name=?", ("+998702679942", "1.2.3 Иван"))
    files = [("files", ("998702679942_N_@4WCYFnehb_netscape.txt", _NETSCAPE_OK.encode(), "text/plain"))]
    r = client.post("/api/cookies/load", files=files, headers=_hdr({"id": 555})).json()
    assert r["saved"] == ["1.2.3 Иван"] and not r["errors"]


def test_cookies_load_netscape_still_matches_by_exact_name(client):
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.request_replacement(c, "1.2.3 Иван")
    files = [("files", ("1.2.3 Иван.txt", _NETSCAPE_OK.encode(), "text/plain"))]
    r = client.post("/api/cookies/load", files=files, headers=_hdr({"id": 555})).json()
    assert r["saved"] == ["1.2.3 Иван"]


def test_cookies_load_duplicate_login_resolved_by_password(client):
    """Логин у двух аккаунтов → выбираем по паролю из имени файла (login_pw_netscape)."""
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.request_replacement(c, "1.1.4 Илья Б")
        db.request_replacement(c, "1.2.3 Илья Е")
        c.execute("UPDATE accounts SET vk_login=?, vk_password=? WHERE name=?",
                  ("+5564984460232", "76bFruuN@he#", "1.1.4 Илья Б"))
        c.execute("UPDATE accounts SET vk_login=?, vk_password=? WHERE name=?",
                  ("+5564984460232", "otherpass", "1.2.3 Илья Е"))
    files = [("files", ("5564984460232_76bFruuN@he#_netscape.txt", _NETSCAPE_OK.encode(), "text/plain"))]
    r = client.post("/api/cookies/load", files=files, headers=_hdr({"id": 555})).json()
    assert r["saved"] == ["1.1.4 Илья Б"] and not r["errors"]


def test_cookies_load_same_login_password_writes_to_all_copies(client):
    """Один VK-аккаунт заведён в двух пачках (одинаковые логин+пароль) → куки
    пишутся в ОБЕ копии, без ошибки и без переименования файла."""
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.request_replacement(c, "4.4.3 Никита Е")
        db.request_replacement(c, "4.8.3 Никита А")
        c.execute("UPDATE accounts SET vk_login=?, vk_password=? WHERE name=?",
                  ("+601116592660", "BJ$_356c#nD2pR4", "4.4.3 Никита Е"))
        c.execute("UPDATE accounts SET vk_login=?, vk_password=? WHERE name=?",
                  ("+601116592660", "BJ$_356c#nD2pR4", "4.8.3 Никита А"))
    files = [("files", ("601116592660_BJ$_356c#nD2pR4_netscape.txt",
                        _NETSCAPE_OK.encode(), "text/plain"))]
    r = client.post("/api/cookies/load", files=files, headers=_hdr({"id": 555})).json()
    assert sorted(r["saved"]) == ["4.4.3 Никита Е", "4.8.3 Никита А"]
    assert not r["errors"]
    # дубль виден в отчёте явно (структурой — окно показывает папку/статус каждой копии)
    md = r["multi_detail"]
    assert len(md) == 1 and md[0]["login"] == "601116592660"
    accs = {a["name"]: a for a in md[0]["accounts"]}
    assert set(accs) == {"4.4.3 Никита Е", "4.8.3 Никита А"}
    assert all(a["pending"] for a in accs.values())          # обе ждут выдачи
    assert {"folder", "status", "label"} <= set(accs["4.4.3 Никита Е"])


def test_cookies_load_ignores_deleted_row_with_same_login(client):
    """Удалённая строка со старым логином не считается копией: куки идут живому аккаунту,
    без «логин у нескольких» и без ложного предупреждения о дубле."""
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.request_replacement(c, "old D")
        db.request_replacement(c, "new E")
        c.execute("UPDATE accounts SET vk_login=?, vk_password=? WHERE name IN ('old D','new E')",
                  ("+601116592660", "pw"))
        db.set_status(c, "old D", "deleted")
    files = [("files", ("601116592660_nomatch_netscape.txt", _NETSCAPE_OK.encode(), "text/plain"))]
    r = client.post("/api/cookies/load", files=files, headers=_hdr({"id": 555})).json()
    assert r["saved"] == ["new E"] and not r["errors"] and r["multi_detail"] == []


def test_cookies_load_falls_back_to_deleted_row_when_no_live_one(client):
    """Логин есть только у удалённой строки (её вернут через action=create) — куки
    сохраняем ей, а не теряем в «не найден»."""
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.request_replacement(c, "old D")
        c.execute("UPDATE accounts SET vk_login=?, vk_password=? WHERE name='old D'",
                  ("+601116592660", "pw"))
        db.set_status(c, "old D", "deleted")
    files = [("files", ("601116592660_pw_netscape.txt", _NETSCAPE_OK.encode(), "text/plain"))]
    r = client.post("/api/cookies/load", files=files, headers=_hdr({"id": 555})).json()
    assert r["saved"] == ["old D"] and not r["errors"]


def test_cookies_load_duplicate_login_ambiguous_reported(client):
    """Логин у двух, пароль не различил → честная ошибка, а не «не нашёл»."""
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.request_replacement(c, "acc A")
        db.request_replacement(c, "acc B")
        c.execute("UPDATE accounts SET vk_login=?, vk_password=? WHERE name=?",
                  ("+5564984460232", "pwA", "acc A"))
        c.execute("UPDATE accounts SET vk_login=?, vk_password=? WHERE name=?",
                  ("+5564984460232", "pwB", "acc B"))
    files = [("files", ("5564984460232_nomatch_netscape.txt", _NETSCAPE_OK.encode(), "text/plain"))]
    r = client.post("/api/cookies/load", files=files, headers=_hdr({"id": 555})).json()
    assert r["saved"] == []
    assert any("логин у нескольких" in e for e in r["errors"])


def test_cookies_load_same_login_from_two_files_is_one_multi_entry(client):
    """Один и тот же логин пришёл двумя файлами — в отчёте одна запись о дубле, а не две."""
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.request_replacement(c, "4.4.3 Никита Е")
        db.request_replacement(c, "4.8.3 Никита А")
        c.execute("UPDATE accounts SET vk_login=?, vk_password=? WHERE name IN ('4.4.3 Никита Е','4.8.3 Никита А')",
                  ("+601116592660", "pw"))
    files = [("files", ("601116592660_pw_netscape.txt", _NETSCAPE_OK.encode(), "text/plain")),
             ("files", ("601116592660_pw_netscape (1).txt", _NETSCAPE_OK.encode(), "text/plain"))]
    r = client.post("/api/cookies/load", files=files, headers=_hdr({"id": 555})).json()
    assert not r["errors"]                                   # «(1)» не ломает разбор имени
    assert sorted(r["saved"]) == ["4.4.3 Никита Е", "4.8.3 Никита А"]   # каждый профиль один раз
    assert len(r["multi_detail"]) == 1                       # один логин — одна запись
    assert len(r["multi_detail"][0]["accounts"]) == 2
    assert r["seen"] == 2


def test_clean_stem_strips_browser_duplicate_suffix():
    from panel import webapp
    assert webapp._clean_stem("601116592660_pw_netscape (1).txt") == "601116592660_pw_netscape"
    assert webapp._clean_stem("1.2.3 Имя.txt") == "1.2.3 Имя"
    assert webapp._password_from_stem(webapp._clean_stem("79_p@ss_netscape (12).txt")) == "p@ss"


# --- осколки по живому антику: строка без профиля логин не держит --------------

def _antik_with_orphan(c, monkeypatch, orphan, login, extra_live=()):
    """База: orphan выдан с login, но его профиля в антике нет; плюс живые аккаунты
    (чтобы доля осколков была правдоподобной, а не «неполный /list»)."""
    db.queue_replacement(c, orphan, login, "pw")
    # как у настоящих осколков: выдан давно, действие снято, профиль удалён в антике
    c.execute("UPDATE accounts SET profile_id='gone', status='already_logged_in', action=NULL "
              "WHERE name=?", (orphan,))
    live = [f"9.9.{i} Живой" for i in range(6)] + list(extra_live)
    for i, nm in enumerate(live):
        db.upsert_account(c, {"name": nm, "vk_login": f"+7000{i}", "vk_password": "p",
                              "proxy": "", "action": "", "sheet": "s"})
        c.execute("UPDATE accounts SET profile_id=? WHERE name=?", (f"p{i}", nm))
    profiles = [{"id": f"p{i}", "name": nm} for i, nm in enumerate(live)]
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: profiles)
    # осколок уже отметила прошлая фоновая сверка (второе наблюдение)
    db.set_setting(c, "orphan_names", '["' + orphan + '"]')
    return profiles


def test_replace_allowed_when_holder_profile_is_gone_from_antik(client, monkeypatch):
    """Логин числится за 1.7.1 A, но его профиля в антике нет (осколок) — выдать логин
    живому 1.3.1 B можно: это перенос аккаунта, а не дубль."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        profiles = _antik_with_orphan(c, monkeypatch, "1.7.1 A", "+79990000000",
                                      extra_live=["1.3.1 B"])
    body = client.post("/api/replace", headers=_hdr({"id": 777}), json={"items": [
        {"name": "1.3.1 B", "login": "79990000000", "password": "x"}]}).json()
    assert body["done"] == ["1.3.1 B"] and body["taken"] == []


def test_replace_still_refused_when_holder_profile_exists(client, monkeypatch):
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        _antik_with_orphan(c, monkeypatch, "1.7.1 A", "+79990000000", extra_live=["1.3.1 B"])
        c.execute("UPDATE accounts SET profile_id='p-a' WHERE name='1.7.1 A'")
    profiles = undetectable.list_profiles() + [{"id": "p-a", "name": "1.7.1 A"}]
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: profiles)
    body = client.post("/api/replace", headers=_hdr({"id": 777}), json={"items": [
        {"name": "1.3.1 B", "login": "79990000000", "password": "x"}]}).json()
    assert body["done"] == [] and len(body["taken"]) == 1      # живой профиль — дубль


# --- кнопка «Сверить с антиком» -------------------------------------------------

def _sync(client, confirm=None, uid=777):
    return client.post("/api/antik/sync", headers=_hdr({"id": uid}),
                       json={"confirm": confirm or []})


def test_antik_sync_button_frees_login_only_after_confirmation(client, monkeypatch):
    """Профиль прежнего владельца удалён в антике, фоновой сверки ещё не было — выдача
    упирается в «логин занят». Первое нажатие только показывает, у кого профиля нет;
    логин освобождается после подтверждения — и та же выдача проходит."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        _antik_with_orphan(c, monkeypatch, "1.7.1 A", "+79990000000", extra_live=["1.3.1 B"])
        c.execute("DELETE FROM settings WHERE key='orphan_names'")   # сверки ещё не было
    item = {"items": [{"name": "1.3.1 B", "login": "79990000000", "password": "x"}]}
    replace = lambda: client.post("/api/replace", headers=_hdr({"id": 777}), json=item).json()
    assert replace()["done"] == []

    r = _sync(client).json()
    assert r["ok"] is True and r["profiles"] == 7 and r["antik_at"]
    assert r["pending"] == ["1.7.1 A"] and r["orphans"] == [] and r["freed"] == []
    assert len(replace()["taken"]) == 1                 # показали, но ещё не освободили

    r = _sync(client, ["1.7.1 A"]).json()
    assert r["freed"] == ["1.7.1 A"] and r["orphans"] == ["1.7.1 A"] and r["pending"] == []
    after = replace()
    assert after["done"] == ["1.3.1 B"] and after["taken"] == []


def test_antik_sync_button_confirms_only_what_fresh_list_lacks(client, monkeypatch):
    """Подтверждение перепроверяется по свежему /list: имя, чей профиль на месте (или
    которого нет в базе), не отмечается; уже отмеченные раньше отметку сохраняют."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        _antik_with_orphan(c, monkeypatch, "1.7.1 A", "+79990000000", extra_live=["1.3.1 B"])
    r = _sync(client, ["1.3.1 B", "9.9.0 Живой", "нет такого"]).json()
    assert r["freed"] == [] and r["orphans"] == ["1.7.1 A"] and r["pending"] == []
    with db.connect() as c:
        assert db.get_setting(c, "orphan_names") == '["1.7.1 A"]'
        assert db.take_unsent(c) == []                   # новых отметок нет — и пинга нет


def test_antik_sync_button_updates_folders_and_reports_them(client, monkeypatch):
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        for i in range(3):
            db.upsert_account(c, {"name": f"2.4.{i} К", "vk_login": f"+7111{i}", "vk_password": "p",
                                  "proxy": "", "action": "", "sheet": "s"})
            c.execute("UPDATE accounts SET profile_id=?, folder='Старая' WHERE name=?",
                      (f"p{i}", f"2.4.{i} К"))
    profiles = [{"id": f"p{i}", "name": f"2.4.{i} К",
                 "cloud_group": "Новая" if i == 0 else "Старая"} for i in range(3)]
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: profiles)
    r = client.post("/api/antik/sync", headers=_hdr({"id": 777})).json()   # и без тела запроса
    assert r["ok"] is True and r["orphans"] == [] and r["pending"] == []
    assert r["moved"] == [{"name": "2.4.0 К", "old": "Старая", "new": "Новая"}]
    with db.connect() as c:
        assert db.get_account(c, "2.4.0 К")["folder"] == "Новая"
        assert db.get_account(c, "2.4.1 К")["folder"] == "Старая"
    acc = client.get("/api/accounts", headers=_hdr({"id": 777})).json()
    assert acc["antik_at"]                               # в панели видно, когда сверялись


def test_antik_sync_button_changes_nothing_on_incomplete_or_dead_antik(client, monkeypatch):
    """Неполный /list (пропала большая часть профилей) и недоступный антик: кнопка ничего
    не метит даже с подтверждением и объясняет почему — защита та же, что у фоновой."""
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.set_role(c, "777", "issuer")
        for i in range(4):
            db.upsert_account(c, {"name": f"a{i}", "vk_login": f"+7222{i}", "vk_password": "p",
                                  "proxy": "", "action": "", "sheet": "s"})
            c.execute("UPDATE accounts SET profile_id=? WHERE name=?", (f"p{i}", f"a{i}"))
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [{"id": "p0", "name": "a0"}])
    r = _sync(client, ["a1", "a2", "a3"]).json()
    assert r["ok"] is False and r["reason"] == "suspicious"
    assert "у 3 из 4" in r["message"]                    # сколько пропало — словами

    def _down(**k):
        raise RuntimeError("antik down")
    monkeypatch.setattr(undetectable, "list_profiles", _down)
    r = _sync(client, ["a1"]).json()
    assert r["ok"] is False and r["reason"] == "unavailable" and r["message"]
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [])
    assert _sync(client, ["a1"]).json()["reason"] == "empty"
    with db.connect() as c:
        assert db.get_setting(c, "orphan_names") is None       # ничего не записано
        assert db.take_unsent(c) == []
    assert client.get("/api/accounts", headers=_hdr({"id": 777})).json()["antik_at"] == ""


def test_antik_sync_button_pings_admins_about_confirmed_orphans_once(client, monkeypatch):
    """Показ без подтверждения никого не пингует и фоновой сверке не мешает (для неё
    осколок всё ещё новый). После подтверждения сообщение админам ставит сама кнопка —
    фоновая сверка «новым» этот осколок уже не посчитает."""
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.set_role(c, "777", "issuer")
        _antik_with_orphan(c, monkeypatch, "1.7.1 A", "+79990000000")
        c.execute("DELETE FROM settings WHERE key='orphan_names'")
    assert _sync(client).json()["pending"] == ["1.7.1 A"]
    with db.connect() as c:
        assert db.take_unsent(c) == []
    assert _sync(client, ["1.7.1 A"]).json()["freed"] == ["1.7.1 A"]
    with db.connect() as c:
        sent = db.take_unsent(c)
    assert [n["chat_id"] for n in sent] == ["555"]              # админу, а не нажавшему
    assert "1.7.1 A" in sent[0]["text"]
    assert _sync(client, ["1.7.1 A"]).json()["freed"] == []
    with db.connect() as c:
        assert db.take_unsent(c) == []                           # повторно не пишем
    assert bot._orphan_scan() == ({"1.7.1 A"}, set())            # и фоновая не продублирует


def test_antik_sync_button_tidies_names_first(client, monkeypatch):
    from core import undetectable
    profiles = [{"id": "P1", "name": "7.5.2Игорь А", "cloud_group": "Г"}]
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [dict(p) for p in profiles])
    monkeypatch.setattr(undetectable, "update_profile", lambda pid, cfg: profiles[0].update(cfg))
    monkeypatch.setattr(undetectable, "MOVE_VERIFY_PAUSE", 0)
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.upsert_account(c, {"name": "7.5.2Игорь А", "vk_login": "+7", "vk_password": "p"})
        c.execute("UPDATE accounts SET profile_id='P1', status='logged_in'")
    r = _sync(client).json()
    assert r["ok"] and r["tidied"] == [{"name": "7.5.2Игорь А", "new": "7.5.2 Игорь А"}]
    assert profiles[0]["name"] == "7.5.2 Игорь А" and r["names"]["rename"] == [] == r["pending"]
    assert _sync(client).json()["tidied"] == []


def test_background_scan_still_marks_and_reports_what_button_only_showed(client, monkeypatch):
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        _antik_with_orphan(c, monkeypatch, "1.7.1 A", "+79990000000")
        c.execute("DELETE FROM settings WHERE key='orphan_names'")
    assert _sync(client).json()["pending"] == ["1.7.1 A"]
    assert bot._orphan_scan() == ({"1.7.1 A"}, {"1.7.1 A"})


def test_antik_sync_button_is_for_staff_and_one_at_a_time(client, monkeypatch):
    with db.connect() as c:
        db.set_role(c, "111", "user")
        db.set_role(c, "777", "issuer")
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [])
    assert _sync(client, uid=111).status_code == 403
    assert webapp._antik_sync_lock.acquire(blocking=False)       # сверка «уже идёт»
    try:
        assert _sync(client).status_code == 409
    finally:
        webapp._antik_sync_lock.release()
    assert _sync(client).status_code == 200


def test_cookies_skip_orphan_copy_and_report_no_conflict(client, monkeypatch):
    """Куки по логину ложатся только в живую копию; осколок (профиля нет) не получает
    куки и не даёт ложного «дубля»."""
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        _antik_with_orphan(c, monkeypatch, "4.7.3 Старый", "+601116592660",
                           extra_live=["4.3.3 Новый"])
        c.execute("UPDATE accounts SET vk_login=?, vk_password=? WHERE name='4.3.3 Новый'",
                  ("601116592660", "pw"))
    files = [("files", ("601116592660_pw_netscape.txt", _NETSCAPE_OK.encode(), "text/plain"))]
    r = client.post("/api/cookies/load", files=files, headers=_hdr({"id": 555})).json()
    assert r["saved"] == ["4.3.3 Новый"] and r["multi_detail"] == [] and not r["errors"]



def test_cookies_on_orphan_only_login_reported_as_no_profile(client, monkeypatch):
    """Логин есть только у осколка — куки сохраняются в него, но отчёт честно говорит,
    что профиля нет (а не просто «сохранено»)."""
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        _antik_with_orphan(c, monkeypatch, "4.7.3 Старый", "+601116592660")
        c.execute("UPDATE accounts SET vk_password='pw' WHERE name='4.7.3 Старый'")
    files = [("files", ("601116592660_pw_netscape.txt", _NETSCAPE_OK.encode(), "text/plain"))]
    r = client.post("/api/cookies/load", files=files, headers=_hdr({"id": 555})).json()
    assert r["saved"] == ["4.7.3 Старый"] and r["no_profile"] == ["4.7.3 Старый"]
    assert r["no_profile_detail"][0]["gone"] == "orphan"     # числится рабочим, профиля нет


def test_cookies_for_deleted_row_being_restored_count_as_live(client, monkeypatch):
    """Удалённая строка, которую восстанавливают (action=create), — живая: куки ей идут
    без пометки «профиля нет»."""
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.request_replacement(c, "old D")
        c.execute("UPDATE accounts SET vk_login=?, vk_password=?, status='deleted', action='create' "
                  "WHERE name='old D'", ("+601116592660", "pw"))
    files = [("files", ("601116592660_pw_netscape.txt", _NETSCAPE_OK.encode(), "text/plain"))]
    r = client.post("/api/cookies/load", files=files, headers=_hdr({"id": 555})).json()
    assert r["saved"] == ["old D"] and r["no_profile"] == []



def test_cookies_load_reports_old_account_cookies_on_request(client):
    """В заявке ещё логин заменяемого аккаунта, и пришли его куки: сохраняем (ничего не
    теряем), но отчёт прямо говорит, что в новый профиль они не пойдут."""
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.upsert_account(c, {"name": "1.2.3 Иван", "vk_login": "+998702679942",
                              "vk_password": "p", "proxy": "", "action": "", "sheet": "s"})
        db.request_replacement(c, "1.2.3 Иван")
    files = [("files", ("998702679942_p_netscape.txt", _NETSCAPE_OK.encode(), "text/plain"))]
    r = client.post("/api/cookies/load", files=files, headers=_hdr({"id": 555})).json()
    assert r["saved"] == ["1.2.3 Иван"] and r["old_account"] == ["1.2.3 Иван"]
    with db.connect() as c:
        db.save_draft(c, "1.2.3 Иван", "+998700000001", "p2")    # вписали новый логин
    files = [("files", ("998700000001_p2_netscape.txt", _NETSCAPE_OK.encode(), "text/plain"))]
    r = client.post("/api/cookies/load", files=files, headers=_hdr({"id": 555})).json()
    assert r["saved"] == ["1.2.3 Иван"] and r["old_account"] == []
    with db.connect() as c:
        assert db.cookies_usable(db.get_account(c, "1.2.3 Иван")) is True



def test_cookies_set_reports_when_cookies_will_not_be_used(client):
    """Ручная вставка куков в заявку, где ещё логин заменяемого аккаунта: сохраняем,
    но ответ честно говорит, что в профиль они не пойдут."""
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.upsert_account(c, {"name": "1.2.3 Иван", "vk_login": "+998702679942",
                              "vk_password": "p", "proxy": "", "action": "", "sheet": "s"})
        db.request_replacement(c, "1.2.3 Иван")
    r = client.post("/api/cookies/set", json={"name": "1.2.3 Иван", "text": _NETSCAPE_OK},
                    headers=_hdr({"id": 555})).json()
    assert r["count"] == 2 and r["usable"] is False
    with db.connect() as c:
        db.cancel_request(c, "1.2.3 Иван")                 # заявку отменили — куки снова в деле
        assert db.cookies_usable(db.get_account(c, "1.2.3 Иван")) is True



def test_cookies_load_reports_folder_of_dead_row(client):
    """Логин есть только у удалённого аккаунта — отчёт показывает его папку, чтобы было
    видно, ЧЕЙ это логин (обычно удалённая пачка), а не просто имя."""
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.upsert_account(c, {"name": "1.7.1 Виктор", "vk_login": "+998702679942",
                              "vk_password": "p", "proxy": "", "action": "", "sheet": "s"})
        c.execute("UPDATE accounts SET status='deleted', folder='Вегас 7' WHERE name='1.7.1 Виктор'")
    files = [("files", ("998702679942_p_netscape.txt", _NETSCAPE_OK.encode(), "text/plain"))]
    r = client.post("/api/cookies/load", files=files, headers=_hdr({"id": 555})).json()
    assert r["no_profile"] == ["1.7.1 Виктор"]
    d = r["no_profile_detail"][0]
    assert d["folder"] == "Вегас 7" and d["gone"] == "deleted"



# --- перенос профиля в папку: облачный — через update {group} ----------------------

def _folder_spies(monkeypatch, profiles, fail=()):
    calls = []
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: profiles)

    by_id = {p["id"]: p for p in profiles}

    def upd(pid, cfg):
        if pid in fail:
            raise undetectable.UndetectableError("boom")
        calls.append(("update", pid, cfg.get("group")))
        by_id[pid]["cloud_group"] = cfg.get("group")       # антик перенёс
        return {}

    def cloud(ids, group=None):
        calls.append(("tocloud", ids[0], group))
        by_id[ids[0]]["cloud_group"] = group
        return {}
    monkeypatch.setattr(undetectable, "update_profile", upd)
    monkeypatch.setattr(undetectable, "to_cloud", cloud)
    return calls


def test_assign_folder_moves_cloud_profile_via_update_group(client, monkeypatch):
    """Случай с прода: tocloud уже облачный профиль в другую группу не переносит —
    профиль висел «в антике пока «Рилликс»». Облачный переносим через update {group}."""
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.upsert_account(c, {"name": "3.2.3 Без профиля", "vk_login": "+7", "vk_password": "p"})
    calls = _folder_spies(monkeypatch, [
        {"id": "P1", "name": "3.2.1 Александр", "cloud_id": "c1", "cloud_group": "Рилликс 2 себе"},
        {"id": "P2", "name": "3.2.2 Локальный"},
    ])
    r = client.post("/api/profiles/assign_folder",
                    json={"names": ["3.2.1 Александр", "3.2.2 Локальный", "3.2.3 Без профиля"],
                          "group": "Гоблин-Демвос 2 пачка"}, headers=_hdr({"id": 555})).json()
    assert ("update", "P1", "Гоблин-Демвос 2 пачка") in calls      # облачный — update
    assert ("tocloud", "P2", "Гоблин-Демвос 2 пачка") in calls     # локальный — в облако
    assert len(calls) == 2 and r["failed"] == []                    # без профиля — не ошибка
    with db.connect() as c:
        assert db.get_account(c, "3.2.3 Без профиля")["folder"] == "Гоблин-Демвос 2 пачка"


def test_assign_folder_reports_profiles_antik_did_not_move(client, monkeypatch):
    with db.connect() as c:
        db.set_role(c, "555", "admin")
    _folder_spies(monkeypatch, [{"id": "P1", "name": "3.2.1 Александр", "cloud_id": "c1"}],
                  fail=("P1",))
    r = client.post("/api/profiles/assign_folder",
                    json={"names": ["3.2.1 Александр"], "group": "X"},
                    headers=_hdr({"id": 555})).json()
    assert r["assigned"] == ["3.2.1 Александр"] and r["failed"] == ["3.2.1 Александр"]



def test_assign_folder_reports_silent_noop_of_antik(client, monkeypatch):
    """Антик ответил «успешно», а профиль остался в старой папке (как было с tocloud
    у облачного профиля) — ответу не верим, проверяем /list и сообщаем."""
    with db.connect() as c:
        db.set_role(c, "555", "admin")
    profiles = [{"id": "P1", "name": "3.2.1 Александр", "cloud_id": "c1", "cloud_group": "Рилликс"}]
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: profiles)
    monkeypatch.setattr(undetectable, "update_profile", lambda pid, cfg: {})   # «успех», без переноса
    r = client.post("/api/profiles/assign_folder", json={"names": ["3.2.1 Александр"], "group": "X"},
                    headers=_hdr({"id": 555})).json()
    assert r["failed"] == ["3.2.1 Александр"]


def test_move_to_group_skips_profiles_already_there(monkeypatch):
    calls = []
    monkeypatch.setattr(undetectable, "list_profiles",
                        lambda **k: [{"id": "P1", "name": "A", "cloud_id": "c", "cloud_group": "X"}])
    monkeypatch.setattr(undetectable, "update_profile", lambda pid, cfg: calls.append(pid))
    assert undetectable.move_to_group(["A"], "X") == [] and calls == []


def test_move_to_group_never_moves_one_of_twins_at_random(monkeypatch):
    """Два профиля с одним именем в разных папках: первый попавшийся мог быть чужим."""
    calls, reasons = [], {}
    twins = [{"id": "P1", "name": "A", "cloud_id": "c1", "cloud_group": "Фред"},
             {"id": "P2", "name": "A", "cloud_id": "c2", "cloud_group": "Дарси"}]
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: twins)
    monkeypatch.setattr(undetectable, "update_profile", lambda pid, cfg: calls.append(pid))
    assert undetectable.move_to_group(["A"], "Дарси") == [] and calls == []    # один уже там
    assert undetectable.move_to_group(["A"], "Новая", reasons) == ["A"] and calls == []
    assert reasons == {"A": "dups"}


def test_profile_finder_prefers_the_profile_the_panel_knows(client):
    twins = [{"id": "OLD", "name": "A", "cloud_group": "Фред"},
             {"id": "NEW", "name": "A", "cloud_id": "CN", "cloud_group": "Дарси"}]
    assert undetectable.profile_finder(twins)("A")["id"] == "OLD"
    assert undetectable.profile_finder(twins, {"CN"})("A")["id"] == "NEW"
    with db.connect() as c:
        db.upsert_account(c, {"name": "A", "vk_login": "+7", "vk_password": "p"})
        db.set_cloud_id(c, "A", "CN")
        assert "CN" in db.known_profile_ids(c)
    assert webapp._index_profiles(twins)("A")["id"] == "NEW"



def test_assign_folder_marks_unmoved_choice(client, monkeypatch):
    with db.connect() as c:
        db.set_role(c, "555", "admin")
        db.upsert_account(c, {"name": "3.2.1 Александр", "vk_login": "+7", "vk_password": "p"})
    _folder_spies(monkeypatch, [{"id": "P1", "name": "3.2.1 Александр", "cloud_id": "c1"}],
                  fail=("P1",))
    client.post("/api/profiles/assign_folder", json={"names": ["3.2.1 Александр"], "group": "X"},
                headers=_hdr({"id": 555}))
    with db.connect() as c:
        assert db.folder_move_pending(c, "3.2.1 Александр") is True



def test_move_to_group_unlocks_locked_profile(monkeypatch):
    """С прода: профиль Locked (открыт у кого-то или неправильно закрыт) антик не
    переносит — снимаем замок, как бот перед каждым входом, и переносим."""
    profiles = [{"id": "P1", "name": "3.4.3 А", "cloud_id": "c", "cloud_group": "[Рилликс] 4", "status": "Locked"}]
    ev = []
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: profiles)
    monkeypatch.setattr(undetectable, "unlock_profile", lambda pid: ev.append(("unlock", pid)))

    def upd(pid, cfg):
        ev.append(("update", pid))
        profiles[0]["cloud_group"] = cfg["group"]
    monkeypatch.setattr(undetectable, "update_profile", upd)
    reasons, unlocked = {}, []
    assert undetectable.move_to_group(["3.4.3 А"], "[Гоблин] Демвос 4", reasons, unlocked,
                                      allow_unlock=True) == []
    assert ev == [("unlock", "P1"), ("update", "P1")] and unlocked == ["3.4.3 А"]


def test_move_to_group_does_not_unlock_without_permission_or_by_similar_name(monkeypatch):
    """Автоподстановка/скрипты замок не снимают; и не по «похожему» имени."""
    profiles = [{"id": "P1", "name": "3.4.3 А", "cloud_id": "c", "cloud_group": "Y", "status": "Locked"}]
    calls = []
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: profiles)
    monkeypatch.setattr(undetectable, "unlock_profile", lambda pid: calls.append("unlock"))
    monkeypatch.setattr(undetectable, "update_profile", lambda pid, cfg: calls.append("update"))
    r = {}
    assert undetectable.move_to_group(["3.4.3 А"], "X", r) == ["3.4.3 А"] and r == {"3.4.3 А": "locked"}
    r = {}
    assert undetectable.move_to_group(["3.4.3 А 2"], "X", r, allow_unlock=True) == ["3.4.3 А 2"]
    assert calls == [] and r == {"3.4.3 А 2": "locked"}


def test_move_to_group_never_unlocks_profile_open_here(monkeypatch):
    """Открытый на сервере (вход бота): замок не снимаем, перенос пробуем; не вышел —
    причина «открыт сейчас»."""
    profiles = [{"id": "P1", "name": "А", "cloud_id": "c", "cloud_group": "Y", "status": "Started"}]
    calls = []
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: profiles)
    monkeypatch.setattr(undetectable, "unlock_profile", lambda pid: calls.append("unlock"))
    monkeypatch.setattr(undetectable, "update_profile", lambda pid, cfg: calls.append("update"))
    reasons = {}
    assert undetectable.move_to_group(["А"], "X", reasons, allow_unlock=True) == ["А"]
    assert calls == ["update"] and reasons == {"А": "started"}


def test_assign_folder_reports_reasons_and_unlocked(client, monkeypatch):
    with db.connect() as c:
        db.set_role(c, "555", "admin")
    profiles = [{"id": "P1", "name": "3.4.3 А", "cloud_id": "c", "cloud_group": "Y", "status": "Locked"},
                {"id": "P2", "name": "3.4.4 Б", "cloud_id": "c2", "cloud_group": "Y", "status": "Started"}]
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: profiles)
    monkeypatch.setattr(undetectable, "unlock_profile", lambda pid: None)
    monkeypatch.setattr(undetectable, "update_profile",
                        lambda pid, cfg: profiles[0].__setitem__("cloud_group", cfg["group"]))
    monkeypatch.setattr(undetectable, "update_profile",
                        lambda pid, cfg: pid == "P1" and profiles[0].__setitem__("cloud_group", cfg["group"]))
    r = client.post("/api/profiles/assign_folder", json={"names": ["3.4.3 А", "3.4.4 Б"], "group": "X"},
                    headers=_hdr({"id": 555})).json()
    assert r["unlocked"] == ["3.4.3 А"]
    assert r["failed"] == ["3.4.4 Б"] and r["reasons"] == {"3.4.4 Б": "started"}


def test_board_uses_a_fresh_profile_list_at_once(client, monkeypatch):
    """Список моложе LIST_STALE — доска отвечает сразу, а новый тянется фоном."""
    import threading
    from panel import webapp as w
    hold, calls = threading.Event(), []

    def listed(**k):
        calls.append(1)
        if len(calls) > 1:
            hold.wait(10)
        return [{"id": "p1", "name": "1.1 А", "cloud_group": "Фред"}]
    monkeypatch.setattr(undetectable, "list_profiles", listed)
    with db.connect() as c:
        db.set_role(c, "555", "issuer")
        db.upsert_account(c, {"name": "1.1 А"})
    get = lambda: client.get("/api/accounts", headers=_hdr({"id": 555})).json()["items"][0]  # noqa: E731
    get(), get()
    assert len(calls) == 1                                    # моложе LIST_REUSE — не спрашиваем
    monkeypatch.setattr(w, "LIST_REUSE", 0)
    t0 = w.time.monotonic()
    try:
        assert get()["cloud_folder"] == "Фред" and w.time.monotonic() - t0 < w.LIST_WAIT
    finally:
        hold.set()
        w._list_job.result(timeout=5)
    assert len(calls) == 2


def test_request_checks_names_with_one_profile_list(client, monkeypatch):
    calls = []
    monkeypatch.setattr(undetectable, "list_profiles",
                        lambda **k: calls.append(1) or [{"id": "1", "name": "n1"}])
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
    r = client.post("/api/request", json={"names": "n1\nn2\nn3", "reason": "ban_hook"},
                    headers=_hdr({"id": 777})).json()
    assert r["unknown"] == ["n2", "n3"] and len(calls) == 1


def test_retry_asks_antik_once_and_outside_the_transaction(client, monkeypatch):
    """Пока антик думает, бот и другие выдающие должны писать в базу."""
    calls = []

    def listed(**k):
        calls.append(1)
        with db.connect() as c:                               # не ждём чужую транзакцию
            c.execute("PRAGMA busy_timeout=0")
            c.execute("UPDATE accounts SET vk_id='1'")
        return []
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        for n in ("a", "b", "c"):
            db.upsert_account(c, {"name": n})
            db.set_status(c, n, "failed")
        db.set_profile_id(c, "a", "P")
    monkeypatch.setattr(undetectable, "list_profiles", listed)
    r = client.post("/api/retry", json={"names": ["a", "b", "c"]}, headers=_hdr({"id": 777})).json()
    assert r["retried"] == ["a"] and r["no_profile"] == ["b", "c"] and len(calls) == 1


def test_cookie_upload_does_not_block_the_event_loop(client, monkeypatch):
    import threading
    from panel import webapp as w
    seen = []
    real = w._cookies_load
    monkeypatch.setattr(w, "_cookies_load", lambda *a: seen.append(threading.current_thread().name) or real(*a))
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
    r = client.post("/api/cookies/load", files=[("files", ("x.txt", b"-"))], headers=_hdr({"id": 777}))
    assert r.status_code == 200 and r.json()["seen"] == 1
    assert "worker" in seen[0].lower()


def test_answers_are_compressed(client):
    r = client.get("/", headers={"Accept-Encoding": "gzip"})
    assert r.headers["content-encoding"] == "gzip" and "</html>" in r.text
    assert r.headers["cache-control"] == "no-cache"          # обновили сайт — страница новая без Ctrl+F5


def test_bulk_replace_saves_the_pasted_proxy(client, monkeypatch):
    """Профиля нет, прокси вставлен вместе с кредами — замена ставится, прокси записан."""
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [{"id": "1", "name": "other"}])
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
    items = [{"name": "new", "login": "79990000001", "password": "p", "proxy": "1.2.3.4:80:u:w"},
             {"name": "none", "login": "79990000002", "password": "p"},
             {"name": "broken", "login": "79990000003", "password": "p", "proxy": "nope"}]
    r = client.post("/api/replace", json={"items": items}, headers=_hdr({"id": 777})).json()
    assert r["done"] == ["new"] and r["need_proxy"] == ["none"] and r["bad"] == ["broken"]
    with db.connect() as c:
        assert db.get_account(c, "new")["proxy"] == "1.2.3.4:80:u:w"
        assert db.get_account(c, "broken") is None


def test_roster_gives_nicks_of_everyone_with_requests(client):
    """Список сотрудников собирается и из заявок: ник нужен и тем, у кого роли нет."""
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.set_role(c, "200", "user")
        db.set_nick(c, "200", "Rill")
        db.set_nick(c, "300", "mist")
        db.request_replacement(c, "a", requested_by="x", requested_chat="300", reason="ban_hook")
        db.request_replacement(c, "b", requested_by="y", requested_chat="400", reason="ban_hook")
    r = client.get("/api/employees_roster", headers=_hdr({"id": 777})).json()
    assert [i["chat"] for i in r["items"]] == ["200"]
    assert r["nicks"] == {"200": "rill", "300": "mist"}


def test_accounts_fill_flag_only_for_admin_and_current_request(client):
    """Вход прошёл, а профиль VK не заполнен — админ видит fill=wait, и заявка не закрыта.
    Правка прошлой страницы (до этой заявки) не в счёт; старые заявки не трогаем."""
    new, old = "2026-12-20T10:00:00+00:00", "2026-12-01T10:00:00+00:00"
    late, early = "2026-12-20T12:00:00+00:00", "2026-12-20T09:00:00+00:00"
    rows = {"none": (new, None, None), "done": (new, "ok", late), "part": (new, "partial", late),
            "stale": (new, "ok", early), "queue": (new, "queued", late), "before": (old, None, None),
            "wait": (new, None, None)}
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.set_role(c, "888", "admin")
        for n, (asked, st, at) in rows.items():
            c.execute("INSERT INTO accounts(name, status) VALUES(?,?)",
                      (n, "requested" if n == "wait" else "logged_in"))
            c.execute("INSERT INTO replacements(name, requested_at) VALUES(?,?)", (n, asked))
            if st:
                i = db.vk_edit_add(c, "b", [(n, {"sex": "m"})], now=at)[0]
                c.execute("UPDATE vk_edits SET status=? WHERE id=?", (st, i))
    get = lambda uid: {a["name"]: a.get("fill") for a in client.get(
        "/api/accounts", headers=_hdr({"id": uid})).json()["items"]}
    assert get(888) == {"none": "wait", "done": "ok", "part": "wait", "stale": "wait",
                        "queue": "run", "before": "", "wait": ""}
    assert set(get(777).values()) == {None}


# --- «Имя из антика» --------------------------------------------------------------

def test_antik_names_show_then_take(client, monkeypatch):
    old, new = "5.1.1 Валерий Антонович", "5.1.1 Роман Антонович"
    with db.connect() as c:
        db.set_role(c, "777", "issuer")
        db.set_role(c, "778", "user")
        db.upsert_account(c, {"name": old, "vk_login": "+1", "vk_password": "p", "proxy": "",
                              "action": "", "sheet": "s"})
        c.execute("UPDATE accounts SET profile_id='P', status='logged_in'")
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [{"id": "P", "name": new}])
    post = lambda body, uid=777: client.post("/api/antik/names", headers=_hdr({"id": uid}), json=body)
    want = [{"name": old, "new": new, "resumes": False}]
    assert _sync(client).json()["names"] == {"rename": want, "skipped": []}
    assert post({"names": [old]}).json()["rename"] == want
    assert post({"take": [{"name": old, "new": new}]}, 778).status_code == 403
    assert post({"take": [{"name": old, "new": new}]}).json()["renamed"] == want
    with db.connect() as c:
        assert db.get_account(c, new) and not db.get_account(c, old)
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [])
    assert post({"names": [new]}).status_code == 503


def test_request_finds_account_with_extra_space(client, monkeypatch):
    """Заявка на «2.2.1 Иван» — это «2.2.1  Иван» из панели, а не вторая запись рядом."""
    two = "2.2.1  Иван Ильич"
    monkeypatch.setattr(bot, "_unknown_profiles", lambda names: set())
    monkeypatch.setattr(webapp.undetectable, "list_profiles", lambda **k: [{"id": "P1", "name": two}])
    with db.connect() as c:
        db.set_role(c, "777", "admin")
        db.upsert_account(c, {"name": two, "vk_login": "+1", "vk_password": "p"})
    h = _hdr({"id": 777})
    r = client.post("/api/request", json={"names": "2.2.1 Иван Ильич 1.2.3.4:80\n2.2.1  Иван Ильич",
                                          "reason": "ban_hook"}, headers=h).json()
    assert r["names"] == [two] and r["created"] == 1
    with db.connect() as c:
        assert [a["name"] for a in db.list_accounts(c)] == [two]
        assert db.get_account(c, two)["proxy"] == "1.2.3.4:80"
    body = {"items": [{"name": "2.2.1 Иван Ильич", "login": "79990000001", "password": "p"}]}
    assert client.post("/api/fulfill", json=body, headers=h).json()["done"] == [two]
    body["items"][0]["login"] = "79990000002"
    assert client.post("/api/replace", json=body, headers=h).json()["done"] == [two]
    with db.connect() as c:
        assert [a["name"] for a in db.list_accounts(c)] == [two]
