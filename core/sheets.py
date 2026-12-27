"""Чтение аккаунтов из Google Sheets и запись статусов входа обратно.

Доступ — через Service Account (JSON-ключ); таблица расшарена на email
сервис-аккаунта. Настройка через переменные окружения:
    GOOGLE_SHEETS_KEY   путь к JSON-ключу сервис-аккаунта
    GSHEET_ID           ID таблицы (из URL: .../spreadsheets/d/<ID>/edit)
    GSHEET_WORKSHEET    имя листа (по умолчанию — первый лист)
    GSHEET_STATUS_COL   заголовок колонки для записи статуса (по умолчанию "status")

gspread импортируется ЛЕНИВО внутри I/O-функций, чтобы чистую логику маппинга
можно было тестировать без установленного пакета и без сети.
"""

import os
from pathlib import Path

# Ключ по умолчанию ищем в папке проекта (имя фиксированное и в .gitignore).
DEFAULT_KEY_PATH = Path(__file__).parent / "gsheets-key.json"

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",  # gspread.open_by_key обращается к Drive
]

# Маппинг: поле аккаунта -> заголовок колонки в таблице. Подгони под свои заголовки.
DEFAULT_MAPPING = {
    "name": "name",
    "vk_login": "login",
    "vk_password": "password",
    "proxy": "proxy",
    "cloud_id": "cloud_id",
    "profile_id": "profile_id",
    "action": "action",
}


def _status_header(explicit: str | None = None) -> str:
    """Заголовок колонки статуса (явный аргумент важнее env; читаем env лениво)."""
    return explicit or os.environ.get("GSHEET_STATUS_COL", "status")


def _required_env(name: str) -> str:
    val = os.environ.get(name)
    if not val:
        raise RuntimeError(
            f"Не задана переменная окружения {name} — нужна для доступа к Google Sheets."
        )
    return val


def _key_path(explicit: str | None = None) -> str:
    """Путь к JSON-ключу: явный аргумент → env GOOGLE_SHEETS_KEY → gsheets-key.json
    в папке проекта. Иначе понятная ошибка."""
    if explicit:
        return explicit
    env = os.environ.get("GOOGLE_SHEETS_KEY")
    if env:
        return env
    if DEFAULT_KEY_PATH.exists():
        return str(DEFAULT_KEY_PATH)
    raise RuntimeError(
        "Ключ сервис-аккаунта не найден: задай GOOGLE_SHEETS_KEY "
        f"или положи {DEFAULT_KEY_PATH.name} в папку проекта."
    )


# --- чистая логика (тестируется без gspread) ----------------------------------

def row_to_account(row: dict, row_number: int, mapping: dict | None = None) -> dict:
    """Строка таблицы (заголовок->значение) -> словарь аккаунта.

    Значения тримятся; пустые/пробельные отбрасываются. row_number — номер строки
    в таблице (1-based), кладём в "_row", чтобы записать статус в ту же строку.
    """
    mapping = mapping or DEFAULT_MAPPING
    acc: dict = {}
    for field, header in mapping.items():
        val = row.get(header)
        if val is None:
            continue
        val = str(val).strip()
        if val:
            acc[field] = val
    acc["_row"] = row_number
    return acc


def values_to_accounts(values: list[list], mapping: dict | None = None) -> list[dict]:
    """values из get_all_values() (строка 0 — заголовки, далее данные).

    Номера строк (_row) считаются явно от позиции в листе, поэтому корректны даже
    при пустых строках в середине. Пропускает строки без vk_login.
    """
    if not values:
        return []
    headers = values[0]
    accounts = []
    for offset, row_values in enumerate(values[1:], start=2):
        row = dict(zip(headers, row_values))
        acc = row_to_account(row, offset, mapping)
        if acc.get("vk_login"):
            accounts.append(acc)
    return accounts


def status_column_index(headers: list[str], status_header: str | None = None) -> int:
    """1-based индекс колонки статуса (без учёта регистра/пробелов);
    len(headers)+1, если такой колонки ещё нет."""
    key = _status_header(status_header).strip().lower()
    norm = [str(h).strip().lower() for h in headers]
    if key in norm:
        return norm.index(key) + 1
    return len(headers) + 1


# --- I/O (gspread, ленивый импорт) --------------------------------------------

def open_spreadsheet(key_path: str | None = None, sheet_id: str | None = None):
    """Открывает книгу (spreadsheet) по Service Account ключу."""
    import gspread
    from google.oauth2.service_account import Credentials

    creds = Credentials.from_service_account_file(_key_path(key_path), scopes=SCOPES)
    gc = gspread.authorize(creds)
    return gc.open_by_key(sheet_id or _required_env("GSHEET_ID"))


def open_worksheet(key_path: str | None = None, sheet_id: str | None = None,
                   worksheet: str | None = None):
    """Открывает один лист (по умолчанию первый, либо GSHEET_WORKSHEET)."""
    sh = open_spreadsheet(key_path, sheet_id)
    worksheet = worksheet or os.environ.get("GSHEET_WORKSHEET")
    return sh.worksheet(worksheet) if worksheet else sh.sheet1


def read_accounts(ws=None, mapping: dict | None = None, **open_kw) -> list[dict]:
    """Читает аккаунты из листа. ws можно передать (для тестов) либо открыть по env."""
    if ws is None:
        ws = open_worksheet(**open_kw)
    return values_to_accounts(ws.get_all_values(), mapping)


def read_all_accounts(spreadsheet=None, mapping: dict | None = None,
                      **open_kw) -> list[dict]:
    """Читает аккаунты со ВСЕХ вкладок книги (вкладка = сотрудник).

    Каждому аккаунту проставляет "sheet" = название вкладки, чтобы потом писать
    статус/результат в нужную вкладку и строку (_row).
    """
    sh = spreadsheet or open_spreadsheet(**open_kw)
    accounts = []
    for ws in sh.worksheets():
        for acc in read_accounts(ws=ws, mapping=mapping):
            acc["sheet"] = ws.title
            accounts.append(acc)
    return accounts


def write_status(ws, row_number: int, status: str,
                 status_header: str | None = None) -> int:
    """Пишет статус в строку row_number. Если колонки статуса нет — создаёт её
    справа (с заголовком). Поиск колонки без учёта регистра/пробелов.
    Возвращает 1-based индекс колонки статуса."""
    header = _status_header(status_header)
    headers = ws.row_values(1)
    norm = [str(h).strip().lower() for h in headers]
    key = header.strip().lower()
    if key in norm:
        col = norm.index(key) + 1
    else:
        col = len(headers) + 1
        ws.update_cell(1, col, header)
    ws.update_cell(row_number, col, status)
    return col


def _col_letter(col: int) -> str:
    """1 -> A, 7 -> G, 27 -> AA (для A1-нотации, без зависимости от gspread)."""
    s = ""
    while col > 0:
        col, rem = divmod(col - 1, 26)
        s = chr(65 + rem) + s
    return s


# Какие поля БД в какие колонки выгружать (db-поле -> заголовок колонки).
EXPORT_FIELDS = {"status": "status", "cloud_id": "cloud_id"}


def plan_sheet_updates(values: list[list], db_by_name: dict,
                       fields: dict | None = None) -> list[tuple]:
    """Считает, что обновить в листе из БД: список (row, col, value).

    Пишем ТОЛЬКО изменившиеся ячейки (сверяем с текущим значением) и только для
    строк, чьё имя есть в БД. fields: db-поле -> заголовок колонки.
    """
    fields = fields or EXPORT_FIELDS
    if not values:
        return []
    headers = [str(h).strip().lower() for h in values[0]]   # как в write_status
    if "name" not in headers:
        return []
    name_i = headers.index("name")
    col_of = {f: headers.index(h.strip().lower()) + 1
              for f, h in fields.items() if h.strip().lower() in headers}

    updates = []
    for offset, row in enumerate(values[1:], start=2):
        name = (row[name_i].strip() if name_i < len(row) and row[name_i] else "")
        rec = db_by_name.get(name)
        if not rec:
            continue
        for field, col in col_of.items():
            new = rec.get(field)
            if new is None:
                continue
            cur = row[col - 1] if col - 1 < len(row) else ""
            if str(new) != str(cur):
                updates.append((offset, col, str(new)))
    return updates


def export_statuses(spreadsheet=None, db_accounts=None, fields=None, **open_kw) -> int:
    """Выгружает статусы/cloud_id из БД в таблицу одним батчем на вкладку.

    Батч-запись (а не по ячейке) — чтобы не упираться в задержки/лимиты Google.
    Возвращает число обновлённых ячеек.
    """
    sh = spreadsheet or open_spreadsheet(**open_kw)
    by_name = {a["name"]: a for a in (db_accounts or []) if a.get("name")}
    total = 0
    for ws in sh.worksheets():
        ups = plan_sheet_updates(ws.get_all_values(), by_name, fields)
        if not ups:
            continue
        batch = [{"range": f"{_col_letter(c)}{r}", "values": [[v]]} for r, c, v in ups]
        ws.batch_update(batch)
        total += len(ups)
    return total


def main() -> None:
    """Смоук: прочитать аккаунты из таблицы и показать, что доступ работает."""
    accounts = read_accounts()
    print(f"Прочитано аккаунтов из таблицы: {len(accounts)}")
    for a in accounts[:5]:
        print(f"  row {a.get('_row')}: name={a.get('name')} login={a.get('vk_login')} "
              f"proxy={'есть' if a.get('proxy') else 'нет'}")


if __name__ == "__main__":
    main()
