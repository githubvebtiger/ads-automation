"""Тесты клиента Rucaptcha — без реальной сети (моки requests)."""

import pytest

from vk import captcha_solver as cs


def test_parse_proxy_host_port_login_pass():
    p = cs.parse_proxy("1.2.3.4:8080:user:secret")
    assert p == {
        "proxyAddress": "1.2.3.4",
        "proxyPort": 8080,
        "proxyLogin": "user",
        "proxyPassword": "secret",
    }


def test_parse_proxy_at_format():
    p = cs.parse_proxy("user:secret@1.2.3.4:8080")
    assert p["proxyAddress"] == "1.2.3.4"
    assert p["proxyPort"] == 8080
    assert p["proxyLogin"] == "user"
    assert p["proxyPassword"] == "secret"


def test_parse_proxy_host_port_only():
    p = cs.parse_proxy("1.2.3.4:3128")
    assert p == {"proxyAddress": "1.2.3.4", "proxyPort": 3128}


def test_parse_proxy_bad_raises():
    with pytest.raises(cs.CaptchaSolverError):
        cs.parse_proxy("only-one-part")


def test_get_api_key_from_env(monkeypatch):
    monkeypatch.delenv("RUCAPTCHA_API_KEY", raising=False)
    monkeypatch.delenv("CAPTCHA_API_KEY", raising=False)
    monkeypatch.delenv("TWOCAPTCHA_API_KEY", raising=False)
    assert cs.get_api_key() is None
    monkeypatch.setenv("RUCAPTCHA_API_KEY", "abc")
    assert cs.get_api_key() == "abc"


def test_solve_no_key_raises(monkeypatch):
    monkeypatch.setattr(cs, "get_api_key", lambda: None)
    with pytest.raises(cs.CaptchaSolverError, match="API-ключа"):
        cs.solve_vk_captcha(
            redirect_uri="https://id.vk.com/not_robot_captcha?session_token=x",
            user_agent="UA",
            proxy="1.2.3.4:80:u:p",
            api_key=None,
        )


def test_solve_success(monkeypatch):
    calls = []

    class FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def json(self):
            return self._payload

    def fake_post(url, json=None, timeout=None):
        calls.append((url, json))
        if url.endswith("/createTask"):
            return FakeResp({"errorId": 0, "taskId": 42})
        return FakeResp({
            "errorId": 0,
            "status": "ready",
            "solution": {"token": "tok-xyz"},
        })

    monkeypatch.setattr(cs.requests, "post", fake_post)
    monkeypatch.setattr(cs.time, "sleep", lambda s: None)

    token = cs.solve_vk_captcha(
        redirect_uri="https://id.vk.com/not_robot_captcha?session_token=abc",
        user_agent="Mozilla/5.0",
        proxy="10.0.0.1:11223:login:pass",
        proxy_type="http",
        api_key="KEY",
        timeout_sec=30,
    )
    assert token == "tok-xyz"
    create = calls[0][1]
    assert create["clientKey"] == "KEY"
    assert create["task"]["type"] == "VKCaptchaTask"
    assert create["task"]["proxyAddress"] == "10.0.0.1"
    assert create["task"]["proxyPort"] == 11223
    assert create["task"]["proxyLogin"] == "login"
    assert create["task"]["userAgent"] == "Mozilla/5.0"


def test_solve_create_error(monkeypatch):
    class FakeResp:
        def json(self):
            return {"errorId": 1, "errorDescription": "ERROR_KEY"}

    monkeypatch.setattr(cs.requests, "post", lambda *a, **k: FakeResp())
    with pytest.raises(cs.CaptchaSolverError, match="ERROR_KEY"):
        cs.solve_vk_captcha(
            redirect_uri="https://id.vk.com/not_robot_captcha?x=1",
            user_agent="UA",
            proxy="1.2.3.4:80:u:p",
            api_key="bad",
        )
