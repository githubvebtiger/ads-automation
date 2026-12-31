"""Тесты чистой логики бота — без python-telegram-bot и сети."""

import asyncio
import sqlite3

import pytest

from service import bot
from core import db
from service import worker


# --- _safe_reply: устойчивость к битой Markdown-разметке -----------------------

class _FakeMessage:
    """Заглушка message: первый вызов с parse_mode роняет parse-ошибку."""
    def __init__(self, fail_on_markdown=True):
        self.fail_on_markdown = fail_on_markdown
        self.calls = []

    async def reply_text(self, text, **kwargs):
        self.calls.append((text, kwargs))
        if self.fail_on_markdown and kwargs.get("parse_mode"):
            raise RuntimeError("Can't parse entities: can't find end of the entity")
        return "ok"


def test_safe_reply_falls_back_to_plain_on_parse_error():
    msg = _FakeMessage(fail_on_markdown=True)
    res = asyncio.run(bot._safe_reply(msg, "user_name _broken_", parse_mode="Markdown"))
    assert res == "ok"
    assert len(msg.calls) == 2                     # первый упал, второй — без разметки
    assert "parse_mode" not in msg.calls[1][1]     # повтор без Markdown


def test_safe_reply_no_retry_when_ok():
    msg = _FakeMessage(fail_on_markdown=False)
    res = asyncio.run(bot._safe_reply(msg, "ok text", parse_mode="Markdown"))
    assert res == "ok"
    assert len(msg.calls) == 1                      # сработало с первого раза


def test_safe_reply_reraises_unrelated_error():
    class _Boom:
        async def reply_text(self, text, **kwargs):
            raise RuntimeError("network down")
    with pytest.raises(RuntimeError, match="network down"):
        asyncio.run(bot._safe_reply(_Boom(), "x", parse_mode="Markdown"))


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

def test_parse_accounts_tab_format():
    text = "393270083106:b6P5q7\t:\t146.185.238.233:11223:y5PFSLZ6:QcSYZ3"
    accs = bot.parse_accounts(text)
    assert len(accs) == 1
    a = accs[0]
    assert a["name"] == "vk-393270083106"
    assert a["vk_login"] == "+393270083106"
    assert a["vk_password"] == "b6P5q7"
    assert a["proxy"] == "146.185.238.233:11223:y5PFSLZ6:QcSYZ3"
    assert a["action"] == "create"


def test_parse_accounts_space_and_plus_and_multiline():
    text = "+79990000000:pass1 1.2.3.4:11223:u:p\n66986180740:pass2 5.6.7.8:11223:u2:p2"
    accs = bot.parse_accounts(text)
    assert [a["name"] for a in accs] == ["vk-79990000000", "vk-66986180740"]
    assert accs[0]["vk_login"] == "+79990000000"      # + сохранён


def test_parse_accounts_skips_garbage_and_handles_no_proxy():
    text = "мусор без двоеточия\n79991112222:onlypass"
    accs = bot.parse_accounts(text)
    assert len(accs) == 1
    assert accs[0]["name"] == "vk-79991112222"
    assert accs[0]["proxy"] == ""                      # прокси нет — пусто


def test_parse_accounts_all_colon_format():
    # реальный формат пользователя: логин:пароль:ip:порт:proxy_user:proxy_pass
    text = "+17027619361:4lAR4XWFp07f6b6s:146.185.238.42:11223:P2hhoP482m:fLfNLd2rXU"
    accs = bot.parse_accounts(text)
    assert len(accs) == 1
    a = accs[0]
    assert a["name"] == "vk-17027619361"
    assert a["vk_login"] == "+17027619361"
    assert a["vk_password"] == "4lAR4XWFp07f6b6s"             # пароль чистый, без хвоста
    assert a["proxy"] == "146.185.238.42:11223:P2hhoP482m:fLfNLd2rXU"


def test_parse_accounts_all_colon_no_proxy_auth():
    # прокси без логина/пароля: логин:пароль:ip:порт
    accs = bot.parse_accounts("79990000000:pass:1.2.3.4:11223")
    assert accs[0]["vk_password"] == "pass"
    assert accs[0]["proxy"] == "1.2.3.4:11223"


def test_parse_accounts_sets_sheet():
    accs = bot.parse_accounts("79990000000:p 1.2.3.4:1:u:pw", sheet="bot:vasya")
    assert accs[0]["sheet"] == "bot:vasya"


def test_save_accounts_queues_create():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    db.init(c)
    accs = bot.parse_accounts("79990000000:p 1.2.3.4:1:u:pw", sheet="bot:v")
    n = bot.save_accounts(c, accs, now="T1")
    assert n == 1
    pend = db.pending_actions(c)
    assert len(pend) == 1 and pend[0]["action"] == "create"
    assert pend[0]["name"] == "vk-79990000000"
    c.close()


def test_role_of_priority():
    admins, issuers, users = {1}, {2}, {3}
    assert bot.role_of(1, admins, issuers, users) == "admin"
    assert bot.role_of(2, admins, issuers, users) == "issuer"
    assert bot.role_of(3, admins, issuers, users) == "user"
    assert bot.role_of(9, admins, issuers, users) is None
    # админ важнее, даже если он же в users
    assert bot.role_of(1, {1}, set(), {1}) == "admin"


def test_parse_request_names():
    # каждая строка — одно имя (может содержать пробелы); пустые и повторы убираем
    assert bot.parse_request_names(
        "1.1.1 Виктор Антонович\n1.1.2 Виктор Дмитриевич") == \
        ["1.1.1 Виктор Антонович", "1.1.2 Виктор Дмитриевич"]
    assert bot.parse_request_names("vk-1\n  vk-2  \n\nvk-1") == ["vk-1", "vk-2"]
    assert bot.parse_request_names("   ") == []


def test_parse_fulfillments():
    text = "vk-1 79990000000:newpass\nvk-2  +79991112222:pw2\nмусор"
    items = bot.parse_fulfillments(text)
    assert items == [
        {"name": "vk-1", "vk_login": "+79990000000", "vk_password": "newpass"},
        {"name": "vk-2", "vk_login": "+79991112222", "vk_password": "pw2"},
    ]


def test_parse_credential():
    assert bot.parse_credential("79990000000:newpass") == {
        "vk_login": "+79990000000", "vk_password": "newpass"}
    assert bot.parse_credential("  +7999:pw ") == {"vk_login": "+7999", "vk_password": "pw"}
    assert bot.parse_credential("user@mail.com:pw")["vk_login"] == "user@mail.com"
    assert bot.parse_credential("нет двоеточия") is None


def test_parse_fulfillments_keeps_email_login():
    items = bot.parse_fulfillments("vk-1 user@mail.com:pw")
    assert items[0]["vk_login"] == "user@mail.com"   # не телефон — '+' не добавляем


def test_parse_fulfillments_spaces_around_colon():
    # реальный формат пользователя: имя  логин  :  пароль
    text = ("vk-17027619361  +17027619361  :  4lAR4XWFp07f6b6s\n"
            "vk-66986180740 +66986180740 : Ie1iiDJ8")
    items = bot.parse_fulfillments(text)
    assert items == [
        {"name": "vk-17027619361", "vk_login": "+17027619361", "vk_password": "4lAR4XWFp07f6b6s"},
        {"name": "vk-66986180740", "vk_login": "+66986180740", "vk_password": "Ie1iiDJ8"},
    ]


def test_parse_credential_spaces_around_colon():
    assert bot.parse_credential("+7999 : pw") == {"vk_login": "+7999", "vk_password": "pw"}


def test_parse_fulfillments_name_with_spaces():
    # имя профиля с пробелами: имя = всё до логина, логин перед ':', пароль после
    items = bot.parse_fulfillments("1.1.1 Виктор Антонович 79990000000:newpass")
    assert items == [{"name": "1.1.1 Виктор Антонович",
                      "vk_login": "+79990000000", "vk_password": "newpass"}]
    assert bot.parse_credential("79990000000:pass") == {
        "vk_login": "+79990000000", "vk_password": "pass"}


def test_status_label():
    assert bot.status_label("logged_in") == "✅ готов"
    assert bot.status_label("captcha") == "🧩 капча"
    assert bot.status_label("error: RuntimeError: x") == "⚠️ ошибка"
    assert bot.status_label(None) == "—"
    assert bot.status_label("weird") == "weird"          # неизвестный — как есть


def test_my_requests_text():
    assert "нет заявок" in bot.my_requests_text([])
    txt = bot.my_requests_text([
        {"name": "vk-1", "status": "logged_in"},
        {"name": "vk-2", "status": "captcha"},
    ])
    assert "vk-1 — ✅ готов" in txt
    assert "vk-2 — 🧩 капча" in txt


def test_summarize_by_employee():
    accs = [
        {"sheet": "bot:ivan", "status": "logged_in"},
        {"sheet": "bot:ivan", "status": "failed"},
        {"sheet": "bot:ivan", "status": "requested"},
        {"sheet": "bot:anna", "status": "logged_in"},
        {"sheet": "bot:anna", "status": "deleted"},      # удалённые не считаем
    ]
    txt = bot.summarize_by_employee(accs)
    assert "bot:ivan: ✅1 / ⏳1 / ⚠️1" in txt
    assert "bot:anna: ✅1 / ⏳0 / ⚠️0" in txt
    assert "Итого: ✅2 / ⏳1 / ⚠️1" in txt


def test_welcome_text_covers_all_roles():
    # /start показывает онбординг по роли (включая «нет доступа» = None)
    for r in ("admin", "issuer", "user", None):
        assert r in bot.WELCOME_TEXT and bot.WELCOME_TEXT[r].strip()


def test_needs_2fa_counts_as_problem():
    # needs_2fa/captcha ждут ручного действия — в сводке это «проблема», не «ждёт»
    assert bot._status_class("needs_2fa") == "problem"
    assert bot._status_class("captcha") == "problem"


def test_read_log_tail(monkeypatch, tmp_path):
    f = tmp_path / "bot.log"
    f.write_text("l1\nl2\nl3\nl4\n", encoding="utf-8")
    monkeypatch.setattr(bot, "LOG_FILE", f)
    assert bot._read_log_tail(2) == ["l3", "l4"]


def test_read_log_tail_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(bot, "LOG_FILE", tmp_path / "nope.log")
    assert bot._read_log_tail(5) is None


def test_parse_role_lines():
    text = "111 admin\n222 issuer, 333 user\n444 off\nмусор\n555 boss"
    assert bot.parse_role_lines(text) == [
        ("111", "admin"), ("222", "issuer"), ("333", "user"), ("444", "off")]
    # '555 boss' — невалидная роль, пропущена; subject теперь строка


def test_parse_role_lines_usernames():
    text = "@Ivan admin\npetrov_99 issuer\n@bob off\n@x user"  # @x — слишком короткий
    assert bot.parse_role_lines(text) == [
        ("ivan", "admin"), ("petrov_99", "issuer"), ("bob", "off")]


def test_parse_role_lines_rejects_all_digit_username():
    # «@12345» не username (юзернеймы не бывают числовыми) → трактуется как chat_id 12345
    assert bot.parse_role_lines("@12345 admin") == [("12345", "admin")]
    assert bot._looks_like_subject("@12abc") is False   # username не начинается с цифры


def test_parse_role_lines_reserved_word_needs_at():
    # bare-слово роли субъектом не считаем (страховка от «admin admin»)
    assert bot.parse_role_lines("admin admin") == []
    assert bot.parse_role_lines("off off") == []
    # с явным @ — это уже username-субъект
    assert bot.parse_role_lines("@admin admin") == [("admin", "admin")]


def test_norm_subject():
    assert bot._norm_subject("@Ivan") == "ivan"
    assert bot._norm_subject("  123 ") == "123"
    assert bot._norm_subject("BoB_99") == "bob_99"


def test_db_roles_merge(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    monkeypatch.delenv("TELEGRAM_ADMINS", raising=False)
    monkeypatch.delenv("TELEGRAM_ISSUERS", raising=False)
    monkeypatch.delenv("TELEGRAM_USERS", raising=False)
    monkeypatch.setattr(bot, "ADMINS_FILE", tmp_path / "noadm.txt")
    monkeypatch.setattr(bot, "ISSUERS_FILE", tmp_path / "noiss.txt")
    monkeypatch.setattr(bot, "USERS_FILE", tmp_path / "nousr.txt")
    with db.connect() as c:
        db.set_role(c, "111", "admin")
        db.set_role(c, "222", "user")
    assert bot._role(111) == "admin"        # роль из БД подхватывается
    assert bot._role(222) == "user"
    assert bot._role(999) is None
    with db.connect() as c:
        db.remove_role(c, "111")
    assert bot._role(111) is None           # доступ снят


@pytest.fixture
def _empty_roles(monkeypatch, tmp_path):
    """Чистая БД + без файлов/env ролей — для тестов выдачи доступа."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    for env in ("TELEGRAM_ADMINS", "TELEGRAM_ISSUERS", "TELEGRAM_USERS"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setattr(bot, "ADMINS_FILE", tmp_path / "noadm.txt")
    monkeypatch.setattr(bot, "ISSUERS_FILE", tmp_path / "noiss.txt")
    monkeypatch.setattr(bot, "USERS_FILE", tmp_path / "nousr.txt")


def test_role_by_username(_empty_roles):
    with db.connect() as c:
        db.set_role(c, "ivan", "issuer")        # доступ по @username
    assert bot._role(777, "Ivan") == "issuer"   # регистр не важен
    assert bot._role(777, "@ivan") == "issuer"
    assert bot._role(777, "other") is None      # чужой username — нет доступа
    assert bot._role(777, None) is None         # без username не совпадёт


def test_contact_resolves_username_for_notifications(_empty_roles):
    with db.connect() as c:
        db.set_role(c, "ivan", "issuer")
    bot._remember_contact(777, "Ivan")          # человек написал боту → знаем chat_id
    assert 777 in bot._db_role_ids("issuer")    # теперь дойдут уведомления
    assert 777 in bot._staff_ids()
    # идемпотентность: повтор не плодит дублей и не падает
    bot._remember_contact(777, "ivan")
    assert bot._db_role_ids("issuer") == {777}


def test_username_takeover_blocked(_empty_roles):
    with db.connect() as c:
        db.set_role(c, "ivan", "issuer")
    bot._remember_contact(100, "ivan")          # легитимный ivan привязан к 100
    assert bot._role(100, "ivan") == "issuer"
    # злоумышленник 200 захватил освобождённый @ivan
    assert bot._role(200, "ivan") is None       # привязка != 200 → доступа нет
    bot._remember_contact(200, "ivan")          # и привязку не перетянуть
    with db.connect() as c:
        assert db.get_contact_chat_id(c, "ivan") == "100"


def test_staff_ids_skip_username_only(_empty_roles):
    with db.connect() as c:
        db.set_role(c, "ivan", "issuer")        # только username, chat_id неизвестен
    assert bot._staff_ids() == set()            # некому слать, пока не написал боту


def test_revoke_by_username_fully_removes_access(_empty_roles):
    with db.connect() as c:
        db.set_role(c, "ivan", "issuer")
    bot._remember_contact(777, "ivan")          # контакт известен
    assert bot._role(777, "ivan") == "issuer"
    bot._apply_role_changes([("ivan", "off")], owners=set())
    assert bot._role(777, "ivan") is None        # доступ полностью отозван
    assert bot._staff_ids() == set()             # и из рассылки тоже убран


def test_revoke_removes_both_identities(_empty_roles):
    # человек выдан ДВАЖДЫ: по username и по chat_id; off по любому снимает оба
    with db.connect() as c:
        db.set_role(c, "ivan", "issuer")
        db.set_role(c, "777", "issuer")
    bot._remember_contact(777, "ivan")
    bot._apply_role_changes([("ivan", "off")], owners=set())   # снимаем по username
    assert bot._role(777, "other_handle") is None              # chat_id-строка тоже убрана
    assert bot._role(777, "ivan") is None


def test_owner_cannot_be_demoted_or_removed(_empty_roles, monkeypatch):
    monkeypatch.setattr(bot, "admin_ids", lambda env_value=None: {5332761435})
    owners = {str(o) for o in bot.owner_ids()}
    # попытка понизить владельца до user и снять его
    applied, protected = bot._apply_role_changes(
        [("5332761435", "user"), ("5332761435", "off")], owners)
    assert applied == []                          # ничего не применилось
    assert len(protected) == 2                    # обе попытки заблокированы
    assert bot._role(5332761435) == "admin"       # владелец остался админом
    with db.connect() as c:                        # и в БД нет мусорной строки про него
        assert db.list_roles(c) == []


def test_apply_role_changes_sets_role(_empty_roles):
    applied, protected = bot._apply_role_changes([("ivan", "issuer")], owners=set())
    assert applied == ["@ivan: issuer"]
    assert protected == []
    assert bot._role(0, "ivan") == "issuer"


def test_sweep_started_profiles_only_managed(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    with db.connect() as c:
        db.upsert_account(c, {"name": "vk-1"}, now="T1")     # управляемый
    from core import undetectable
    monkeypatch.setattr(undetectable, "started_profiles", lambda: [
        {"id": "P1", "name": "vk-1", "status": "Started"},    # наш — гасим
        {"id": "P2", "name": "manual-window", "status": "Started"},  # чужой — не трогаем
    ])
    stopped_ids = []
    monkeypatch.setattr(undetectable, "stop_profile", lambda pid: stopped_ids.append(pid))
    stopped = bot._sweep_started_profiles()
    assert stopped == ["vk-1"]            # остановлен только управляемый
    assert stopped_ids == ["P1"]          # чужое окно не закрыто


def test_sweep_closes_windows_the_antik_lost(monkeypatch, tmp_path):
    import time
    from core import undetectable
    from profiles import manual_hold, profile_slots
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(manual_hold, "held", lambda: {"1.1.2 Б": "2099"})
    with db.connect() as c:
        for n in ("1.1.1 А", "1.1.2 Б", "1.1.3 В"):
            db.upsert_account(c, {"name": n})

    def down():
        raise undetectable.UndetectableTransportError("лежит")
    now, closed = time.time(), []
    monkeypatch.setattr(undetectable, "started_profiles", down)
    monkeypatch.setattr(undetectable, "open_browsers", lambda: [
        {"id": "a", "name": "1.1.1 А", "at": now}, {"id": "b", "name": "1.1.2 Б", "at": now},
        {"id": "c", "name": "1.1.3 В", "at": now}, {"id": "t1", "name": "tg", "at": now},
        {"id": "t2", "name": "tg2", "at": now - 5000}])
    monkeypatch.setattr(undetectable, "close_browser", lambda pid: closed.append(pid) or True)
    monkeypatch.setattr(undetectable, "release_lock", lambda pid: down())
    place = profile_slots.Slots(profile_slots.WORK).take(who="1.1.3 В")      # с ним работают
    assert bot._sweep_started_profiles() == ["1.1.1 А", "tg2"] and closed == ["a", "t2"]
    place.release()


def test_single_instance_lock(monkeypatch):
    monkeypatch.setenv("VK_BOT_LOCK_PORT", "50573")
    bot._LOCK_SOCKET = None
    try:
        assert bot.acquire_single_instance_lock() is True     # первый — взял
        first = bot._LOCK_SOCKET
        assert bot.acquire_single_instance_lock() is False    # второй — занято
    finally:
        if bot._LOCK_SOCKET:
            bot._LOCK_SOCKET.close()
        bot._LOCK_SOCKET = None


def test_log_redaction_scrubs_secrets():
    import logging
    f = bot._RedactFilter()

    def red(msg):
        rec = logging.LogRecord("x", logging.INFO, "f", 1, msg, (), None)
        f.filter(rec)
        return rec.getMessage()

    out = red("логин через 1.2.3.4:8000:user:secretpw готово")
    assert "user:secretpw" not in out and "1.2.3.4:8000" in out      # креды убраны, host оставлен
    assert "***" in red("proxy http://u:p@host done")
    assert red("{'name': 'vk-1', 'vk_password': 'hunter2'}").find("hunter2") == -1


def test_db_roles_cached(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(bot, "ROLES_CACHE_TTL", 100)   # включаем кэш (autouse его гасит)
    bot._ROLES_CACHE["data"] = None
    calls = []
    real = db.list_roles
    monkeypatch.setattr(db, "list_roles", lambda c: (calls.append(1), real(c))[1])
    bot._db_roles()
    bot._db_roles()
    assert len(calls) == 1                              # второй вызов — из кэша
    bot._roles_cache_clear()
    bot._db_roles()
    assert len(calls) == 2                              # после сброса — снова из БД


def test_parse_subjects():
    # роль выбрана кнопкой — в тексте только @username/chat_id, без слова роли
    assert bot.parse_subjects("@Ivan, @petr_99  12345") == ["ivan", "petr_99", "12345"]
    assert bot.parse_subjects("@ivan @ivan") == ["ivan"]          # дубли убраны
    assert bot.parse_subjects("   ") == []                         # мусор → пусто


def test_roles_view_has_add_and_remove_buttons(_empty_roles):
    pytest.importorskip("telegram")   # _roles_view строит инлайн-клавиатуру PTB
    with db.connect() as c:
        db.set_role(c, "ivan", "issuer")
    text, kb = bot._roles_view()
    flat = [b for row in kb.inline_keyboard for b in row]
    cbs = [b.callback_data for b in flat]
    assert "roleadd:admin" in cbs and "roleadd:issuer" in cbs and "roleadd:user" in cbs
    assert "roledel:ivan" in cbs                                   # кнопка удаления существующего
    assert "@ivan" in text


def test_roles_overview_shows_usernames(_empty_roles):
    with db.connect() as c:
        db.set_role(c, "ivan", "issuer")
        db.set_role(c, "12345", "user")
    text = bot._roles_overview()
    assert "@ivan" in text
    assert "12345" in text


def test_cancel_request():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    db.init(c)
    db.request_replacement(c, "vk-1", requested_by="ivan", requested_chat="555", now="T1")
    assert [r["name"] for r in db.pending_requests(c)] == ["vk-1"]
    assert db.cancel_request(c, "vk-1") == 1          # отменили
    assert db.pending_requests(c) == []               # из заявок ушла
    assert db.get_account(c, "vk-1")["status"] == "cancelled"
    assert db.get_account(c, "vk-1") is not None      # аккаунт остался
    assert db.cancel_request(c, "vk-1") == 0          # повторно — нечего отменять
    c.close()


def test_accounts_for_requester():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    db.init(c)
    db.request_replacement(c, "vk-1", requested_by="ivan", requested_chat="555", now="T1")
    db.request_replacement(c, "vk-2", requested_by="anna", requested_chat="777", now="T1")
    mine = db.accounts_for_requester(c, "555")
    assert [a["name"] for a in mine] == ["vk-1"]
    c.close()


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
    assert "✅ готов: 2" in text                      # logged_in → ярлык
    assert "skipped_not_found: 1" in text            # неизвестный статус — как есть
    assert "—: 1" in text                           # пустой статус


# --- ссылка-автологин на сайт --------------------------------------------------

def test_web_login_link_round_trips(monkeypatch):
    from panel import webauth
    monkeypatch.setattr(bot, "WEBAPP_URL", "https://app.example.com")
    monkeypatch.setattr(bot, "load_token", lambda: "123:TOK")
    monkeypatch.delenv("VK_WEBAPP_SECRET", raising=False)
    link = bot._web_login_link(555, "boss")
    assert link.startswith("https://app.example.com/auth/tg?s=")
    from urllib.parse import urlsplit, parse_qs
    tok = parse_qs(urlsplit(link).query)["s"][0]
    data = webauth.read_session(tok, webauth.session_secret("123:TOK"))
    assert data["chat_id"] == 555 and data["username"] == "boss"


def test_web_login_link_none_without_url(monkeypatch):
    monkeypatch.setattr(bot, "WEBAPP_URL", "")
    assert bot._web_login_link(555, "x") is None


def test_web_login_link_takes_another_host(monkeypatch):
    """Тестовая копия — тот же токен, другой домен: подпись общая, значит ссылка
    подходит обеим копиям, и подменять надо только адрес."""
    from panel import webauth
    monkeypatch.setattr(bot, "WEBAPP_URL", "https://app.example.com")
    monkeypatch.setattr(bot, "load_token", lambda: "123:TOK")
    monkeypatch.delenv("VK_WEBAPP_SECRET", raising=False)
    link = bot._web_login_link(555, "boss", "https://test.example.com")
    assert link.startswith("https://test.example.com/auth/tg?s=")
    from urllib.parse import urlsplit, parse_qs
    tok = parse_qs(urlsplit(link).query)["s"][0]
    assert webauth.read_session(tok, webauth.session_secret("123:TOK"))["chat_id"] == 555


def test_web_login_link_ignores_path_of_the_base(monkeypatch):
    """Адрес могли задать с путём — берём только схему и хост, иначе получится
    https://test.example.com/panel/auth/tg и 404."""
    monkeypatch.setattr(bot, "load_token", lambda: "123:TOK")
    monkeypatch.delenv("VK_WEBAPP_SECRET", raising=False)
    link = bot._web_login_link(555, "boss", "https://test.example.com/panel/")
    assert link.startswith("https://test.example.com/auth/tg?s=")


def test_test_site_link_absent_when_not_configured(monkeypatch):
    monkeypatch.setattr(bot, "WEBAPP_URL", "")
    monkeypatch.setattr(bot, "TEST_WEBAPP_URL", "")
    assert bot._web_login_link(555, "x", bot.TEST_WEBAPP_URL) is None


# --- /testsite: вход в тестовую копию ------------------------------------------

class _FakeUpdate:
    """Минимальный update: команде нужны chat_id, пользователь и reply_text."""
    def __init__(self, chat_id=555, username="boss"):
        self.message = _FakeMessage()
        self.effective_chat = type("C", (), {"id": chat_id})()
        self.effective_user = type("U", (), {"username": username,
                                             "full_name": "Босс"})()


def _run_testsite(monkeypatch, test_url, role="admin"):
    monkeypatch.setattr(bot, "TEST_WEBAPP_URL", test_url)
    monkeypatch.setattr(bot, "WEBAPP_URL", "https://app.example.com")
    monkeypatch.setattr(bot, "load_token", lambda: "123:TOK")
    monkeypatch.setattr(bot, "_remember_contact", lambda *a, **k: None)
    monkeypatch.setattr(bot, "_role", lambda *a, **k: role)
    monkeypatch.setattr(bot, "_menu_markup", lambda r: None)
    monkeypatch.delenv("VK_WEBAPP_SECRET", raising=False)
    upd = _FakeUpdate()
    asyncio.run(bot.cmd_testsite(upd, None))
    return upd.message.calls[-1]


def test_testsite_gives_a_button_to_the_test_host(monkeypatch):
    pytest.importorskip("telegram")      # кнопку строит python-telegram-bot
    text, kwargs = _run_testsite(monkeypatch, "https://test.example.com")
    url = kwargs["reply_markup"].inline_keyboard[0][0].url
    assert url.startswith("https://test.example.com/auth/tg?s=")
    assert "НЕ попадут" in text          # предупреждение про отдельную базу — обязательно


def test_testsite_says_so_when_not_configured(monkeypatch):
    text, kwargs = _run_testsite(monkeypatch, "")
    assert "не настроена" in text.lower()
    assert kwargs.get("reply_markup") is None    # кнопки нет — вести некуда


def test_testsite_refuses_without_role(monkeypatch):
    text, _ = _run_testsite(monkeypatch, "https://test.example.com", role=None)
    assert "Доступ не настроен" in text


def _menu_texts(markup):
    """Подписи всех кнопок меню одним списком."""
    return [b.text for row in markup.keyboard for b in row]


def test_menu_shows_test_copy_button_when_configured(monkeypatch):
    pytest.importorskip("telegram")
    monkeypatch.setattr(bot, "WEBAPP_URL", "https://app.example.com")
    monkeypatch.setattr(bot, "TEST_WEBAPP_URL", "https://test.example.com")
    for role in ("admin", "issuer", "user"):
        texts = _menu_texts(bot._menu_markup(role))
        assert "🧪 Тестовая копия" in texts, role
        assert texts[-1] == "🧪 Тестовая копия", "кнопка внизу, чтобы не путать с боевыми"


def test_menu_has_no_test_button_without_url(monkeypatch):
    """Убрали переменную — кнопка исчезла. Так тестовую копию и выключают."""
    pytest.importorskip("telegram")
    monkeypatch.setattr(bot, "WEBAPP_URL", "https://app.example.com")
    monkeypatch.setattr(bot, "TEST_WEBAPP_URL", "")
    assert "🧪 Тестовая копия" not in _menu_texts(bot._menu_markup("admin"))


def test_menu_has_no_embedded_app_buttons(monkeypatch):
    """Встроенного приложения (Mini App) в меню быть не должно.

    Оно открывало сайт внутри Telegram, и когда подпись входа не доезжала, человек
    попадал на заглушку «войдите через бота» — то есть обратно в бота, по кругу.
    Вход остался один: ссылка-автологин, она несёт подпись в адресе."""
    pytest.importorskip("telegram")
    monkeypatch.setattr(bot, "WEBAPP_URL", "https://app.example.com")
    monkeypatch.setattr(bot, "TEST_WEBAPP_URL", "https://test.example.com")
    for role in ("admin", "issuer", "user"):
        buttons = [b for row in bot._menu_markup(role).keyboard for b in row]
        assert all(getattr(b, "web_app", None) is None for b in buttons), role


def test_test_button_leads_to_the_command(monkeypatch):
    """Кнопка — обычный текст: её нажатие обрабатывается как /testsite."""
    pytest.importorskip("telegram")
    monkeypatch.setattr(bot, "WEBAPP_URL", "https://app.example.com")
    monkeypatch.setattr(bot, "TEST_WEBAPP_URL", "https://test.example.com")
    assert bot._menu_markup("admin").keyboard[-1][0].text == bot.BTN_TESTSITE


def test_test_button_absent_without_role(monkeypatch):
    pytest.importorskip("telegram")
    monkeypatch.setattr(bot, "TEST_WEBAPP_URL", "https://test.example.com")
    assert "🧪 Тестовая копия" not in _menu_texts(bot._menu_markup(None))


def test_pressing_the_test_button_runs_the_command(monkeypatch):
    """Кнопка бесполезна, если нажатие никуда не ведёт — проверяем маршрут."""
    pytest.importorskip("telegram")
    called = []
    monkeypatch.setattr(bot, "_remember_contact", lambda *a, **k: None)
    monkeypatch.setattr(bot, "_role", lambda *a, **k: "admin")

    async def fake_cmd(update, context):
        called.append(True)

    monkeypatch.setattr(bot, "cmd_testsite", fake_cmd)
    upd = _FakeUpdate()
    upd.message.text = bot.BTN_TESTSITE
    ctx = type("C", (), {"user_data": {}})()
    asyncio.run(bot.on_text(upd, ctx))
    assert called == [True]


def test_exhausted_status_is_a_problem_not_a_wait():
    """Иначе аккаунт с кончившимися попытками остаётся в «ждёт» и не получает
    кнопку «Повтор» в панели (она даёт её только проблемным)."""
    assert bot._status_class(worker.EXHAUSTED_STATUS) == "problem"
    assert bot.status_label(worker.EXHAUSTED_STATUS) != worker.EXHAUSTED_STATUS


def test_job_login_respects_window_and_pace(monkeypatch, tmp_path):
    """Джоб тикает часто, а входит только когда пускает расписание: вне окна — нет,
    в окне — не чаще interval_sec. Пустая очередь темп не сдвигает."""
    import types
    from datetime import datetime as _dt, timezone as _tz
    from vk import login_schedule

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "bot.db")
    clock = {"mono": 1000.0, "now": _dt(2026, 9, 27, 12, 0, tzinfo=_tz.utc)}   # 15:00 МСК
    monkeypatch.setattr(bot, "time", types.SimpleNamespace(monotonic=lambda: clock["mono"]))
    monkeypatch.setattr(bot, "datetime", types.SimpleNamespace(now=lambda tz=None: clock["now"]))
    monkeypatch.setattr(bot, "_login_last_start", None)
    monkeypatch.setattr(bot, "_login_window_was_open", None)
    queue = {"items": [{"name": "a", "result": "logged_in", "seconds": 1.0}]}
    calls = []

    def fake_batch(conn, login_fn, concurrency, slots=None):
        calls.append(clock["mono"])
        return list(queue["items"])
    monkeypatch.setattr(worker, "login_batch", fake_batch)
    ctx = types.SimpleNamespace()
    tick = lambda: asyncio.run(bot._job_login(ctx))

    with db.connect() as c:
        login_schedule.save(c, {"interval_sec": 90, "window_on": True,
                                "window_from": "01:00", "window_to": "07:00"})
    tick()
    assert calls == []                                   # 15:00 МСК — окно закрыто

    with db.connect() as c:                              # окно выключили из панели
        login_schedule.save(c, {"interval_sec": 90, "window_on": False,
                                "window_from": "01:00", "window_to": "07:00"})
    tick()
    assert calls == [1000.0]                             # вход пошёл сразу, без рестарта
    clock["mono"] = 1060.0; tick()
    assert calls == [1000.0]                             # 60 с < 90 — ждём
    clock["mono"] = 1090.0; queue["items"] = []; tick()
    assert calls == [1000.0, 1090.0]                     # пора, но очередь пуста
    clock["mono"] = 1095.0; queue["items"] = [{"name": "b", "result": "logged_in",
                                               "seconds": 1.0}]; tick()
    assert calls == [1000.0, 1090.0, 1095.0]             # пустой тик темп не сдвинул
    clock["mono"] = 1185.0; queue["items"] = queue["items"] * 2; tick()
    clock["mono"] = 1275.0; tick()
    assert calls[-1] == 1185.0                           # вошли двое — пауза двойная
    clock["mono"] = 1365.0; tick()
    assert calls[-1] == 1365.0


def test_password_locked_is_a_problem():
    """Иначе аккаунт с лимитом по паролю не попадёт в «Проблемы» и не получит
    кнопку «Повтор»/подсказку про куки."""
    assert bot._status_class("password_locked") == "problem"
    assert bot.status_label("password_locked") != "password_locked"


def test_auth_forbidden_is_a_problem():
    assert bot._status_class("auth_forbidden") == "problem"
    assert bot.status_label("auth_forbidden") != "auth_forbidden"


# --- сверка осколков (профиль удалён в антике, строка в БД осталась) ------------

def _mk_acc(c, name, pid):
    db.upsert_account(c, {"name": name, "vk_login": "+" + name, "vk_password": "p",
                          "proxy": "", "action": "", "sheet": "s"})
    c.execute("UPDATE accounts SET profile_id=? WHERE name=?", (pid, name))


def test_orphan_scan_flags_new_then_dedups(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    from core import undetectable
    with db.connect() as c:
        for i in range(8):
            _mk_acc(c, f"live{i}", f"p{i}")
        _mk_acc(c, "gone", "p-missing")
        c.commit()
    live = [{"id": f"p{i}", "name": f"live{i}"} for i in range(8)]
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: live)
    orphans, new = bot._orphan_scan()
    assert orphans == {"gone"} and new == {"gone"}
    orphans2, new2 = bot._orphan_scan()                 # второй прогон — уже не "новый"
    assert orphans2 == {"gone"} and new2 == set()


def test_orphan_scan_skips_suspiciously_small_list(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    from core import undetectable
    with db.connect() as c:
        for i in range(4):
            _mk_acc(c, f"a{i}", f"p{i}")
        c.commit()
    # /list вернул один профиль из четырёх → 3 "осколка" (75%) — подозрительно, пропускаем
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [{"id": "p0", "name": "a0"}])
    assert bot._orphan_scan() is None


def test_orphan_scan_none_when_list_empty(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    from core import undetectable
    with db.connect() as c:
        _mk_acc(c, "x", "p1")
        c.commit()
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [])
    assert bot._orphan_scan() is None


# --- один логин — один аккаунт -------------------------------------------------

def test_save_accounts_skips_login_of_another_account():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    db.init(c)
    db.queue_replacement(c, "1.1.1 A", "+79990000000", "p", now="T0")
    accs = bot.parse_accounts("79990000000:p\n79991112222:p", sheet="bot:v")
    skipped = []
    n = bot.save_accounts(c, accs, now="T1", skipped=skipped)
    assert n == 1                                              # второй аккаунт сохранён
    assert skipped == [("vk-79990000000", ["1.1.1 A"])]        # первый — логин уже занят
    assert db.get_account(c, "vk-79990000000") is None
    c.close()


class _AntikFake:
    """Снимок антика для тестов: доступен, осколки — перечисленные имена."""
    ok = True
    profiles = []
    def __init__(self, *gone):
        self.gone = set(gone)
    def is_orphan(self, row):
        return row["name"] in self.gone


def _antik_ok(monkeypatch, *gone):
    monkeypatch.setattr(bot.worker, "antik_snapshot", lambda timeout=None: _AntikFake(*gone))


def test_dup_scan_reports_new_duplicates_once(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    _antik_ok(monkeypatch)
    with db.connect() as c:
        _mk_acc(c, "1.1.1 A", "p1")
        _mk_acc(c, "1.7.1 B", "p2")
        c.execute("UPDATE accounts SET vk_login='+5519' WHERE name IN ('1.1.1 A','1.7.1 B')")
        c.commit()
    dups, new = bot._dup_scan()
    assert dups == {"5519": ["1.1.1 A", "1.7.1 B"]} and new == dups
    dups2, new2 = bot._dup_scan()                              # второй прогон — уже не «новый»
    assert dups2 == dups and new2 == {}


def test_dup_scan_alerts_when_third_account_joins_known_duplicate(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    _antik_ok(monkeypatch)
    with db.connect() as c:
        for n in ("A", "B", "C"):
            _mk_acc(c, n, "p-" + n)
        c.execute("UPDATE accounts SET vk_login='+5519' WHERE name IN ('A','B')")
        c.commit()
    bot._dup_scan()                                            # A+B уже известны
    with db.connect() as c:
        c.execute("UPDATE accounts SET vk_login='+5519' WHERE name='C'")
        c.commit()
    _, new = bot._dup_scan()
    assert new == {"5519": ["A", "B", "C"]}                    # состав поменялся — пингуем


def test_cap_list_limits_long_lists():
    assert bot._cap_list(["a", "b"], limit=5) == "a; b"
    assert bot._cap_list([str(i) for i in range(20)], limit=3) == "0; 1; 2 … и ещё 17"


def test_dup_scan_does_not_alert_when_duplicate_shrinks(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    _antik_ok(monkeypatch)
    with db.connect() as c:
        for n in ("A", "B", "C"):
            _mk_acc(c, n, "p-" + n)
        c.execute("UPDATE accounts SET vk_login='+5519'")
        c.commit()
    bot._dup_scan()                                            # A+B+C известны
    with db.connect() as c:
        c.execute("UPDATE accounts SET vk_login='+7777' WHERE name='C'")   # одну копию убрали
        c.commit()
    dups, new = bot._dup_scan()
    assert dups == {"5519": ["A", "B"]} and new == {}          # стало лучше — не пингуем


def test_cap_list_custom_separator():
    assert bot._cap_list(["a", "b", "c"], 2, ", ") == "a, b … и ещё 1"


def test_dup_scan_ignores_orphans(monkeypatch, tmp_path):
    """Осколок (профиль удалён в антике) в дубли не входит — без ложного пинга."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    with db.connect() as c:
        _mk_acc(c, "1.3.1 B", "p1")
        _mk_acc(c, "1.7.1 A", "p2")
        c.execute("UPDATE accounts SET vk_login='+5519' WHERE name IN ('1.3.1 B','1.7.1 A')")
        c.commit()
    _antik_ok(monkeypatch, "1.7.1 A")
    dups, new = bot._dup_scan()
    assert dups == {} and new == {}


def test_dup_scan_skipped_when_antik_unreachable(monkeypatch, tmp_path):
    """Без антика не отличить осколок от живого — прогон пропускается, без ложного пинга."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    class _Down:
        ok = False
        profiles = None
        def is_orphan(self, row):
            return False
    monkeypatch.setattr(bot.worker, "antik_snapshot", lambda timeout=None: _Down())
    assert bot._dup_scan() is None



def test_vk_blocked_is_a_problem_status():
    assert bot._status_class("vk_blocked") == "problem"
    assert "заблокирована" in bot.status_label("vk_blocked")



def test_orphan_scan_threshold_ignores_deleted_rows(monkeypatch, tmp_path):
    """Доля «подозрительно много» — от живых строк с профилем: пачка удалённых строк не
    должна разбавлять защиту от неполного /list."""
    from core import undetectable
    db_path = tmp_path / "t.db"
    monkeypatch.setattr(db, "DB_PATH", db_path, raising=False)
    with db.connect() as c:
        for i in range(60):
            db.upsert_account(c, {"name": f"del{i}", "vk_login": f"+1{i}", "vk_password": "p",
                                  "proxy": "", "action": "", "sheet": "s"}, now="T1")
            c.execute("UPDATE accounts SET status='deleted', profile_id=? WHERE name=?",
                      (f"d{i}", f"del{i}"))
        for i in range(40):
            db.upsert_account(c, {"name": f"live{i}", "vk_login": f"+2{i}", "vk_password": "p",
                                  "proxy": "", "action": "", "sheet": "s"}, now="T1")
            c.execute("UPDATE accounts SET profile_id=? WHERE name=?", (f"p{i}", f"live{i}"))
    # /list неполный: из 40 живых профилей вернулись только 20
    monkeypatch.setattr(undetectable, "list_profiles",
                        lambda **k: [{"id": f"p{i}", "name": f"live{i}"} for i in range(20)])
    assert bot._orphan_scan() is None              # 20 из 40 живых — подозрительно, не метим



def test_disk_alert_after_cleanup_not_more_than_twice_a_day(monkeypatch, tmp_path):
    """Мало места и уборка не помогла — пинг админам; повторно — не чаще раза в 12 ч."""
    from core import housekeeping
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db", raising=False)
    monkeypatch.setattr(housekeeping, "free_gb", lambda path: 3.0)
    monkeypatch.setattr(housekeeping, "prune_logs", lambda *a, **k: (0, 0))   # не трогаем настоящие logs/
    runs, sent = [], []

    async def fake_housekeep(context, reason):
        runs.append(reason)
        return {}

    async def fake_notify(context, ids, text):
        sent.append(text)
    monkeypatch.setattr(bot, "_housekeep", fake_housekeep)
    monkeypatch.setattr(bot, "_notify", fake_notify)
    monkeypatch.setattr(bot, "_admin_all", lambda: {1})
    monkeypatch.setitem(bot._DISK_STATE, "alert_at", 0.0)
    monkeypatch.setitem(bot._DISK_STATE, "housekeep_at", 0.0)
    asyncio.run(bot._job_disk(None))
    asyncio.run(bot._job_disk(None))
    assert runs == ["мало места", "мало места"]          # фейк не отмечает время уборки
    assert len(sent) == 1 and "3.0 ГБ" in sent[0]        # пинг — один


def test_disk_alert_survives_broken_database(monkeypatch, tmp_path):
    """Диск полон, база не пишет — пинг всё равно не чаще раза в 12 ч (память)."""
    from core import housekeeping
    monkeypatch.setattr(housekeeping, "free_gb", lambda path: 0.5)
    monkeypatch.setattr(housekeeping, "prune_logs", lambda *a, **k: (0, 0))
    monkeypatch.setitem(bot._DISK_STATE, "alert_at", 0.0)
    monkeypatch.setitem(bot._DISK_STATE, "housekeep_at", 10 ** 12)   # уборку не запускаем
    sent = []

    async def fake_notify(context, ids, text):
        sent.append(text)

    def broken():
        raise RuntimeError("database or disk is full")
    monkeypatch.setattr(bot, "_notify", fake_notify)
    monkeypatch.setattr(bot, "_admin_all", lambda: {1})
    monkeypatch.setattr(db, "connect", lambda *a, **k: broken())
    asyncio.run(bot._job_disk(None))
    asyncio.run(bot._job_disk(None))
    assert len(sent) == 1


def test_disk_ok_does_nothing(monkeypatch):
    from core import housekeeping
    monkeypatch.setattr(housekeeping, "free_gb", lambda path: 70.0)
    called = []

    async def fake_housekeep(context, reason):
        called.append(reason)
    monkeypatch.setattr(bot, "_housekeep", fake_housekeep)
    asyncio.run(bot._job_disk(None))
    assert called == []


def test_request_reason_is_typed_right_after_the_names(monkeypatch, tmp_path):
    """Готовых причин в боте нет: после имён сразу ждём текст; «Отмена» ожидание снимает."""
    import asyncio
    import types
    monkeypatch.setattr(bot.db, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(bot, "_role", lambda *a: "user")
    monkeypatch.setattr(bot, "_unknown_profiles", lambda names: set())
    monkeypatch.setattr(bot, "_staff_ids", lambda: [])

    async def nothing(*a, **k):
        return None
    monkeypatch.setattr(bot, "_notify", nothing)
    monkeypatch.setattr(bot, "_sync_tickets", nothing)
    sent = []

    async def reply(text, **kw):
        sent.append((text, kw.get("reply_markup")))
    who = types.SimpleNamespace(id=5, username="ivan", full_name="Иван")
    ctx = types.SimpleNamespace(user_data={"awaiting": "request"}, bot=None)

    def say(text):
        msg = types.SimpleNamespace(text=text, reply_text=reply)
        asyncio.run(bot.on_text(types.SimpleNamespace(
            message=msg, effective_chat=types.SimpleNamespace(id=5), effective_user=who), ctx))
    say("1.1.1 Иван")
    text, kb = sent[-1]
    assert "Напишите причину" in text
    assert [b.callback_data for row in kb.inline_keyboard for b in row] == ["req_cancel"]
    say("слетел \n номер")
    with bot.db.connect() as c:
        a = bot.db.get_account(c, "1.1.1 Иван")
    assert a["request"] == "requested" and a["reason"] == "other:слетел номер"

    ctx.user_data["awaiting"] = "request"
    say("1.1.2 Пётр")

    async def answer(*a, **k):
        return None
    q = types.SimpleNamespace(data="req_cancel", from_user=who, answer=answer,
                              message=types.SimpleNamespace(chat_id=5, reply_text=reply))
    asyncio.run(bot.on_callback(types.SimpleNamespace(
        callback_query=q, effective_chat=types.SimpleNamespace(id=5), effective_user=who), ctx))
    assert ctx.user_data["awaiting"] is None and "request_names" not in ctx.user_data
    with bot.db.connect() as c:
        assert bot.db.get_account(c, "1.1.2 Пётр") is None
