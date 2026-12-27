"""Одна заявка — одно сообщение в Telegram, статусы меняются в нём."""
import asyncio
import types

import pytest

from service import bot
from core import db

A, B = "1.1.1 Иван Ильич", "1.1.2 Пётр Ильич"


class Tg:
    """Чат как его видит человек: {id: текст}; log — что и как вызывал бот."""

    def __init__(self):
        self.chat, self.log, self.fail = {}, [], {}

    def _do(self, what, mid=None):
        self.log.append(what)
        if what in self.fail:
            raise self.fail[what]
        if mid is not None and mid not in self.chat:
            raise BadRequest("Message to edit not found")

    async def send_message(self, chat_id, text, disable_notification=False):
        self._do("send")
        self.log[-1] = "send silent" if disable_notification else "send"
        mid = 100 + len(self.log)
        self.chat[mid] = text
        return types.SimpleNamespace(message_id=mid)

    async def edit_message_text(self, text, chat_id, message_id):
        self._do("edit", message_id)
        self.chat[message_id] = text

    async def delete_message(self, chat_id, message_id):
        self._do("delete", message_id)
        del self.chat[message_id]


class BadRequest(Exception):
    pass


class Forbidden(Exception):
    pass


class RetryAfter(Exception):
    pass


@pytest.fixture
def tg(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(bot, "_tickets_lock", asyncio.Lock())
    t = Tg()
    t.sync = lambda: asyncio.run(bot._job_notify(types.SimpleNamespace(bot=t)))
    return t


def _request(names=(A, B), ticket="T1", chat="555"):
    with db.connect() as c:
        for i, n in enumerate(names):
            db.request_replacement(c, n, "x", chat, now="2026-12-23T11:05:00+00:00",
                                   reason="ban_hook", ticket=ticket, pos=i)


def _do(fn, *a):
    with db.connect() as c:
        return fn(c, *a)


def _status(name, status):
    _do(db.set_status, name, status)


def _only(tg):
    assert len(tg.chat) == 1, tg.chat
    return next(iter(tg.chat.values()))


def test_whole_request_lives_in_one_message(tg):
    _request()
    tg.sync()
    assert _only(tg) == ("📋 Заявка от 23.12, 14:05: готово 0 из 2\n\n"
                         f"⏳ {A} — ждёт выдачи\n⏳ {B} — ждёт выдачи")
    _do(db.fulfill_request, A, "+79990000001", "p")
    _do(db.fulfill_request, B, "+79990000002", "p")
    tg.sync()
    assert f"🛠 {A} — в работе" in _only(tg)
    _status(A, "logged_in")
    tg.sync()
    assert "готово 1 из 2" in _only(tg) and f"✅ {A} — готово" in _only(tg)
    tg.sync()                                               # ничего не менялось — не трогаем
    assert tg.log == ["send silent", "edit", "edit"]
    _status(B, "logged_in")
    tg.sync()                                               # готовая приходит со звуком, прежняя уходит
    assert _only(tg).startswith("✅ Заявка от 23.12, 14:05 готова: 2 из 2")
    assert tg.log[3:] == ["send", "delete"]
    tg.sync()
    assert len(tg.log) == 5 and _do(db.ticket_msgs_open) == []


def test_problems_are_not_shown_to_employee(tg):
    _request([A])
    _do(db.fulfill_request, A, "+79990000001", "p")
    for st in ("captcha", "wrong_password", "bad_proxy", "paused", "error_final: x"):
        _status(A, st)
        tg.sync()
        assert f"🛠 {A} — в работе" in _only(tg)
    assert tg.log == ["send silent"]


def test_two_requests_are_two_messages(tg):
    _request([A], "T1")
    _request([B], "T2")
    tg.sync()
    assert len(tg.chat) == 2


def test_cancelled_removed_and_moved_accounts(tg):
    C = "1.1.3 Олег Ильич"
    _request([A, B, C])
    tg.sync()
    _do(db.cancel_request, A)
    _do(db.delete_account, B)
    _do(db.fulfill_request, C, "+79990000001", "p")
    _request([C], "T2")                                     # выдали, не вошёл — запросили снова
    tg.sync()
    old, new = tg.chat.values()
    assert old.startswith("🚫 Заявка") and f"🔁 {C} — перешёл в новую заявку" in old
    assert f"🚫 {A} — снят" in old and f"🚫 {B} — снят" in old
    assert f"⏳ {C}" in new
    assert "send" not in tg.log                             # без звука: готового нет


def test_cancelled_before_first_message_sends_nothing(tg):
    _request([A])
    _do(db.cancel_request, A)
    tg.sync()
    assert tg.log == [] and _do(db.ticket_msgs_open) == []


def test_request_made_before_update_gets_message_on_first_login(tg):
    _request()
    _do(lambda c: c.execute("DELETE FROM ticket_msgs"))
    tg.sync()
    assert not tg.chat
    _status(A, "logged_in")
    tg.sync()
    assert "готово 1 из 2" in _only(tg)


def test_deleted_message_is_sent_again(tg):
    _request()
    tg.sync()
    tg.chat.clear()
    _status(A, "logged_in")
    tg.sync()
    assert "готово 1 из 2" in _only(tg)


def test_old_message_that_cannot_be_deleted_has_no_stale_statuses(tg):
    _request([A])
    tg.sync()
    _status(A, "logged_in")
    tg.fail["delete"] = BadRequest("Message can't be deleted for everyone")
    tg.sync()
    first, last = tg.chat.values()
    assert first == "✅ Заявка готова, итог — в новом сообщении." and "готова: 1 из 1" in last


def test_network_failure_is_repeated_and_block_is_not(tg):
    _request([A])
    tg.fail["send"] = TimeoutError("нет сети")
    tg.sync()
    tg.fail.clear()
    tg.sync()
    assert "готово 0 из 1" in _only(tg)
    tg.fail["edit"] = TimeoutError("нет сети")              # сбой правки — не повод слать второе
    _do(db.fulfill_request, A, "+79990000001", "p")
    tg.sync()
    assert len(tg.chat) == 1
    tg.fail["edit"] = Forbidden("bot was blocked by the user")
    tg.sync()
    assert _do(db.ticket_msgs_open) == []


def test_flood_limit_stops_the_pass(tg):
    _request([A], "T1")
    _request([B], "T2")
    tg.fail["send"] = RetryAfter("Flood control")
    tg.sync()
    assert len(tg.log) == 1


def test_replacement_without_request_still_notifies(tg):
    _do(db.request_replacement, A, "x", "555")              # старая заявка без номера
    _status(A, "logged_in")
    tg.sync()
    assert _only(tg) == f"✅ Замена готова: {A}"


def test_long_request_fits_telegram_limit(tg):
    names = [f"{i}.1.1 Константин Александрович Длиннофамильный" for i in range(150)]
    _request(names)
    _status(names[0], "logged_in")
    tg.sync()
    text = _only(tg)
    assert len(text.encode("utf-16-le")) // 2 <= 4096
    assert "готово 1 из 150" in text and "…и ещё" in text


def test_rename_keeps_line(tg):
    _request([A])
    tg.sync()
    _do(db.rename_account, A, "1.1.1 Роман Ильич")
    tg.sync()
    assert "1.1.1 Роман Ильич — ждёт" in _only(tg)


@pytest.mark.parametrize("loc", ["C", "en_US.1252"])
def test_ticket_text_on_a_server_without_russian_locale(tg, loc):
    """На сервере strftime с русскими буквами падал, и заявки не приходили (2026-12)."""
    import locale
    was = locale.setlocale(locale.LC_ALL)
    try:
        try:
            locale.setlocale(locale.LC_ALL, loc)
        except locale.Error:
            pytest.skip("нет такой локали")
        _request()
        tg.sync()
    finally:
        locale.setlocale(locale.LC_ALL, was)
    assert len(tg.chat) == 1 and "Заявка от 23.12, 14:05" in next(iter(tg.chat.values()))


def test_no_russian_letters_inside_strftime():
    import ast
    from core.paths import ROOT
    files = [*ROOT.glob("*.py"), *(f for d in ("core", "vk", "profiles", "tg", "service", "panel", "ops")
                                   for f in ROOT.glob(d + "/*.py"))]
    bad = []
    assert len(files) > 50                    # папку переименовали — проверка не должна опустеть
    for f in files:
        for n in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "strftime":
                bad += [f"{f.name}:{n.lineno}" for a in n.args for c in ast.walk(a)
                        if isinstance(c, ast.Constant) and isinstance(c.value, str) and not c.value.isascii()]
    assert not bad


def test_one_broken_ticket_does_not_stop_the_rest(tg, monkeypatch):
    _request((A,), ticket="T1")
    _request((B,), ticket="T2")
    good = bot._ticket_text

    def text(rows):
        if rows[0]["name"] == A:
            raise ValueError("сломана")
        return good(rows)
    monkeypatch.setattr(bot, "_ticket_text", text)
    tg.sync()
    assert len(tg.chat) == 1 and B in next(iter(tg.chat.values()))
