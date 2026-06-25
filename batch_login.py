"""Батч-вход: логинит несколько аккаунтов последовательно с паузами под rate-limit.

VK ставит flood control при частых попытках входа, поэтому аккаунты обрабатываются
ПОСЛЕДОВАТЕЛЬНО с паузой между ними, а при flood — с повторной попыткой после паузы.
Это ядро будущего 24/7-планировщика на VPS.

Запуск:
    python batch_login.py        # все аккаунты с profile_id из accounts.json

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

from main import (ACCOUNTS_FILE, RESULT_MESSAGES, login_account,
                  resolve_account_profile_id)
from vk_login import VkLoginResult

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
    "VK_RESULTS_FILE", str(Path(__file__).parent / "logs" / "results.jsonl")))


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
              resolve=resolve_account_profile_id) -> list[dict]:
    """Последовательный вход по списку аккаунтов с паузами между ними.

    * аккаунты, чей профиль не найден в Undetectable (ещё не создан / не в облаке
      на этой машине), пропускаются — без паузы;
    * между реальными попытками входа — пауза pause_between сек (rate-limit);
    * исключение на одном аккаунте не роняет весь батч.
    Возвращает список записей-результатов (они же пишутся в results_file).
    """
    results: list[dict] = []
    first = True
    for account in accounts:
        ref = account.get("name") or account.get("cloud_id") or account.get("profile_id") or "?"

        pid = resolve(account)
        if pid is None:
            rec = {"ts": now(), "account": ref, "result": "skipped_not_found"}
            record_result(rec, results_file)
            results.append(rec)
            continue

        if not first:
            sleep(pause_between)
        first = False

        try:
            # передаём уже найденный pid — login_account не резолвит повторно
            result = login_with_retry(account, login_one, sleep, profile_id=pid)
        except Exception as exc:  # один аккаунт не должен ронять весь батч
            result = f"error: {exc.__class__.__name__}: {exc}"

        rec = {"ts": now(), "account": ref, "result": result}
        record_result(rec, results_file)
        results.append(rec)

    return results


def load_accounts() -> list[dict]:
    return json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))["accounts"]


def main() -> None:
    accounts = load_accounts()
    print(f"→ Батч-вход: {len(accounts)} аккаунтов, пауза между ними {PAUSE_BETWEEN_SEC}s "
          f"(ненайденные профили пропускаются)")
    results = run_batch(accounts)
    print("\n=== Итоги ===")
    for rec in results:
        print(f"  {rec['account']}: {RESULT_MESSAGES.get(rec['result'], rec['result'])}")


if __name__ == "__main__":
    main()
