# Read-only recon: VK interface language and the page ID check.
# Opens one antik profile, looks at the feed, the VK ID "personal data" form and
# vk.ru/settings, opens the language window and closes it WITHOUT choosing anything.
# Nothing is saved. Prints only lengths, yes/no and interface labels, never the IDs.
# Output: data/vk_lang_recon.txt
#
#   python ops\vk_lang_recon.py "1.1.1"        - profile by its number
#   python ops\vk_lang_recon.py "9.1.5" 2      - number from the list if there are several
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "ops"))

import check_vk       # noqa: E402
import undetectable   # noqa: E402

OUT = ROOT / "data" / "vk_lang_recon.txt"
LINES = []
# "language" in the languages a VK account may be set to
LANG = re.compile("\u044f\u0437\u044b\u043a|language|\u043c\u043e\u0432\u0430|\u0442\u0456\u043b|"
                  "dil\\b|sprache|langue|idioma|lingua|j\u0119zyk|\u0442\u0456\u043b\u0456|ng\u00f4n ng\u1eef", re.I)
PERSONAL_URL = "https://id.vk.ru/account/#/personal"
# "change" in the same languages; only such a control is ever clicked
CHANGE = re.compile("\u0438\u0437\u043c\u0435\u043d\u0438\u0442\u044c|change|"
                    "\u0437\u043c\u0456\u043d\u0438\u0442\u0438|\u00e4ndern|modifier|cambiar|"
                    "modifica|zmie\u0144|de\u011fi\u015ftir|\u04e9\u0437\u0433\u0435\u0440\u0442\u0443|"
                    "thay \u0111\u1ed5i", re.I)


def say(s=""):
    LINES.append(str(s))
    print(s, flush=True)


def cut(s, n=50):
    return " ".join(str(s or "").split())[:n]


def go(page, url):
    say("")
    say("=" * 70)
    say(f"open {url}")
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
    except Exception as exc:
        say(f"  goto failed: {exc.__class__.__name__}")
    page.wait_for_timeout(4000)


def visible_texts(loc, n=12, w=40):
    out = []
    for it in loc.all()[:n * 3]:
        try:
            if it.is_visible():
                out.append(cut(it.inner_text(timeout=1500), w))
        except Exception:
            continue
        if len(out) >= n:
            break
    return out


def labels(loc, n=12):
    out = []
    for it in loc.all()[:n]:
        try:
            out.append(cut(it.get_attribute("aria-label") or it.get_attribute("placeholder") or "", 40))
        except Exception:
            out.append("?")
    return out


def lang_state(page):
    try:
        st = page.evaluate("""() => ({
            html: document.documentElement.lang || '',
            vk_lang: (window.vk && window.vk.lang !== undefined) ? String(window.vk.lang) : '-',
            nav: navigator.language || '',
            cookies: document.cookie.split(';').map(s => s.trim())
                     .filter(s => /lang/i.test(s.split('=')[0])).join('; ')})""")
        say(f"  html lang: {st['html']!r}; window.vk.lang: {st['vk_lang']}; "
            f"browser: {st['nav']!r}; lang cookies: {st['cookies'] or '-'}")
    except Exception as exc:
        say(f"  language state: error {exc.__class__.__name__}")


def id_check(page, panel):
    uid = ""
    try:
        uid = page.evaluate("() => (window.vk && window.vk.id) ? String(window.vk.id) : ''") or ""
    except Exception as exc:
        say(f"  window.vk.id: error {exc.__class__.__name__}")
    say(f"  window.vk.id: {len(uid)} chars, digits only: {uid.isdigit()}, "
        f"same as panel: {bool(uid) and uid == panel}")
    try:
        btn = page.locator("[data-testid=header-profile-menu-button]")
        href = btn.first.get_attribute("href", timeout=3000) if btn.count() else None
        tail = (href or "").rstrip("/").rsplit("/", 1)[-1].lower()
        kind = ("none" if not href else "id+digits" if re.fullmatch(r"id\d+", tail)
                else "short name" if tail else "empty")
        say(f"  header profile link: {kind}, same as panel: "
            f"{bool(tail) and tail in (panel, 'id' + panel)}")
    except Exception as exc:
        say(f"  header profile link: error {exc.__class__.__name__}")
    try:
        ids = vk_edit_script.session_ids(page)
        say(f"  what the edit script reads: {len(ids)} value(s), panel ID among them: {panel in ids}")
    except Exception as exc:
        say(f"  session_ids: error {exc.__class__.__name__}")


def dialog_dump(page, title):
    dlg = page.get_by_role("dialog")
    say(f"  -- {title}: dialogs {dlg.count()}")
    for i in range(min(dlg.count(), 3)):
        d = dlg.nth(i)
        try:
            if not d.is_visible():
                continue
            say(f"    dialog {i}: buttons {visible_texts(d.get_by_role('button'))}")
            for role in ("radio", "option", "link", "listitem"):
                c = d.get_by_role(role).count()
                if c:
                    say(f"    dialog {i}: {role} x{c}: {visible_texts(d.get_by_role(role), 15, 30)}")
            for line in d.aria_snapshot().splitlines()[:40]:
                say("      | " + line[:110])
        except Exception as exc:
            say(f"    dialog {i}: error {exc.__class__.__name__}")


def settings_language(page):
    go(page, "https://vk.ru/settings")
    lang_state(page)
    try:
        snap = page.locator("body").aria_snapshot()
    except Exception as exc:
        say(f"  aria snapshot: error {exc.__class__.__name__}")
        return
    lines = snap.splitlines()
    hits = [i for i, l in enumerate(lines) if LANG.search(l)]
    say(f"  lines that mention language: {len(hits)}")
    for i in hits[:4]:
        for l in lines[max(0, i - 3):i + 6]:
            say("      | " + l[:110])
        say("      | ...")
    row = page.get_by_text(LANG).first
    if not page.get_by_text(LANG).count():
        say("  no language text on the page; headings, buttons and links of the page:")
        for l in [l for l in lines if re.match(r"\s*- (heading|button|link|tab)", l)][:70]:
            say("      | " + l[:110])
        return
    box = row.locator("xpath=ancestor::*[.//button or .//a[@href]][1]")
    if not box.count():
        say("  no button next to the language text")
        return
    btns = box.first.locator("button, a[href]")
    say(f"  controls next to it: {visible_texts(btns, 6)}")
    try:
        size = len(box.first.inner_text(timeout=2000))
    except Exception:
        size = 9999
    # click only a small "change" control right next to the language text: a big block
    # could hold anything (even "delete page"), so then we only report
    change = btns.filter(has_text=CHANGE)
    if size > 200 or not change.count():
        say(f"  not clicking: block text {size} chars, 'change' controls {change.count()}")
        return
    try:
        change.first.click(timeout=5000)
        page.wait_for_timeout(2500)
        say(f"  url after click: {cut(page.url.split('?')[0], 60)}")
        dialog_dump(page, "language window")
    except Exception as exc:
        say(f"  click: error {exc.__class__.__name__}: {cut(exc, 80)}")
    for _ in range(3):
        page.keyboard.press("Escape")
        page.wait_for_timeout(600)
    say("  closed with Escape, nothing chosen")


def cookie_test(context, page):
    """Does the remixlang cookie alone switch the interface to Russian (0)?
    The browser cookie is put back afterwards; the account setting is not touched."""
    say("")
    say("=" * 70)
    say("cookie test: remixlang=0 for vk.ru, then back")
    old = [c for c in context.cookies("https://vk.ru") if c["name"] == "remixlang"]
    try:
        context.add_cookies([{"name": "remixlang", "value": "0", "domain": ".vk.ru", "path": "/"}])
        go(page, "https://vk.ru/feed")
        lang_state(page)
        go(page, PERSONAL_URL)
        page.wait_for_timeout(4000)
        lang_state(page)
        say(f"  textboxes: {labels(page.get_by_role('textbox'))}")
    except Exception as exc:
        say(f"  cookie test: error {exc.__class__.__name__}: {cut(exc, 80)}")
    finally:
        try:
            if old:
                c = old[0]
                context.add_cookies([{k: c[k] for k in ("name", "value", "domain", "path")
                                      if k in c}])
            else:
                context.clear_cookies(name="remixlang")
            say(f"  cookie put back: {old[0]['value'] if old else 'removed'}")
        except Exception as exc:
            say(f"  cookie put back: error {exc.__class__.__name__}")


def recon(context, page):
    verdict, detail = ORIG_LOOK(context, page)
    say(f"feed check: {verdict} {detail}")
    lang_state(page)
    id_check(page, PANEL_ID)
    if verdict != check_vk.ALIVE:
        return verdict, detail
    go(page, PERSONAL_URL)
    try:
        page.get_by_role("textbox").first.wait_for(state="visible", timeout=20000)
    except Exception:
        say("  no textbox in 20s")
    say(f"  url: {cut(page.url, 70)}")
    lang_state(page)
    say(f"  textboxes: {labels(page.get_by_role('textbox'))}")
    say(f"  comboboxes: {labels(page.get_by_role('combobox'))}")
    say(f"  buttons: {visible_texts(page.get_by_role('button'))}")
    settings_language(page)
    cookie_test(context, page)
    return verdict, "lang recon done"


ORIG_LOOK = check_vk.look
PANEL_ID = ""


def load(name: str, path: Path):
    """There are two vk_edit.py (root and ops), so both are loaded by path, not by name."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


vk_edit_root = load("vk_edit_root", ROOT / "vk_edit.py")          # norm_vk_id: how the panel reads the ID
vk_edit_script = load("vk_edit_script", ROOT / "ops" / "vk_edit.py")   # session_ids: what the edit script reads


def panel_id(raw: str) -> str:
    return vk_edit_root.norm_vk_id(raw)


def main():
    global PANEL_ID
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if len(sys.argv) < 2:
        sys.exit('usage: python ops\\vk_lang_recon.py "<profile number>" [number from the list]')
    # the RDP console turns Cyrillic into "?", so the number alone ("1.1.1") is enough
    want = undetectable.norm_name(sys.argv[1])
    profs = [p for p in undetectable.list_profiles() if isinstance(p, dict)]
    found = [p for p in profs if undetectable.norm_name(p.get("name")) == want]
    if not found:
        found = [p for p in profs
                 if undetectable.norm_name(p.get("name")).startswith(want + " ")]
    if len(found) > 1 and len(sys.argv) > 2:
        pick = sys.argv[2]
        found = [p for i, p in enumerate(found, 1) if pick in (str(i), str(p.get("id")))]
    if len(found) != 1:
        for i, p in enumerate(found, 1):
            print(f"  {i}: {p.get('name')} | folder {undetectable._folder_of(p) or '-'}"
                  f" | {p.get('status') or '-'}")
        sys.exit(f"profiles found: {len(found)} - run again with the number from the list, "
                 'e.g.: python ops\\vk_lang_recon.py "9.1.5" 1')
    prof = found[0]
    with sqlite3.connect(ROOT / "data" / "ads.db") as c:
        r = c.execute("select vk_id from accounts where profile_id=?", (str(prof["id"]),)).fetchone()
    PANEL_ID = panel_id((r or [""])[0] or "")
    why = check_vk.busy_reason(str(prof["id"]), prof.get("name") or "", prof.get("cloud_id") or "")
    if why:
        sys.exit("busy, not opening: " + why)
    say(f"profile: {prof.get('name')}")
    say(f"panel ID: {len(PANEL_ID)} chars" if PANEL_ID else "panel ID: none for this profile")
    check_vk.look = recon
    try:
        say(f"result: {check_vk.check(prof)}")
    finally:
        OUT.write_text("\n".join(LINES), encoding="utf-8")
        print(f"\nsaved to {OUT}")


if __name__ == "__main__":
    main()
