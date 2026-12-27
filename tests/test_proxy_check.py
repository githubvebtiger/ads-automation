"""Тесты проверки прокси — requests замокан, без сети."""

from core import proxy_check


def test_proxy_url_with_auth():
    assert proxy_check._proxy_url("1.2.3.4:8000:u:p", "http") == "http://u:p@1.2.3.4:8000"


def test_proxy_url_no_auth():
    assert proxy_check._proxy_url("1.2.3.4:8000", "socks5") == "socks5://1.2.3.4:8000"


def test_proxy_url_password_with_colon():
    # пароль прокси содержит ':' — берём всё после 3-го поля как пароль
    assert proxy_check._proxy_url("1.2.3.4:8000:u:pa:ss", "http") == "http://u:pa:ss@1.2.3.4:8000"


def test_proxy_url_bad_format():
    assert proxy_check._proxy_url("garbage", "http") is None
    assert proxy_check._proxy_url("", "http") is None


def test_proxy_url_strips_scheme_prefix():
    # строка из getinfo с префиксом схемы — тип берём из префикса, не из аргумента
    assert (proxy_check._proxy_url("socks5://1.2.3.4:8000:u:p", "http")
            == "socks5://u:p@1.2.3.4:8000")
    assert (proxy_check._proxy_url("http://1.2.3.4:8000", "socks5")
            == "http://1.2.3.4:8000")


def test_is_alive_true(monkeypatch):
    class R:
        status_code = 200
    import requests
    monkeypatch.setattr(requests, "get", lambda *a, **k: R())
    assert proxy_check.is_alive("1.2.3.4:8000:u:p") is True


def test_is_alive_false_on_error(monkeypatch):
    import requests
    def boom(*a, **k):
        raise requests.exceptions.ConnectTimeout("x")
    monkeypatch.setattr(requests, "get", boom)
    assert proxy_check.is_alive("1.2.3.4:8000:u:p") is False


def test_is_alive_false_no_proxy():
    assert proxy_check.is_alive("") is False


def test_filter_alive_splits(monkeypatch):
    import requests
    class R:
        status_code = 200
    def fake_get(url, proxies=None, timeout=None):
        if "9.9.9.9" in proxies["http"]:        # этот прокси «мёртвый»
            raise requests.exceptions.ConnectTimeout("x")
        return R()
    monkeypatch.setattr(requests, "get", fake_get)
    accs = [{"name": "ok", "proxy": "1.2.3.4:8000:u:p"},
            {"name": "dead", "proxy": "9.9.9.9:8000:u:p"}]
    good, bad = proxy_check.filter_alive(accs, workers=2)
    assert [a["name"] for a in good] == ["ok"]
    assert [a["name"] for a in bad] == ["dead"]
