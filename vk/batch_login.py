"""Батч-вход: логинит несколько аккаунтов последовательно с паузами под rate-limit.

VK ставит flood control при частых попытках входа, поэтому аккаунты обрабатываются
ПОСЛЕДОВАТЕЛЬНО с паузой между ними, а при flood — с повторной попыткой после паузы.
Это ядро будущего 24/7-планировщика на VPS.

Запуск:
    python -m vk.batch_login        # все аккаунты с profile_id из accounts.json

Настройка через переменные окружения:
    VK_PAUSE_BETWEEN_SEC  пауза между аккаунтами (по умолчанию 1500 = 25 мин)
    VK_FLOOD_RETRY_SEC    пауза перед повтором при flood control (1500)
    VK_FLOOD_RETRIES      сколько раз повторять при flood (по умолчанию 1)
    VK_RESULTS_FILE       файл со статусами в JSONL (по умолчанию logs/results.jsonl)
"""

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# UTF-8 вывод на Windows (консоль cp1251 иначе роняет эмодзи).
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

from core import sheets
from vk.main import (ACCOUNTS_FILE, RESULT_MESSAGES, login_account,
                  resolve_account_profile_id)
from vk.vk_login import VkLoginResult
from core.paths import ROOT

def _env_int(name: str, default: int) -> int:
    """int из env с откатом на default — кривое значение не должно ронять импорт/сервис."""
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


PAUSE_BETWEEN_SEC = _env_int("VK_PAUSE_BETWEEN_SEC", 1500)
FLOOD_RETRY_SEC = _env_int("VK_FLOOD_RETRY_SEC", 1500)
FLOOD_RETRIES = _env_int("VK_FLOOD_RETRIES", 1)
RESULTS_FILE = Path(os.environ.get(
    "VK_RESULTS_FILE", str(ROOT / "logs" / "results.jsonl")))


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def record_result(rec: dict, results_file: Path | None = None) -> None:
    """Дописывает запись результата в JSONL. Сбой записи НЕ роняет батч —
    наблюдаемость не должна стоить дороже самой работы (диск полон/только-чтение)."""
    f = results_file or RESULTS_FILE
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        with f.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError as exc:
        print(f"⚠️  Не удалось записать результат в {f}: {exc}")


def login_with_retry(account, login_one, sleep,
                     flood_retries: int = FLOOD_RETRIES,
                     flood_wait: int = FLOOD_RETRY_SEC,
                     profile_id: str | None = None) -> str:
    """Логинит один аккаунт, повторяя при flood control с паузой.

    profile_id — уже найденный id (из run_batch), чтобы не резолвить повторно.
    """
    attempt = 0
    while True:
        result = login_one(account, profile_id=profile_id)
        if result != VkLoginResult.FLOOD or attempt >= flood_retries:
            return result
        attempt += 1
        sleep(flood_wait)


def run_batch(accounts, login_one=login_account, sleep=time.sleep,
              pause_between: int = PAUSE_BETWEEN_SEC,
              results_file: Path | None = None, now=_utcnow_iso,
              resolve=resolve_account_profile_id, on_result=None,
              clock=time.perf_counter) -> list[dict]:
    """Последовательный вход по списку аккаунтов с паузами между ними.

    * аккаунты, чей профиль не найден в Undetectable (ещё не создан / не в облаке
      на этой машине), пропускаются — без паузы;
    * между реальными попытками входа — пауза pause_between сек (rate-limit);
    * исключение на одном аккаунте не роняет весь батч;
    * on_result(account, result) — опц. колбэк после каждого аккаунта (напр.,
      запись статуса в Google Sheet).
    Возвращает список записей-результатов (они же пишутся в results_file).
    """
    results: list[dict] = []
    first = True

    def finish(account, ref, result, seconds=None):
        rec = {"ts": now(), "account": ref, "result": result}
        if seconds is not None:
            rec["seconds"] = round(seconds, 1)
        record_result(rec, results_file)
        results.append(rec)
        if on_result:
            try:
                on_result(account, result)
            except Exception as exc:  # запись статуса не должна ронять батч
                print(f"⚠️  Не удалось записать статус для {ref}: {exc}")

    for account in accounts:
        ref = account.get("name") or account.get("cloud_id") or account.get("profile_id") or "?"

        pid = resolve(account)
        if pid is None:
            finish(account, ref, "skipped_not_found")
            continue

        if not first:
            sleep(pause_between)
        first = False

        t0 = clock()
        try:
            # передаём уже найденный pid — login_account не резолвит повторно
            result = login_with_retry(account, login_one, sleep, profile_id=pid)
        except Exception as exc:  # один аккаунт не должен ронять весь батч
            result = f"error: {exc.__class__.__name__}: {exc}"
        seconds = clock() - t0

        finish(account, ref, result, seconds)

    return results


def load_accounts() -> list[dict]:
    return json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))["accounts"]


def _print_summary(results) -> None:
    print("\n=== Итоги ===")
    for rec in results:
        msg = RESULT_MESSAGES.get(rec["result"], rec["result"])
        secs = f" [{rec['seconds']}s]" if rec.get("seconds") is not None else ""
        print(f"  {rec['account']}: {msg}{secs}")
    timed = [r["seconds"] for r in results if r.get("seconds") is not None]
    if timed:
        print(f"  — входов: {len(timed)}, суммарно {sum(timed):.1f}s, "
              f"в среднем {sum(timed) / len(timed):.1f}s/аккаунт")


def main() -> None:
    source = os.environ.get("VK_SOURCE", "json").lower()
    pause_note = (f"→ Батч-вход, пауза между аккаунтами {PAUSE_BETWEEN_SEC}s "
                  f"(ненайденные профили пропускаются)")

    if source == "db":
        from core import db
        # одно соединение на весь прогон; статус коммитим по каждому аккаунту,
        # чтобы не держать блокировку БД (с ботом — параллельный доступ).
        with db.connect() as conn:
            # замена в очереди или прервана — профиль ещё старый или чужой, входить нельзя
            accounts = [a for a in db.list_accounts(conn)
                        if not (a.get("action") or a.get("held_action")
                                or a.get("status") == "profile_conflict")]
            print(f"→ Источник: БД, {len(accounts)} аккаунтов")
            print(pause_note)

            def on_result(account, result):
                db.set_status(conn, account["name"], result)
                db.drop_dead_cookies(conn, account, result)   # как в воркере
                conn.commit()

            results = run_batch(accounts, on_result=on_result)
    elif source == "sheet":
        ws = sheets.open_worksheet()
        accounts = sheets.read_accounts(ws=ws)
        print(f"→ Источник: Google Sheet, {len(accounts)} аккаунтов")
        print(pause_note)

        def on_result(account, result):
            row = account.get("_row")
            if row:
                sheets.write_status(ws, row, result)

        results = run_batch(accounts, on_result=on_result)
    else:
        accounts = load_accounts()
        print(f"→ Источник: accounts.json, {len(accounts)} аккаунтов")
        print(pause_note)
        results = run_batch(accounts)

    _print_summary(results)


if __name__ == "__main__":
    main()
