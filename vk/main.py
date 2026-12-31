"""Точка входа MVP: запустить профиль Undetectable и залогинить его в VK.

Использование:
    python -m vk.main                 # первый аккаунт из accounts.json
    python -m vk.main "Имя профиля"   # конкретный профиль (по имени или ID)

Требования:
    * программа Undetectable запущена, Local API доступен (127.0.0.1:25325);
    * нужный профиль существует в общих папках;
    * установлен Playwright:  pip install -r requirements.txt && playwright install chromium
"""

import json
import logging
import os
import sys
import time

# На Windows консоль часто в cp1251 — принудительно выводим в UTF-8,
# иначе стрелки/эмодзи в сообщениях роняют скрипт с UnicodeEncodeError.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

from playwright.sync_api import sync_playwright

from core import cookie_convert, undetectable
from vk.vk_login import VkLoginResult, ensure_logged_in
from core.paths import ROOT

ACCOUNTS_FILE = ROOT / "accounts.json"
_log = logging.getLogger("vkbot.login")     # logs\\bot.log: вывод print у службы пропадает

# Таймаут подключения к браузеру профиля по CDP (сек). Зависший/битый профиль
# не должен держать слот волны 3 минуты (дефолт Playwright = 180с) — отсекаем раньше.
CDP_TIMEOUT_SEC = int(os.environ.get("VK_CDP_TIMEOUT_SEC", "60"))

# Антик не ответил на запуск вовремя, но мог его выполнить: столько ждём окно, чтобы
# закрыть. Иначе оно висело бы до метёлки рядом со следующими входами.
LATE_START_SEC = 60

# Закрывать профиль после входа (сессия хранится в профиле). Включено по умолчанию,
# чтобы открытые браузеры не копились на сервере. Отключить: VK_CLOSE_AFTER_LOGIN=0.
CLOSE_AFTER_LOGIN = os.environ.get("VK_CLOSE_AFTER_LOGIN", "1") == "1"

# Тип прокси аккаунтов (http/socks5) — нужен Rucaptcha, чтобы решать капчу с того
# же IP. Берётся из accounts.json (ключ proxy_type) или из окружения.
DEFAULT_PROXY_TYPE = os.environ.get("VK_PROXY_TYPE", "http")

# Человекочитаемые подписи к результатам входа.
RESULT_MESSAGES = {
    VkLoginResult.ALREADY: "✅ Уже был залогинен (сессия в профиле жива)",
    VkLoginResult.LOGGED_IN: "✅ Успешно залогинился",
    VkLoginResult.NEEDS_2FA: "⚠️  Требуется SMS/подтверждение — в MVP не обрабатывается",
    VkLoginResult.FLOOD: "⏳ VK ограничил частые попытки входа (flood control) — подожди и повтори позже",
    VkLoginResult.CAPTCHA: "🧩 VK показал капчу и решить её не удалось — нужен ручной вход (смотри скриншоты в logs/)",
    VkLoginResult.NO_ACCOUNT: "🚫 VK не нашёл аккаунт (ушёл на регистрацию) — проверь логин/пароль",
    VkLoginResult.WRONG_PASSWORD: "🔑 Неверный пароль VK ID — проверь креды аккаунта",
    VkLoginResult.BLOCKED: "⛔ VK заблокировал страницу («страница взломана») — нужна разморозка вручную",
    "bad_proxy": "🔌 Прокси не отвечает — замени прокси",
    VkLoginResult.FAILED: "❌ Не удалось войти (смотри скриншоты в logs/)",
    # Батч-статус (не VkLoginResult): профиль не найден в Undetectable.
    "skipped_not_found": "⏭️  Профиль не найден в Undetectable (не создан/не в облаке) — пропущен",
}


def load_accounts() -> list[dict]:
    """Аккаунты из accounts.json. proxy_type в файле задаётся один раз на всех —
    раскладываем его по аккаунтам, чтобы дальше по коду аккаунт был
    самодостаточным (как строка из БД)."""
    data = json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))
    accounts = data["accounts"]
    file_proxy_type = data.get("proxy_type")
    if file_proxy_type:
        for acc in accounts:
            acc.setdefault("proxy_type", file_proxy_type)
    return accounts


def load_account(profile_ref: str | None) -> dict:
    accounts = load_accounts()
    if not accounts:
        sys.exit("В accounts.json нет ни одного аккаунта.")
    if profile_ref is None:
        return accounts[0]
    # Сопоставляем с profile_id ИЛИ name — как обещает докстринг («по имени или ID»).
    for acc in accounts:
        if profile_ref in (acc.get("profile_id"), acc.get("name")):
            return acc
    sys.exit(f"Аккаунт '{profile_ref}' не найден в accounts.json (искал по profile_id и name).")


def resolve_account_profile_id(account: dict) -> str | None:
    """Портабельный поиск профиля в текущем Undetectable.

    ВАЖНО: profile_id в accounts.json — это ЛОКАЛЬНЫЙ id машины, и на другом
    ПК/VPS он не совпадает (у облачного профиля там другой id, но тот же cloud_id
    и name). Поэтому ищем по портабельным идентификаторам в порядке
    cloud_id → name → profile_id. Возвращает реальный id или None, если не найден.
    """
    for ref in (account.get("cloud_id"), account.get("name"), account.get("profile_id")):
        if not ref:
            continue
        try:
            return undetectable.resolve_profile_id(ref)
        except undetectable.UndetectableError:
            continue
    return None


def _close_late(profile_id: str, wait: float) -> None:
    """Запуск кончился ошибкой, а окно могло открыться — тогда закрываем: оно наше (перед
    запуском профиль был закрыт). Не бросает."""
    until = time.monotonic() + wait
    while not undetectable.is_started(profile_id):
        if time.monotonic() >= until:
            return
        time.sleep(3)
    try:
        if undetectable.stop_profile_verified(profile_id):
            _log.warning("профиль %s открылся с опозданием — закрыт", profile_id)
            undetectable.release_lock(profile_id)
        else:
            _log.warning("профиль %s открылся с опозданием и не закрылся", profile_id)
    except Exception as exc:
        _log.warning("профиль %s после сбоя запуска: %s", profile_id, type(exc).__name__)


def login_account(account: dict, verbose: bool = False, profile_id: str | None = None,
                  close_after: bool | None = None) -> str:
    """Запускает профиль аккаунта и логинит его в VK. Возвращает VkLoginResult.*

    profile_id можно передать готовым (например, из батча); иначе ищем портабельно
    через resolve_account_profile_id.

    close_after — закрывать ли профиль после входа. Кука сессии хранится В профиле,
    поэтому браузер можно гасить — при повторном открытии будет «уже залогинен».
    Это критично для пачек/24-7: иначе открытые браузеры копятся и кладут сервер.
    None → берём из VK_CLOSE_AFTER_LOGIN (по умолчанию закрываем). Интерактивный
    `python -m vk.main` передаёт False, чтобы окно осталось открытым для осмотра.
    """
    if close_after is None:
        close_after = CLOSE_AFTER_LOGIN

    def log(msg: str) -> None:
        if verbose:
            print(msg)

    if profile_id is None:
        profile_id = resolve_account_profile_id(account)
    if profile_id is None:
        label = account.get("name") or account.get("cloud_id") or account.get("profile_id")
        raise undetectable.UndetectableError(
            f"Профиль для аккаунта '{label}' "
            f"не найден в Undetectable (искал по cloud_id/name/profile_id)."
        )

    log(f"→ Профиль: {account.get('name') or profile_id} (id {profile_id})")
    # Профиль, зависший в «Started» после прошлой неудачи, отдаёт при повторном
    # входе битый браузер (или «уже запущен» с мёртвым CDP) — вход не проходит,
    # пока метёлка/рестарт его не погасят. Гасим сами ПЕРЕД входом, чтобы каждая
    # попытка шла с чистого браузера. Только в автоматическом пути (close_after):
    # интерактивный `python -m vk.main` намеренно цепляется к уже открытому окну.
    if close_after and undetectable.is_started(profile_id):
        log("→ Профиль был запущен — останавливаю перед входом (свежий старт).")
        undetectable.stop_profile_verified(profile_id)
    elif close_after and undetectable.lost_browser(profile_id):
        undetectable.close_browser(profile_id)      # антик падал и окна не помнит
        if undetectable.lost_browser(profile_id):
            raise undetectable.UndetectableError(
                "прежнее окно профиля не закрылось — закройте его на сервере")
    if close_after:
        # Замок (Locked) — профиль открыт на другом компьютере или ещё пишется в облако.
        # Ждём, но сами не снимаем: у того, кто в нём работает, сессия не сохранилась бы
        # («The profile status must be Locked»). Зависший замок снимает человек.
        if undetectable.wait_unlocked(profile_id) == "locked":
            raise undetectable.ProfileLockedError(
                "профиль открыт на другом компьютере или завис замок (Profile is locked)")
    # Куки (если загружены на аккаунт) кладём в профиль ПЕРЕД стартом — тогда он
    # откроется уже залогиненным. Раньше их досылали пачкой при загрузке на сайте,
    # и 30+ файлов вешали панель; здесь досылка распределяется по очереди входа.
    # Только куки ТЕКУЩЕГО логина аккаунта: куки прежнего (аккаунту выдали новые
    # креды) открыли бы профиль в старом, часто забаненном аккаунте (db.cookies_usable).
    from core import db
    parsed = db.cookies_to_inject(account)
    injected_sids: set[str] = set()     # remixsid, которые подложили из базы
    if parsed is None and (account.get("cookies") or "").strip():
        if "cookies_login" in account and not db.cookies_usable(account):
            log("→ Куки в базе не от текущего логина — не кладу, вход по паролю.")
        else:
            log("→ Куки в базе не читаются (битый JSON/пусто) — вход по паролю.")
    if parsed:
        try:
            undetectable.set_cookies(profile_id, parsed)
            injected_sids = cookie_convert.session_ids(parsed)
            log("→ Куки загружены в профиль (вход без пароля).")
        except Exception as exc:
            log(f"→ Не удалось положить куки в профиль: {exc}")
    log("→ Запускаю профиль в Undetectable...")
    t0 = time.perf_counter()
    try:
        start_data = undetectable.start_profile(profile_id)
    except undetectable.ProfileLockedError:
        raise                               # открыт не у нас
    except undetectable.UndetectableError as exc:
        no_answer = isinstance(exc, undetectable.UndetectableTransportError)
        if close_after and not (no_answer and exc.not_sent):
            _close_late(profile_id, LATE_START_SEC if no_answer else 0)
        raise
    if close_after:                         # иначе окно оставляют человеку
        undetectable.remember_browser(profile_id, start_data, account.get("name") or "")
    endpoint = undetectable.cdp_endpoint(start_data)
    t_start = time.perf_counter() - t0
    log(f"→ Браузер поднят за {t_start:.1f}s, подключаюсь по CDP: {endpoint}")

    try:
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(endpoint, timeout=CDP_TIMEOUT_SEC * 1000)
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            page = context.pages[0] if context.pages else context.new_page()

            log("→ Захожу в VK...")
            t1 = time.perf_counter()
            tag = account.get("name") or str(profile_id)

            def _dead_session(sids):
                # VK не пустил по кукам сессии. Если среди них подложенная нами из базы —
                # помечаем аккаунт: после входа воркер снимет куки из базы, иначе каждый
                # следующий вход снова затирал бы свежую сессию профиля мёртвой кукой.
                # Протухла собственная кука профиля — куки в базе ни при чём.
                if set(sids) & injected_sids:
                    account["cookies_dead"] = True
                    log("→ Куки сессии из базы протухли — вход по паролю.")

            result = ensure_logged_in(context, page, account["vk_login"],
                                      account["vk_password"], tag=tag,
                                      proxy=account.get("proxy"),
                                      proxy_type=account.get("proxy_type")
                                      or DEFAULT_PROXY_TYPE,
                                      on_dead_session=_dead_session)
            t_login = time.perf_counter() - t1
            log(f"→ Вход в VK занял {t_login:.1f}s (старт профиля {t_start:.1f}s), итог: {result}")
            return result
    finally:
        if close_after:
            try:
                if undetectable.stop_profile_verified(profile_id):
                    log("→ Профиль закрыт (сессия сохранена в профиле).")
                else:
                    # пишем всегда (не только verbose) — это риск утечки браузера
                    _log.warning("профиль %s не остановился — окно могло остаться открытым",
                                 profile_id)
            except Exception as exc:
                _log.warning("профиль %s: сбой остановки: %s", profile_id, type(exc).__name__)
            # Замок после остановки: ждём, пока антик допишет профиль в облако и снимет
            # его сам, зависший снимаем — иначе профиль никто не откроет. best-effort.
            try:
                if undetectable.release_lock(profile_id):
                    log("→ Профиль свободен.")
            except Exception:
                pass


def main() -> None:
    profile_ref = sys.argv[1] if len(sys.argv) > 1 else None
    account = load_account(profile_ref)

    # Интерактивный запуск: окно оставляем открытым, чтобы можно было осмотреть.
    result = login_account(account, verbose=True, close_after=False)
    print(RESULT_MESSAGES.get(result, result))
    print("→ Готово. Профиль остаётся открытым и залогиненным.")


if __name__ == "__main__":
    main()
