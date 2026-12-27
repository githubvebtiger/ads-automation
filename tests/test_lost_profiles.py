"""Записи панели без профиля в антике: пропавшие отдельно от ненужных."""
import csv

import pytest

from core import db
from profiles import folder_check
from core import undetectable
from ops import lost_profiles


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(lost_profiles, "CHECK_CSV", tmp_path / "vk_check.csv")
    monkeypatch.setattr(lost_profiles, "OUT_CSV", tmp_path / "lost.csv")
    with db.connect() as c:
        yield c


def _row(c, name, folder="[Г] 1", pid="GONE", login=None, status="logged_in", **kw):
    db.upsert_account(c, {"name": name, "vk_login": login or "+7" + str(abs(hash(name)))[:9],
                          "vk_password": "sEcret1", "proxy": "9.9.9.9:80:usr:pwd"})
    for k, v in {"status": status, "profile_id": pid, "folder": folder, **kw}.items():
        c.execute(f"UPDATE accounts SET {k}=? WHERE name=?", (v, name))


def _fill(c):
    live = [{"id": f"L{i}", "name": f"1.1.{i} Жив", "cloud_group": "[Г] 1"} for i in range(1, 41)]
    for i in range(1, 41):
        _row(c, f"1.1.{i} Жив", pid=f"L{i}", login=f"+100{i}")
    db.set_status(c, "1.1.1 Жив", "logged_in")
    _row(c, "8.5.5 Иван", status="created")
    db.set_status(c, "8.5.5 Иван", "logged_in", "2026-10-13T10:00:00+00:00")
    _row(c, "1.1.2 Прежний")                                  # номер занят
    _row(c, "8.8.1 Переехал", login="+1003")                  # логин у 1.1.3
    _row(c, "8.8.2 Бан")                                      # по проверке
    _row(c, "8.8.3 Бан", status="vk_blocked")
    _row(c, "8.8.4 Нет папки", folder="[Ушла] 9")
    _row(c, "8.8.5 Пароль", status="wrong_password")
    _row(c, "8.8.6 Ждёт", status="requested", request="requested")
    _row(c, "8.8.7 Без папки", folder="")
    _row(c, "8.8.8 Удалён", status="deleted")                 # снят с учёта — не показываем
    _row(c, "8.8.9 Папку назвали иначе", folder="[Старое] 1")
    db.log_event(c, "1.1.1 Жив", "folder_sync", "папка из антика: [Г] 1 (в панели было: [Старое] 1)")
    c.commit()
    return live


def test_records_are_sorted_by_reason(conn):
    r = folder_check.lost(conn, _fill(conn), {"8.8.2 бан": "в бане"})
    got = {x["name"]: x["kind"] for x in r["items"]}
    assert got == {"8.5.5 Иван": "lost", "8.8.9 Папку назвали иначе": "lost", "8.8.5 Пароль": "unclear",
                   "8.8.7 Без папки": "unclear", "8.8.6 Ждёт": "waiting", "1.1.2 Прежний": "slot_taken",
                   "8.8.1 Переехал": "login_moved", "8.8.2 Бан": "banned", "8.8.3 Бан": "banned",
                   "8.8.4 Нет папки": "folder_gone"}
    by = {x["name"]: x for x in r["items"]}
    assert by["1.1.2 Прежний"]["note"] == "1.1.2 Жив" and by["8.8.1 Переехал"]["note"] == "1.1.3 Жив"
    assert by["8.8.9 Папку назвали иначе"]["folder"] == "[Г] 1"
    assert by["8.5.5 Иван"]["entered"].startswith("2026-10-13") and not r["suspicious"]
    assert folder_check.by_folder(r["items"])[0][0] == "[Г] 1"


def test_script_prints_summary_and_saves_file_without_secrets(conn, monkeypatch, capsys):
    live = _fill(conn)
    lost_profiles.CHECK_CSV.write_text(
        "проверен;папка;аккаунт;итог;подробности;id профиля\n"
        "2026-12-01T10:00:00;[Г] 1;8.8.2 Бан;в бане;;X\n", encoding="utf-8-sig")
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: live)
    before = db.list_accounts(conn)
    assert lost_profiles.main() == 0
    out = capsys.readouterr().out
    assert "без профиля: 10" in out and "8.5.5 Иван  (вход 13.10.2026)" in out
    text = lost_profiles.OUT_CSV.read_text(encoding="utf-8-sig")
    rows = list(csv.DictReader(text.splitlines(), delimiter=";"))
    assert len(rows) == 10 and rows[0]["вывод"].startswith("пропал")
    for secret in ("sEcret1", "9.9.9.9", "usr", "+1003"):
        assert secret not in text + out
    assert db.list_accounts(conn) == before                   # только чтение


def test_short_antik_list_is_not_trusted(conn, monkeypatch, capsys):
    live = _fill(conn)
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: live[:5])
    assert lost_profiles.main() == 0 and "не весь список" in capsys.readouterr().out
    monkeypatch.setattr(undetectable, "list_profiles", lambda **k: [])
    assert lost_profiles.main() == 1


def test_folder_with_extra_spaces_is_the_same_folder(conn):
    live = _fill(conn)
    _row(conn, "8.9.1 Пробел", folder="[Г]  1")
    _row(conn, "1.1.4 Старый", folder="[Г]  1")
    _row(conn, "8.9.2 Пробел", folder="[Старое]  1")
    conn.commit()
    got = {x["name"]: (x["kind"], x["folder"]) for x in folder_check.lost(conn, live)["items"]}
    assert got["8.9.1 Пробел"] == got["8.9.2 Пробел"] == ("lost", "[Г] 1")
    assert got["1.1.4 Старый"] == ("slot_taken", "[Г] 1")
    assert got["8.8.4 Нет папки"] == ("folder_gone", "[Ушла] 9")
