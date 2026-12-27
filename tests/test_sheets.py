"""Тесты чистой логики sheets.py — без gspread и сети (фейковый worksheet)."""

import pytest

from core import sheets as s


MAPPING = {
    "name": "name", "vk_login": "login", "vk_password": "password",
    "proxy": "proxy", "cloud_id": "cloud_id", "profile_id": "profile_id",
}


class FakeWS:
    def __init__(self, headers, values_rows=None, title="Лист1"):
        self._headers = headers
        self._rows = values_rows or []     # строки данных (без заголовка)
        self.title = title
        self.updates = []                  # список (row, col, value)
        self.batches = []                  # список батчей для batch_update

    def row_values(self, n):
        return self._headers

    def batch_update(self, batch):
        self.batches.append(batch)

    def get_all_values(self):
        return [self._headers] + self._rows

    def update_cell(self, row, col, value):
        self.updates.append((row, col, value))


# --- row_to_account -----------------------------------------------------------

def test_row_to_account_maps_and_drops_empty():
    row = {"name": "vk-1", "login": "+79990000000", "password": "p",
           "proxy": "", "cloud_id": "CID", "profile_id": ""}
    acc = s.row_to_account(row, 5, MAPPING)
    assert acc["name"] == "vk-1"
    assert acc["vk_login"] == "+79990000000"
    assert acc["cloud_id"] == "CID"
    assert "proxy" not in acc           # пустое отброшено
    assert "profile_id" not in acc
    assert acc["_row"] == 5


def test_row_to_account_strips_and_drops_whitespace_only():
    acc = s.row_to_account({"login": "  +7  ", "proxy": "   "}, 2, MAPPING)
    assert acc["vk_login"] == "+7"
    assert "proxy" not in acc           # только пробелы -> отброшено


# --- values_to_accounts: точные номера строк даже с пустой строкой в середине -

def test_values_to_accounts_row_numbers_with_blank_row():
    headers = ["name", "login", "password"]
    rows = [
        ["a", "+71", "p"],     # строка 2
        ["", "", ""],          # строка 3 — пустая, пропускается, но НЕ сдвигает нумерацию
        ["b", "+72", "p"],     # строка 4
    ]
    accs = s.values_to_accounts([headers] + rows, MAPPING)
    assert [a["vk_login"] for a in accs] == ["+71", "+72"]
    assert accs[0]["_row"] == 2
    assert accs[1]["_row"] == 4         # верная строка, несмотря на пропуск строки 3


def test_values_to_accounts_empty():
    assert s.values_to_accounts([], MAPPING) == []


# --- status_column_index ------------------------------------------------------

def test_status_column_index_existing():
    assert s.status_column_index(["name", "login", "status"], "status") == 3


def test_status_column_index_case_insensitive():
    assert s.status_column_index(["name", "Status "], "status") == 2


def test_status_column_index_missing_appends():
    assert s.status_column_index(["name", "login"], "status") == 3


# --- write_status -------------------------------------------------------------

def test_write_status_existing_column():
    ws = FakeWS(["name", "login", "status"])
    col = s.write_status(ws, 7, "logged_in", status_header="status")
    assert col == 3
    assert ws.updates == [(7, 3, "logged_in")]          # только запись значения


def test_write_status_existing_column_case_insensitive():
    ws = FakeWS(["name", "Status"])
    col = s.write_status(ws, 5, "flood_control", status_header="status")
    assert col == 2
    assert ws.updates == [(5, 2, "flood_control")]      # дубль колонки не создаём


def test_write_status_creates_column_when_missing():
    ws = FakeWS(["name", "login"])
    col = s.write_status(ws, 7, "logged_in", status_header="status")
    assert col == 3
    assert ws.updates == [(1, 3, "status"), (7, 3, "logged_in")]  # заголовок + значение


def test_key_path_explicit_wins(monkeypatch):
    monkeypatch.setenv("GOOGLE_SHEETS_KEY", "ENVKEY")
    assert s._key_path("EXPLICIT") == "EXPLICIT"


def test_key_path_env(monkeypatch):
    monkeypatch.setenv("GOOGLE_SHEETS_KEY", "ENVKEY")
    assert s._key_path() == "ENVKEY"


def test_key_path_default_file(monkeypatch, tmp_path):
    monkeypatch.delenv("GOOGLE_SHEETS_KEY", raising=False)
    key = tmp_path / "gsheets-key.json"
    key.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(s, "DEFAULT_KEY_PATH", key)
    assert s._key_path() == str(key)


def test_key_path_missing_raises(monkeypatch, tmp_path):
    monkeypatch.delenv("GOOGLE_SHEETS_KEY", raising=False)
    monkeypatch.setattr(s, "DEFAULT_KEY_PATH", tmp_path / "nope.json")
    with pytest.raises(RuntimeError):
        s._key_path()


def test_read_accounts_uses_passed_ws():
    ws = FakeWS(["name", "login", "password"], values_rows=[["a", "+71", "p"]])
    accs = s.read_accounts(ws=ws, mapping=MAPPING)
    assert len(accs) == 1 and accs[0]["vk_login"] == "+71"


def test_row_to_account_reads_action():
    m = {**MAPPING, "action": "action"}
    acc = s.row_to_account({"login": "+7", "action": "create"}, 2, m)
    assert acc["action"] == "create"


class FakeSpreadsheet:
    def __init__(self, worksheets):
        self._ws = worksheets

    def worksheets(self):
        return self._ws


def test_col_letter():
    assert s._col_letter(1) == "A"
    assert s._col_letter(7) == "G"
    assert s._col_letter(27) == "AA"


# --- plan_sheet_updates (выгрузка БД -> лист) ---------------------------------

EXPORT_HEADERS = ["name", "login", "password", "proxy", "cloud_id", "profile_id", "status"]


def test_plan_updates_writes_changed_status_and_cloud_id():
    values = [EXPORT_HEADERS, ["vk-1", "+71", "p", "x", "", "", ""]]
    db_by_name = {"vk-1": {"status": "created", "cloud_id": "CID"}}
    ups = s.plan_sheet_updates(values, db_by_name)
    # status -> col 7 (G), cloud_id -> col 5 (E), строка 2
    assert (2, 7, "created") in ups
    assert (2, 5, "CID") in ups
    assert len(ups) == 2


def test_plan_updates_skips_unchanged():
    values = [EXPORT_HEADERS, ["vk-1", "+71", "p", "x", "CID", "", "created"]]
    db_by_name = {"vk-1": {"status": "created", "cloud_id": "CID"}}
    assert s.plan_sheet_updates(values, db_by_name) == []   # всё совпадает


def test_plan_updates_skips_names_not_in_db():
    values = [EXPORT_HEADERS, ["vk-x", "+71", "p", "x", "", "", ""]]
    assert s.plan_sheet_updates(values, {"vk-1": {"status": "created"}}) == []


def test_plan_updates_ignores_none_fields():
    values = [EXPORT_HEADERS, ["vk-1", "+71", "p", "x", "", "", ""]]
    db_by_name = {"vk-1": {"status": "logged_in", "cloud_id": None}}
    ups = s.plan_sheet_updates(values, db_by_name)
    assert ups == [(2, 7, "logged_in")]                    # cloud_id None -> пропуск


def test_export_statuses_batches_per_sheet():
    ws = FakeWS(EXPORT_HEADERS, values_rows=[["vk-1", "+71", "p", "x", "", "", ""]], title="emp1")
    sh = FakeSpreadsheet([ws])
    n = s.export_statuses(spreadsheet=sh,
                          db_accounts=[{"name": "vk-1", "status": "created", "cloud_id": "CID"}])
    assert n == 2
    assert len(ws.batches) == 1                            # один батч на вкладку
    ranges = {u["range"] for u in ws.batches[0]}
    assert ranges == {"G2", "E2"}


def test_read_all_accounts_tags_sheet_and_row():
    ws1 = FakeWS(["name", "login", "password"], values_rows=[["vk-1", "+71", "p"]], title="emp1")
    ws2 = FakeWS(["name", "login", "password"],
                 values_rows=[["vk-2", "+72", "p"], ["vk-3", "+73", "p"]], title="emp2")
    sh = FakeSpreadsheet([ws1, ws2])
    accs = s.read_all_accounts(spreadsheet=sh, mapping=MAPPING)
    assert [(a["name"], a["sheet"], a["_row"]) for a in accs] == [
        ("vk-1", "emp1", 2), ("vk-2", "emp2", 2), ("vk-3", "emp2", 3)]
