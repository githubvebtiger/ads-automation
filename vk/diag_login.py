"""Диагностика формы входа VK ID в реальном профиле (для отладки автоматизации).

Запуск на сервере (где Undetectable + профили):
    python -m vk.diag_login "1.1.1 Егор Юрьевич"

Ничего не логинит и не создаёт: открывает профиль, идёт на vk.com, снимает
структуру страницы (фреймы, кнопки, заголовки, флаги детекта автоматизации),
пробует кликнуть «Other sign-in options» и снимает, что появилось. Итог пишет в
logs/diag_<имя>.txt (+ скриншоты diag_*.png). Профиль в конце закрывает.

Цель — понять, ПОЧЕМУ бот не доходит до формы входа: форма в iframe? VK детектит
автоматизацию? клик не долетает? По дампу видно, что чинить.
"""

import sys
import time

from playwright.sync_api import sync_playwright

from vk import main
from core import undetectable
from vk.vk_login import (OTHER_OPTIONS_SELECTORS, LOGIN_SELECTORS,
                      SIGNIN_MARK_SELECTORS, VK_HOME_URL)
from core.paths import ROOT

LOGS = ROOT / "logs"
LOGS.mkdir(exist_ok=True)

_lines = []


def out(msg=""):
    print(msg)
    _lines.append(str(msg))


def _account(name):
    """Берём аккаунт из БД (нужны cloud_id/name для резолва профиля)."""
    try:
        from core import db
        with db.connect() as conn:
            acc = db.get_account(conn, name)
        if acc:
            return acc
    except Exception as e:
        out(f"(БД недоступна: {e})")
    return {"name": name}


def _dump_frames(page, header):
    out("")
    out("=" * 70)
    out(header)
    out("=" * 70)
    frames = page.frames
    out(f"ВСЕГО ФРЕЙМОВ: {len(frames)} (если >1 и форма в дочернем — это iframe!)")
    for i, fr in enumerate(frames):
        try:
            url = fr.url
        except Exception:
            url = "?"
        out(f"\n--- frame[{i}] url={url}")
        # заголовки
        for sel in ("h1", "h2", "h3"):
            try:
                for el in fr.query_selector_all(sel):
                    t = (el.inner_text() or "").strip().replace("\n", " ")
                    if t:
                        out(f"    HEADING: {t[:90]}")
            except Exception:
                pass
        # видимые кнопки
        try:
            for b in fr.query_selector_all("button"):
                try:
                    if b.is_visible():
                        t = (b.inner_text() or "").strip().replace("\n", " ")
                        out(f"    BUTTON: '{t[:70]}'")
                except Exception:
                    pass
        except Exception as e:
            out(f"    (кнопки не прочитать: {e})")
        # видимые ссылки с текстом
        try:
            for a in fr.query_selector_all("a"):
                try:
                    if a.is_visible():
                        t = (a.inner_text() or "").strip().replace("\n", " ")
                        if t:
                            out(f"    LINK: '{t[:70]}'")
                except Exception:
                    pass
        except Exception:
            pass
        # поля ввода
        try:
            for inp in fr.query_selector_all("input"):
                try:
                    if inp.is_visible():
                        typ = inp.get_attribute("type") or ""
                        nm = inp.get_attribute("name") or ""
                        ph = inp.get_attribute("placeholder") or ""
                        out(f"    INPUT: type={typ} name={nm} placeholder='{ph[:40]}'")
                except Exception:
                    pass
        except Exception:
            pass


def _dump_detection(page):
    out("")
    out("=" * 70)
    out("ФЛАГИ ДЕТЕКТА АВТОМАТИЗАЦИИ (top frame)")
    out("=" * 70)
    try:
        d = page.evaluate(
            "() => ({"
            " webdriver: navigator.webdriver,"
            " hasChrome: !!window.chrome,"
            " plugins: navigator.plugins.length,"
            " languages: navigator.languages,"
            " platform: navigator.platform,"
            " ua: navigator.userAgent"
            "})"
        )
        for k, v in d.items():
            out(f"  {k}: {v}")
        out("  (webdriver=true или plugins=0 — верный признак, что VK видит бота)")
    except Exception as e:
        out(f"  не смог прочитать: {e}")


def _find_other_options(page):
    """Ищем кнопку «Other sign-in options» во ВСЕХ фреймах."""
    out("")
    out("=" * 70)
    out("ПОИСК «Other sign-in options» ПО ФРЕЙМАМ")
    out("=" * 70)
    found = None
    for i, fr in enumerate(page.frames):
        for sel in OTHER_OPTIONS_SELECTORS:
            try:
                el = fr.query_selector(sel)
                if el and el.is_visible():
                    out(f"  НАЙДЕНА в frame[{i}] по селектору: {sel}")
                    if found is None:
                        found = (fr, el)
            except Exception:
                pass
    if found is None:
        out("  НЕ НАЙДЕНА ни в одном фрейме нашими селекторами "
            "(значит наш клик и не мог сработать).")
    return found


def run(name):
    acc = _account(name)
    out(f"Аккаунт: {acc.get('name')}  (cloud_id={acc.get('cloud_id')})")
    pid = main.resolve_account_profile_id(acc)
    if not pid:
        out("Профиль не найден в Undetectable по cloud_id/name/profile_id — стоп.")
        return
    out(f"profile_id={pid}. Запускаю профиль...")
    start = undetectable.start_profile(pid)
    endpoint = undetectable.cdp_endpoint(start)
    out(f"CDP endpoint: {endpoint}")

    try:
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(endpoint, timeout=60000)
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            page = context.pages[0] if context.pages else context.new_page()

            page.goto(VK_HOME_URL, wait_until="domcontentloaded")
            time.sleep(4)
            try:
                page.screenshot(path=str(LOGS / "diag_01_landing.png"))
            except Exception:
                pass

            _dump_detection(page)
            _dump_frames(page, "СТАРТОВЫЙ ЭКРАН (до кликов)")

            found = _find_other_options(page)
            if found:
                fr, el = found
                out("\nКликаю «Other sign-in options» и жду 4с...")
                for attempt in ("click", "force", "js"):
                    try:
                        if attempt == "click":
                            el.click(timeout=4000)
                        elif attempt == "force":
                            el.click(force=True, timeout=4000)
                        else:
                            el.evaluate("e => e.click()")
                        out(f"  клик способом '{attempt}' — ок")
                        break
                    except Exception as e:
                        out(f"  клик '{attempt}' не удался: {e}")
                time.sleep(4)
                try:
                    page.screenshot(path=str(LOGS / "diag_02_after_click.png"))
                except Exception:
                    pass
                _dump_frames(page, "ПОСЛЕ КЛИКА «Other sign-in options»")
                # что из наших login-селекторов теперь видно
                out("")
                out("Проверка наших селекторов после клика:")
                for i, f2 in enumerate(page.frames):
                    for sel in LOGIN_SELECTORS + SIGNIN_MARK_SELECTORS:
                        try:
                            e2 = f2.query_selector(sel)
                            if e2 and e2.is_visible():
                                out(f"  frame[{i}] видит: {sel}")
                        except Exception:
                            pass
    finally:
        try:
            undetectable.stop_profile_verified(pid)
        except Exception:
            try:
                undetectable.stop_profile(pid)
            except Exception:
                pass
        report = LOGS / f"diag_{name}.txt"
        try:
            report.write_text("\n".join(_lines), encoding="utf-8")
            out(f"\nОтчёт сохранён: {report}")
        except Exception as e:
            out(f"не смог сохранить отчёт: {e}")


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else None
    if not target:
        out("Укажи имя аккаунта: python -m vk.diag_login \"1.1.1 Егор Юрьевич\"")
        sys.exit(1)
    run(target)
