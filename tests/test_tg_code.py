"""Получение кода: разбор ответа скрипта, замок на аккаунт, пауза, таймаут.

Настоящий скрипт здесь не запускается — вместо него подставляется функция вместо
subprocess.run. Проверяем не Telegram, а нашу обвязку: она обязана превращать любой
исход в понятный текст и не давать двум запросам сойтись на одном файле сессии.
"""

import subprocess

import pytest

from tg import tg_code


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    """У каждого теста свои замки и своя история запросов."""
    monkeypatch.setattr(tg_code, "_locks", {})
    monkeypatch.setattr(tg_code, "_last_run", {})
    script = tmp_path / "get_code.py"
    script.write_text("# заглушка", encoding="utf-8")
    monkeypatch.setattr(tg_code, "SCRIPT", script)
    return script


def _run(stdout="", code=0):
    def fake(cmd, **kw):
        return subprocess.CompletedProcess(cmd, code, stdout, "")
    return fake


def test_returns_the_code(tmp_path):
    got = tg_code.request_code(tmp_path / "s.session",
                               run=_run('{"status":"ok","code":"01234"}'))
    assert got == "01234"          # строкой: ведущий ноль терять нельзя


def test_error_message_reaches_the_user(tmp_path):
    with pytest.raises(tg_code.CodeError, match="сессия отозвана"):
        tg_code.request_code(tmp_path / "s.session",
                             run=_run('{"status":"error","message":"сессия отозвана"}', 1))


def test_garbage_output_is_not_mistaken_for_a_code(tmp_path):
    with pytest.raises(tg_code.CodeError, match="не по формату"):
        tg_code.request_code(tmp_path / "s.session", run=_run("Traceback...\nboom"))


def test_json_is_taken_from_the_last_line(tmp_path):
    """Скрипт мог что-то напечатать до ответа — ответ всегда последний."""
    out = "предупреждение библиотеки\n{\"status\":\"ok\",\"code\":\"55555\"}\n"
    assert tg_code.request_code(tmp_path / "s.session", run=_run(out)) == "55555"


def test_timeout_becomes_a_readable_error(tmp_path):
    def hang(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 1))
    with pytest.raises(tg_code.CodeError, match="не ответил вовремя"):
        tg_code.request_code(tmp_path / "s.session", run=hang)


def test_missing_script_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(tg_code, "SCRIPT", tmp_path / "нет-такого.py")
    with pytest.raises(tg_code.CodeError, match="не найден"):
        tg_code.request_code(tmp_path / "s.session", run=_run(""))


def test_second_request_too_soon_is_refused(tmp_path):
    """Без паузы нетерпеливый человек нажмёт кнопку десять раз и словит
    ограничение на аккаунт — Telegram не любит частых обращений."""
    p = tmp_path / "s.session"
    tg_code.request_code(p, run=_run('{"status":"ok","code":"11111"}'))
    with pytest.raises(tg_code.CodeError, match="Слишком часто"):
        tg_code.request_code(p, run=_run('{"status":"ok","code":"22222"}'))


def test_cooldown_is_per_account(tmp_path):
    tg_code.request_code(tmp_path / "a.session", run=_run('{"status":"ok","code":"1"}'))
    assert tg_code.request_code(tmp_path / "b.session",
                                run=_run('{"status":"ok","code":"2"}')) == "2"


def test_cooldown_expires(tmp_path):
    p = tmp_path / "s.session"
    clock = [1000.0]
    tg_code.request_code(p, now=lambda: clock[0], run=_run('{"status":"ok","code":"1"}'))
    clock[0] += tg_code.COOLDOWN + 1
    assert tg_code.request_code(p, now=lambda: clock[0],
                                run=_run('{"status":"ok","code":"2"}')) == "2"


def test_two_requests_never_touch_one_session_at_once(tmp_path):
    """Файл сессии — это SQLite: одновременный доступ его портит."""
    p = tmp_path / "s.session"
    seen = []

    def reentrant(cmd, **kw):
        # второй запрос приходит, пока первый ещё внутри скрипта
        try:
            tg_code.request_code(p, now=lambda: 1e9, run=_run('{"status":"ok","code":"2"}'))
        except tg_code.CodeError as exc:
            seen.append(str(exc))
        return subprocess.CompletedProcess(cmd, 0, '{"status":"ok","code":"1"}', "")

    assert tg_code.request_code(p, run=reentrant) == "1"
    assert seen and "уже идёт запрос" in seen[0]


def test_our_own_limits_are_passed_not_the_script_defaults(tmp_path):
    """У скрипта порог флуда и возраст кода по умолчанию не годятся для веба:
    он уснёт внутри вызова и отдаст код от прошлого входа."""
    seen = {}

    def spy(cmd, **kw):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, '{"status":"ok","code":"1"}', "")

    tg_code.request_code(tmp_path / "s.session", tmp_path / "s.json", run=spy)
    cmd = seen["cmd"]
    assert cmd[cmd.index("--flood-sleep-threshold") + 1] == "0"
    assert float(cmd[cmd.index("--max-code-age") + 1]) == tg_code.MAX_CODE_AGE
    assert cmd[cmd.index("--json") + 1] == str(tmp_path / "s.json")


def test_locked_session_is_explained_in_plain_words(tmp_path):
    out = '{"status":"error","message":"x.session: критическая ошибка: database is locked"}'
    with pytest.raises(tg_code.CodeError, match="занят другим запросом"):
        tg_code.request_code(tmp_path / "s.session", run=_run(out, 1))


def test_unknown_errors_pass_through_untouched(tmp_path):
    out = '{"status":"error","message":"номер телефона забанен"}'
    with pytest.raises(tg_code.CodeError, match="номер телефона забанен"):
        tg_code.request_code(tmp_path / "s.session", run=_run(out, 1))


def test_missing_field_name_is_written_before_the_script_runs(tmp_path):
    """Файл положили в папку руками: название поля дописываем и здесь, под замком."""
    import json
    cfg = tmp_path / "s.json"
    cfg.write_text(json.dumps({"system_lang_code": "en-US", "lang_code": "en"}), encoding="utf-8")
    seen = {}

    def fake(cmd, **kw):
        seen.update(json.loads(cfg.read_text(encoding="utf-8")))
        return subprocess.CompletedProcess(cmd, 0, '{"status":"ok","code":"11111"}', "")

    assert tg_code.request_code(tmp_path / "s.session", run=fake) == "11111"
    assert seen["system_lang_pack"] == "en-US" and seen["lang_pack"] == "en"


def test_unreadable_json_does_not_stop_the_request(tmp_path):
    """Дописать поле — удобство. Что не так с файлом, скажет сам скрипт."""
    (tmp_path / "s.json").write_text("{oops", encoding="utf-8")
    with pytest.raises(tg_code.CodeError, match="JSON повреждён"):
        tg_code.request_code(tmp_path / "s.session",
                             run=_run('{"status":"error","message":"s.session: JSON повреждён"}', 1))
