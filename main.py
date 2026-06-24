"""Точка входа MVP: запустить профиль Undetectable и залогинить его в VK.

Использование:
    python main.py                 # первый аккаунт из accounts.json
    python main.py "Имя профиля"   # конкретный профиль (по имени или ID)

Требования:
    * программа Undetectable запущена, Local API доступен (127.0.0.1:25325);
    * нужный профиль существует в общих папках;
    * установлен Playwright:  pip install -r requirements.txt && playwright install chromium
"""

import json
import sys
from pathlib import Path

# На Windows консоль часто в cp1251 — принудительно выводим в UTF-8,
# иначе стрелки/эмодзи в сообщениях роняют скрипт с UnicodeEncodeError.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

from playwright.sync_api import sync_playwright

import undetectable
from vk_login import VkLoginResult, ensure_logged_in

ACCOUNTS_FILE = Path(__file__).parent / "accounts.json"

# Человекочитаемые подписи к результатам входа.
RESULT_MESSAGES = {
    VkLoginResult.ALREADY: "✅ Уже был залогинен (сессия в профиле жива)",
    VkLoginResult.LOGGED_IN: "✅ Успешно залогинился",
    VkLoginResult.NEEDS_2FA: "⚠️  Требуется SMS/подтверждение — в MVP не обрабатывается",
    VkLoginResult.FLOOD: "⏳ VK ограничил частые попытки входа (flood control) — подожди и повтори позже",
    VkLoginResult.FAILED: "❌ Не удалось войти (смотри скриншоты в logs/)",
}


def load_account(profile_ref: str | None) -> dict:
    accounts = json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))["accounts"]
    if not accounts:
        sys.exit("В accounts.json нет ни одного аккаунта.")
    if profile_ref is None:
        return accounts[0]
    # Сопоставляем с profile_id ИЛИ name — как обещает докстринг («по имени или ID»).
    for acc in accounts:
        if profile_ref in (acc.get("profile_id"), acc.get("name")):
            return acc
    sys.exit(f"Аккаунт '{profile_ref}' не найден в accounts.json (искал по profile_id и name).")


def login_account(account: dict, verbose: bool = False) -> str:
    """Запускает профиль аккаунта и логинит его в VK. Возвращает VkLoginResult.*

    profile_id берём из аккаунта (или name как запасной вариант — resolve_profile_id
    понимает оба). Браузер не закрываем: профиль должен остаться залогиненным.
    """
    def log(msg: str) -> None:
        if verbose:
            print(msg)

    profile_ref = account.get("profile_id") or account.get("name")
    log(f"→ Профиль: {profile_ref}")
    profile_id = undetectable.resolve_profile_id(profile_ref)

    log("→ Запускаю профиль в Undetectable...")
    start_data = undetectable.start_profile(profile_id)
    endpoint = undetectable.cdp_endpoint(start_data)
    log(f"→ Браузер поднят, подключаюсь по CDP: {endpoint}")

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(endpoint)
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        page = context.pages[0] if context.pages else context.new_page()

        log("→ Захожу в VK...")
        return ensure_logged_in(context, page, account["vk_login"], account["vk_password"])


def main() -> None:
    profile_ref = sys.argv[1] if len(sys.argv) > 1 else None
    account = load_account(profile_ref)

    result = login_account(account, verbose=True)
    print(RESULT_MESSAGES.get(result, result))
    print("→ Готово. Профиль остаётся открытым и залогиненным.")


if __name__ == "__main__":
    main()
