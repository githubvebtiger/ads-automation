"""Конвертер Netscape cookies.txt → JSON."""

import json

import pytest

from core import cookie_convert as cc


TAB = "\t"


def _line(*fields):
    return TAB.join(str(f) for f in fields)


def test_basic_cookie():
    txt = _line(".vk.com", "TRUE", "/", "TRUE", "1790000000", "remixsid", "AbCd")
    (c,) = cc.parse(txt)
    # форма — как у Undetectable: без sameSite/hostOnly
    assert c == {
        "domain": ".vk.com", "name": "remixsid", "value": "AbCd", "path": "/",
        "secure": True, "httpOnly": False, "expirationDate": 1790000000, "session": False,
    }


def test_httponly_prefix():
    txt = "#HttpOnly_" + _line(".vk.com", "TRUE", "/", "TRUE", "1790000000", "remixsid", "v")
    (c,) = cc.parse(txt)
    assert c["httpOnly"] is True and c["name"] == "remixsid"


def test_comments_and_blank_lines_skipped():
    txt = "\n".join([
        "# Netscape HTTP Cookie File",
        "  ",
        _line(".vk.com", "TRUE", "/", "TRUE", "1790000000", "remixsid", "v"),
        "",
    ])
    assert len(cc.parse(txt)) == 1


def test_domain_kept_as_is():
    txt = _line("vk.com", "FALSE", "/", "TRUE", "1790000000", "a", "b")
    (c,) = cc.parse(txt)
    assert c["domain"] == "vk.com" and "hostOnly" not in c and "sameSite" not in c


def test_session_cookie_when_expiry_zero():
    txt = _line(".vk.com", "TRUE", "/", "FALSE", "0", "a", "b")
    (c,) = cc.parse(txt)
    assert c["session"] is True and "expirationDate" not in c


def test_empty_value_allowed_six_fields():
    txt = _line(".vk.com", "TRUE", "/", "TRUE", "1790000000", "onlyname")
    (c,) = cc.parse(txt)
    assert c["name"] == "onlyname" and c["value"] == ""


def test_float_expiry_is_truncated():
    txt = _line(".vk.com", "TRUE", "/", "TRUE", "1790000000.5", "a", "b")
    (c,) = cc.parse(txt)
    assert c["expirationDate"] == 1790000000


def test_space_separated_fallback():
    txt = ".vk.com TRUE / TRUE 1790000000 remixsid AbCd"
    (c,) = cc.parse(txt)
    assert c["name"] == "remixsid" and c["value"] == "AbCd"


def test_multiple_cookies():
    txt = "\n".join([
        _line(".vk.com", "TRUE", "/", "TRUE", "1790000000", "remixsid", "s"),
        _line(".vk.com", "TRUE", "/", "TRUE", "1790000000", "remixnsid", "n"),
    ])
    assert [c["name"] for c in cc.parse(txt)] == ["remixsid", "remixnsid"]


def test_wrong_field_count_raises():
    with pytest.raises(cc.CookieConvertError):
        cc.parse(".vk.com" + TAB + "TRUE")


def test_bad_expiry_raises():
    txt = _line(".vk.com", "TRUE", "/", "TRUE", "notanumber", "a", "b")
    with pytest.raises(cc.CookieConvertError):
        cc.parse(txt)


def test_empty_file_raises():
    with pytest.raises(cc.CookieConvertError):
        cc.parse("# only a comment\n\n")


def test_to_json_roundtrips():
    txt = _line(".vk.com", "TRUE", "/", "TRUE", "1790000000", "remixsid", "v")
    data = json.loads(cc.to_json(txt))
    assert data[0]["name"] == "remixsid"


def test_has_auth_cookie():
    cookies = cc.parse(_line(".vk.com", "TRUE", "/", "TRUE", "1790000000", "remixsid", "v"))
    assert cc.has_auth_cookie(cookies) is True
    other = cc.parse(_line(".vk.com", "TRUE", "/", "TRUE", "1790000000", "tmr", "v"))
    assert cc.has_auth_cookie(other) is False
    assert cc.has_auth_cookie(cc.parse(
        _line(".vk.com", "TRUE", "/", "TRUE", "0", "remixsid", ""))) is False  # пустое значение


def test_session_ids_skip_deleted_and_any_case():
    # «DELETED» — так VK затирает куку при выходе; имя бывает в другом регистре
    cookies = [{"name": "remixsid", "value": "DELETED"}, {"name": "REMIXSID", "value": "a"},
               {"name": "remixsid", "value": "b"}, {"name": "tmr", "value": "c"}]
    assert cc.session_ids(cookies) == {"a", "b"}
    assert cc.has_auth_cookie([{"name": "remixsid", "value": "deleted"}]) is False


# --- выгрузка VKTalker (kv-строка, аккаунт на строку) --------------------------

VKT_LINE = ("77757639638:PaSs`https:1.2.3.4:11223:u:p`Mozilla/5.0 (Win) Chrome"
            "`remixsid=OLD,p=x,remixsid=FRESH,remixnsid=n")


def test_from_kv_string_last_dup_wins():
    cs = cc.from_kv_string("remixsid=OLD,p=x,remixsid=FRESH", now=1_000_000_000)
    by = {c["name"]: c for c in cs}
    assert by["remixsid"]["value"] == "FRESH"
    # kv-куки делаем постоянными (не сессионными), домен .vk.ru
    assert by["remixsid"]["domain"] == ".vk.ru" and by["remixsid"]["session"] is False
    assert by["remixsid"]["expirationDate"] == 1_000_000_000 + cc.KV_TTL_SECONDS
    assert "sameSite" not in by["remixsid"]


def test_parse_vktalker_line():
    (row,) = cc.parse_vktalker(VKT_LINE)
    assert row["login"] == "77757639638" and row["login_key"] == "77757639638"
    assert {c["name"] for c in row["cookies"]} == {"remixsid", "p", "remixnsid"}
    assert cc.has_auth_cookie(row["cookies"]) is True


def test_login_key_normalizes_plus_and_case():
    assert cc._login_key("+77757639638") == "77757639638"
    assert cc._login_key("Foo@Mail.RU") == "foo@mail.ru"


def test_parse_vktalker_empty_raises():
    with pytest.raises(cc.CookieConvertError):
        cc.parse_vktalker("\n\n")


def test_parse_vktalker_bad_line_raises():
    with pytest.raises(cc.CookieConvertError):
        cc.parse_vktalker("нетполейбезапострофа")


def test_login_key_normalizes_phone_formatting():
    """Один телефон в разной записи — один логин (и для куков, и для защиты от дублей)."""
    k = cc._login_key("79990000000")
    assert cc._login_key("+7 999 000-00-00") == k
    assert cc._login_key("+7 (999) 000-00-00") == k
    assert cc._login_key(" +79990000000 ") == k


def test_login_key_keeps_email_dots():
    assert cc._login_key(" Ivan.Petrov@Mail.ru ") == "ivan.petrov@mail.ru"


def test_login_key_keeps_non_phone_logins_intact():
    assert cc._login_key("ivan.petrov") == "ivan.petrov"         # не телефон — точки не трогаем
    assert cc._login_key("ivan.petrov") != cc._login_key("ivanpetrov")


def test_login_key_strips_nbsp_and_unicode_dashes():
    """Номер, скопированный из Telegram/таблиц: неразрывные пробелы и длинные тире."""
    assert cc._login_key("+7 999 000– 00—00") == cc._login_key("79990000000")
