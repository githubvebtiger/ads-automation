"""Конвертер Netscape cookies.txt → JSON."""

import json

import pytest

import cookie_convert as cc


TAB = "\t"


def _line(*fields):
    return TAB.join(str(f) for f in fields)


def test_basic_cookie():
    txt = _line(".vk.com", "TRUE", "/", "TRUE", "1790000000", "remixsid", "AbCd")
    (c,) = cc.parse(txt)
    assert c == {
        "domain": ".vk.com", "name": "remixsid", "value": "AbCd", "path": "/",
        "secure": True, "httpOnly": False, "hostOnly": False,
        "sameSite": "no_restriction", "expirationDate": 1790000000, "session": False,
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


def test_host_only_when_no_leading_dot():
    txt = _line("vk.com", "FALSE", "/", "TRUE", "1790000000", "a", "b")
    (c,) = cc.parse(txt)
    assert c["hostOnly"] is True


def test_session_cookie_when_expiry_zero():
    txt = _line(".vk.com", "TRUE", "/", "FALSE", "0", "a", "b")
    (c,) = cc.parse(txt)
    assert c["session"] is True and "expirationDate" not in c
    assert c["sameSite"] == "unspecified"          # не secure → unspecified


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
