"""Правка одного профиля VK в антике: имя и фамилия, пол, дата рождения, город, фото.

Запускает vk_edit.Runner (сайт). Задание — одна строка JSON в stdin:
    {"name", "profile_id", "cloud_id", "vk_id", "steps": [...],
     "first", "last", "sex": "m"|"f", "bday": "ДД.ММ.ГГГГ", "city", "photo": путь}
Ответ — одна строка JSON в stdout (последняя):
    {"status": ok|partial|failed|skipped, "stage": preflight|steps, "message",
     "done": [...], "pending": [...], "failed": {шаг: причина}, "state", "halt"}

Порядок: профиль открывается так же бережно, как в ops/check_vk.py (занятые не
трогаем, бронь от метёлки бота ставим, окно закрываем сами). Дальше лента — вход
есть, и ID страницы совпадает с панелью; только потом правки. stage=preflight —
аккаунт не тронут; steps — что-то уже могли поменять.

Где что лежит (разведка на живом профиле, 2026-12):
* имя, фамилия, пол, дата рождения — id.vk.ru «Мои данные»: поля «Введите имя» и
  «Введите фамилию», выпадающие списки «Пол» и три списка даты (день, месяц, год),
  одна кнопка «Сохранить» (неактивна, пока ничего не поменяли);
* город — vk.ru/edit/contacts, список data-testid=profile-edit-contacts-city и
  кнопка data-testid=profile-edit-save-button; подсказка — «Киров» и строкой ниже
  «Кировская область», одноимённых городов несколько;
* фото — своя страница vk.ru/id…, меню аватарки (#profile_avatar_<id>) → «Изменить
  фото». Кнопка «Загрузить фото» на странице — это альбом, её не трогаем.
* язык — vk.ru/settings, строка «Язык» и её кнопка «Изменить» → окно выбора, у
  «Русского» onclick Language.changeLang(this, 0, …). Язык хранится в настройках
  аккаунта: пока там другой язык, кука remixlang его не меняет, VK тут же ставит свой.
  Шаги ищут поля по русским подписям, поэтому не русский VK сначала переключаем (ensure_russian).
Если VK что-то переставит, шаг упадёт с причиной, а снимок и список полей страницы
лягут в logs/vk_edit/ — по ним шаг и чинят.
"""

import json
import random
import re
import sys
import time
import traceback
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "ops"))

import check_vk       # noqa: E402
from core import undetectable   # noqa: E402
from vk import vk_login       # noqa: E402
from tg.tg_lock import ProcessLock  # noqa: E402

PERSONAL_URL = "https://id.vk.ru/account/#/personal"
CONTACTS_URL = "https://vk.ru/edit/contacts"
PAGE_URL = "https://vk.ru/id{uid}"
SETTINGS_URL = "https://vk.ru/settings"
PRIVACY_URL = "https://vk.ru/settings?act=privacy"
RU_LANG = 0          # window.vk.lang русского
# подпись строки «Язык» в настройках на разных языках. Строка должна НАЧИНАТЬСЯ с этого
# слова: «Фильтр нецензурной лексики» (во вьетнамском там тоже «ngôn ngữ») не подходит
LANG_HEAD = (r"^(язык|language|мова|ngôn ngữ|sprache|langue|idioma|lingua|język|dil|til|тіл)"
             r"(\s|:|$)")
# кнопка сразу за подписью «Язык», в той же небольшой строке. Большой блок не берём:
# рядом в настройках есть и «удалить страницу»
FIND_LANG_BTN = """(pat) => { const rx = new RegExp(pat, 'i');
  const own = e => [...e.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent).join(' ').trim();
  const el = [...document.querySelectorAll('body *')].find(e => e.offsetParent && rx.test(own(e)));
  if (!el) return 'нет строки «Язык»';
  let row = el.parentElement, btn = null;
  while (row && row !== document.body) {
    btn = [...row.querySelectorAll('button, [role=button]')]
      .find(x => x.offsetParent && (el.compareDocumentPosition(x) & Node.DOCUMENT_POSITION_FOLLOWING));
    if (btn) break;
    row = row.parentElement; }
  if (!btn) return 'у строки «Язык» нет кнопки';
  if ((row.innerText || '').trim().length > 200) return 'строка «Язык» не узнана';
  btn.setAttribute('data-vke-lang', '1');
  return ''; }"""
# «Русский» в окне выбора: по коду языка 0, не по тексту
# В новом оформлении VK (2026-12) окно другое — тогда пункт с текстом ровно «Русский»
# в открытом окне
FIND_RU = r"""() => { document.querySelectorAll('[data-vke-ru],[data-vke-en]').forEach(e => {
    e.removeAttribute('data-vke-ru'); e.removeAttribute('data-vke-en'); });
  const langs = [...document.querySelectorAll('[onclick*="changeLang"]')].filter(e => e.offsetParent);
  let a = langs.find(e => /changeLang\(\s*this\s*,\s*0\s*[,)]/.test(e.getAttribute('onclick')));
  // «Русский» уже отмечен (у отмеченного нет onclick), а страница на другом языке
  // (3.1.2, 2026-12): отмечаем English — через него и обратно
  const sel = document.querySelector('.language_box_row_selected');
  if (!a && sel && sel.offsetParent && (sel.innerText || '').trim() === 'Русский') {
    const en = langs.find(e => /changeLang\(\s*this\s*,\s*3\s*[,)]/.test(e.getAttribute('onclick')));
    if (!en) return false;
    en.setAttribute('data-vke-en', '1');
    return 'selected'; }
  if (!a) {
    const own = e => [...e.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent).join(' ').trim();
    const boxes = [...document.querySelectorAll('[role=dialog], [role=listbox], [role=menu], [class*="popup" i], [class*="modal" i], [class*="box_layout"]')]
      .filter(b => b.offsetParent || b.getClientRects().length);
    for (const b of boxes) {
      a = [b, ...b.querySelectorAll('*')].find(e => (e.offsetParent || e.getClientRects().length) && own(e) === 'Русский');
      if (a) break; } }
  if (!a) return false;
  a.setAttribute('data-vke-ru', '1');
  return true; }"""
# Строка «Закрытый профиль» в Настройках → Приватность: подпись, а после неё — значение
# «Открытый»/«Закрытый», по нему жмут. Помечаем значение data-vke-priv.
FIND_PRIV = """() => { const own = e => [...e.childNodes].filter(n => n.nodeType === 3)
    .map(n => n.textContent).join(' ').replace(/\\s+/g, ' ').trim();
  const shown = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  // подпись строки: «Закрытый профиль» (так сейчас), раньше VK писал «Тип профиля»
  const el = [...document.querySelectorAll('body *')].find(e => shown(e) &&
    /^(закрытый профиль|тип профиля)$/i.test(own(e)));
  if (!el) return {why: 'нет строки «Закрытый профиль»'};
  const is = x => /^(открытый|закрытый)$/i.test((x.innerText || '').trim());
  let row = el.parentElement, val = null;
  while (row && row !== document.body) {
    const c = [...row.querySelectorAll('*')].filter(x => shown(x) && is(x) &&
      (el.compareDocumentPosition(x) & Node.DOCUMENT_POSITION_FOLLOWING));
    // жмём саму ссылку/кнопку, а не широкий блок вокруг: середина блока может быть пустой
    val = c.find(x => x.matches('a, button, [role=button], [onclick], [tabindex]')) ||
      c.find(x => ![...x.children].some(is));
    if (val) break;
    row = row.parentElement; }
  if (!val) return {why: 'у строки «Закрытый профиль» нет значения'};
  if ((row.innerText || '').trim().length > 200) return {why: 'строка «Закрытый профиль» не узнана'};
  document.querySelectorAll('[data-vke-priv]').forEach(e => e.removeAttribute('data-vke-priv'));
  val.setAttribute('data-vke-priv', '1');
  return {why: '', value: val.innerText.trim().toLowerCase()}; }"""
# Пункт «Закрытый» в открывшемся списке: единственный видимый элемент с этим текстом,
# кроме самого значения строки. Помечаем data-vke-privopt; ответ — сколько нашли.
FIND_PRIV_OPT = """() => { const mark = document.querySelector('[data-vke-priv]');
  const shown = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const is = e => (e.innerText || '').trim().toLowerCase() === 'закрытый';
  const c = [...document.querySelectorAll('body *')].filter(e => shown(e) && is(e) &&
    !(mark && (mark === e || mark.contains(e) || e.contains(mark))) && ![...e.children].some(is));
  if (c.length === 1) c[0].setAttribute('data-vke-privopt', '1');
  return c.length; }"""
# Подтверждение в окне VK после выбора «Закрытый» (если VK его покажет)
# голое «Закрыть» не берём: так подписан крестик окна
PRIV_OK = re.compile(r"^\s*(да\b.*|(вс[её] равно )?закрыть профиль|сделать закрытым|подтвердить|"
                     r"продолжить|сохранить)\s*$", re.I)
# окно «Закрытие профиля» VK (старое, без role=dialog): «Отмена» / «Всё равно закрыть профиль».
# Подпись однозначная — ищем кнопку по всей странице
PRIV_ANYWAY = re.compile(r"^\s*вс[её] равно закрыть профиль\s*$", re.I)
# вопрос браузера (confirm) после выбора «Закрытый»: соглашаемся только на него
PRIV_ASK = ("закрыт", "приватн")
DIAG_DIR = ROOT / "logs" / "vk_edit"
HOLD_MIN = 20
WAIT_MS = 20000
PHOTO_WAIT_MS = 45000       # столько ждём, пока VK загрузит фото и покажет кадр

STEPS = ("name", "sex", "bday", "city", "photo", "private")
STEP_TEXT = {"name": "имя", "sex": "пол", "bday": "дата рождения", "city": "город",
             "photo": "фото", "private": "закрытый профиль"}
PREFLIGHT_TEXT = {
    check_vk.LOGGED_OUT: "разлогинен — сначала обычный вход",
    check_vk.BANNED: "страница в бане",
    check_vk.PROXY: "прокси не работает",
    check_vk.UNCLEAR: "не понял, что открылось вместо ленты",
}
SAVED = ("сохранен", "изменения сохранены", "данные обновлены")
SAVED_TOAST = ("изменения сохранены", "данные обновлены")     # этому верим без перезагрузки
MODERATION = ("заявк", "на проверк", "модерац", "рассмотр")
TOO_OFTEN = ("слишком часто", "слишком много попыток", "too many")
# разовый сбой VK при сохранении: окно с крестиком и «ОК». Со второго раза проходит
GLITCH = ("что-то пошло не так", "что то пошло не так", "произошла ошибка")
GLITCH_TEXT = "VK ответил «Что-то пошло не так»"
SAVE_OFF = "VK не дал сохранить — кнопка «Сохранить» неактивна"
# не сохранилось — перезагрузить страницу «Моих данных» и попробовать ещё раз, раз
SAVE_RETRIES = 2
# …но если «Сохранить» нажали и VK ответил сбоем — перезагрузок меньше: каждая отправка у
# VK на счету. Было до 18 отправок за правку, стало до 8 (2 нажатия × 2 захода × 2 приёма)
SENT_RETRIES = 1
SAME_PAGE_RESAVES = 1     # после сбоя — ещё раз «Сохранить» на той же странице
NAME_CRASH = "VK отвечает сбоем на проверку этого имени — не сохраняли"
NOT_SET = "на форме не выставилось то, что просили — не сохраняли"
AGAIN_TEXT = ", и после перезагрузки страницы"
# где VK пишет о запретах: окна, всплывашки, предупреждения — не текст постов на стене
NOTICES = ("[role=alert], [role=alertdialog], [role=dialog], [role=status], "
           "[class*=Snackbar], [class*=snackbar]")
MONTHS = (r"^янв", r"^фев", r"^мар", r"^апр", r"^ма[йя]", r"^июн", r"^июл", r"^авг",
          r"^сен", r"^окт", r"^ноя", r"^дек")
SEX_TEXT = {"m": "мужской", "f": "женский"}
SAVE = re.compile(r"^\s*Сохранить\s*$")
# галки «рассказать в истории», «опубликовать на стене» в окне новой аватарки: снимаем —
# фото меняем тихо, без поста и истории
PUBLISH = re.compile(r"опубликова|поделиться|рассказать|в истори|на стен|в пост|story|wall", re.I)
# Галки рядом с кнопкой подтверждения кадра: её окно, а без окна — ближайший предок кнопки,
# где галки есть (не дальше 8 уровней, чтобы не снять чужое на странице). У каждой —
# состояние и подпись; кликаем по подписи (сам input у VK скрыт).
FIND_BOXES = r"""btn => {
  const SEL = 'input[type=checkbox], [role=checkbox], [role=switch]';
  document.querySelectorAll('[data-vke-box],[data-vke-boxc]').forEach(e => {
    e.removeAttribute('data-vke-box'); e.removeAttribute('data-vke-boxc'); });
  let root = btn.closest('[role=dialog]');
  if (!root) { let p = btn; for (let k = 0; k < 8 && p; k++) { p = p.parentElement;
    if (p && p.querySelector(SEL)) { root = p; break; } } }
  if (!root) return [];
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  return [...root.querySelectorAll(SEL)].map((el, i) => {
    el.setAttribute('data-vke-box', String(i));
    const lab = el.closest('label') ||
      (el.id ? document.querySelector('label[for="' + CSS.escape(el.id) + '"]') : null);
    const by = (el.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean)
      .map(id => { const x = document.getElementById(id); return x ? x.innerText : ''; }).join(' ');
    let row = lab || el.parentElement;
    for (let k = 0; k < 4 && row && !(row.innerText || '').trim(); k++) row = row.parentElement;
    // жмём подпись или саму галку — не общий блок: в нём может быть соседняя галка
    const tgt = lab && vis(lab) ? lab : el;
    if (!tgt.hasAttribute('data-vke-boxc')) tgt.setAttribute('data-vke-boxc', String(i));
    const own = (row && (row.innerText || '').length <= 200) ? row.innerText : '';
    const on = el.tagName === 'INPUT' ? el.checked : el.getAttribute('aria-checked') === 'true';
    return {i: i, on: on,
            text: [el.getAttribute('aria-label') || '', by, lab ? lab.innerText : own].join(' ').trim()};
  }); }"""
PHOTO_OK = re.compile(r"^\s*(сохранить|сохранить и продолжить|сохранить изменения|готово|"
                      r"продолжить|применить)\s*$", re.I)


class Skip(Exception):
    """До правок дело не дошло: аккаунт не тронут."""

    def __init__(self, message: str, state: str = ""):
        super().__init__(message)
        self.state = state


class Halt(Exception):
    """VK просит остановиться (капча, «слишком часто»): дальше не правим никого."""


def say(*a):
    print(*a, file=sys.stderr, flush=True)


def norm(s) -> str:
    return " ".join(str(s or "").split()).lower().replace("ё", "е")


# --- страница ----------------------------------------------------------------

def body(page) -> str:
    try:
        return norm(page.locator("body").inner_text(timeout=5000))
    except Exception:
        return ""


def pause(page, a=1200, b=2600):
    vk_login._pause(page, a, b)


def notices(page, where: str = "") -> str:
    """Текст окон и всплывашек VK. На стене могут быть те же слова — её не читаем."""
    out = []
    try:
        for el in page.locator(where or NOTICES).all()[:20]:
            try:
                if el.is_visible():
                    out.append(el.inner_text(timeout=1500))
            except Exception:
                continue
    except Exception:
        pass
    return norm(" ".join(out))


# Всплывашки, которые были до нажатия: помечаем, чтобы новой считать только свежую. Иначе
# «Изменения сохранены» от прошлого сохранения (висит слева внизу) спрятала бы новую.
# окна ([role=dialog]) сюда не берём: VK перерисовывает их, и старый текст выглядел бы новым
TOASTS = "[role=alert], [role=status], [class*=Snackbar], [class*=snackbar]"
MARK_NOTICES = """sel => document.querySelectorAll(sel).forEach(e => e.setAttribute('data-vke-seen', '1'))"""
FRESH_NOTICES = """sel => [...document.querySelectorAll(sel)].filter(e => {
  if (e.hasAttribute('data-vke-seen')) return false;
  const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0;
}).map(e => e.innerText || '').join(' ')"""


def mark_notices(page) -> None:
    try:
        page.evaluate(MARK_NOTICES, TOASTS)
    except Exception:
        pass


def fresh_notices(page) -> str:
    """Текст всплывашек, появившихся после mark_notices."""
    try:
        return norm(page.evaluate(FRESH_NOTICES, TOASTS))
    except Exception:
        return ""


HEADER_MENU = "[data-testid=header-profile-menu-button]"    # шапка VK: вошли, обычная страница
CAPTCHA_URLS = ("captcha", "not_robot", "not-robot")


def captcha_on(page) -> str:
    """Капча на экране: чем именно она выдала себя, или "". Строже, чем при входе: на
    странице вошедшего аккаунта слова «капча» и «с картинки» бывают в постах и рекламе, а
    фрейм капчи VK может держать наготове невидимым — ни то ни другое не капча (6.4.1, 2026-12)."""
    for fr in getattr(page, "frames", None) or []:
        if not any(x in (fr.url or "").lower() for x in CAPTCHA_URLS):
            continue
        try:
            box = fr.frame_element().bounding_box() if fr.parent_frame else {"width": 999, "height": 999}
            shown = bool(box) and box["width"] > 30 and box["height"] > 30 and (
                not fr.parent_frame or fr.frame_element().is_visible())
        except Exception:
            shown = not fr.is_detached()      # не смогли узнать — осторожно считаем видимой
        if shown:
            return "окно «я не робот»"
    # окно с картинкой старого вида; без шапки (капча вместо страницы) — весь текст
    text = notices(page, NOTICES + ", .popup_box_container, .box_layout")
    word = next((w for w in vk_login.CAPTCHA_MARKERS if w in text), "")
    if word:
        return f"слово «{word}» в окне VK"
    word = next((w for w in vk_login.CAPTCHA_MARKERS if w in vk_login._body_text(page)), "")
    if not word:
        return ""
    try:
        header = page.locator(HEADER_MENU).first.is_visible()
    except Exception:
        header = False
    if header:
        say(f"на странице есть слово «{word}», но окна капчи нет — продолжаю")
        return ""
    return f"слово «{word}» на странице"


def watch(page, before: str = "") -> None:
    """После каждого действия: капча или «слишком часто» — стоп для всей отправки.
    before — текст окон до действия: старое предупреждение не считаем новым."""
    why = captcha_on(page)
    if why:
        say(f"капча: {why}")
        raise Halt("VK показал капчу")
    close_promo(page)
    text = notices(page)
    if any(m in text and m not in before for m in TOO_OFTEN):
        raise Halt("VK пишет «слишком часто» — правки придержаны")


def goto(page, url: str) -> None:
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
    except Exception as exc:
        code = re.search(r"ERR_[A-Z_]+", str(exc))
        raise RuntimeError("страница не открылась: " + (code.group(0) if code else
                                                       exc.__class__.__name__)) from None
    pause(page, 2000, 3000)
    accept_cookies(page)
    watch(page)


# Плашка VK про куки внизу страницы («By tapping Accept, you consent to our use of
# cookies» / «…файлы cookie»): по просьбе пользователя принимаем. Кнопку ищем только
# рядом с текстом про cookie — чужое «Принять» на странице не нажмём
FIND_COOKIE_OK = r"""() => {
  document.querySelectorAll('[data-vke-cookie]').forEach(e => e.removeAttribute('data-vke-cookie'));
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const own = e => [...e.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent).join(' ');
  const txt = [...document.querySelectorAll('body *')].find(e => vis(e) && /cookie|куки/i.test(own(e)));
  if (!txt) return false;
  let box = txt;
  for (let i = 0; i < 5 && box; i++, box = box.parentElement) {
    const btn = [...box.querySelectorAll('button, [role=button], a')].find(b => vis(b) &&
      /^\s*(accept|принять|ок|ok|понятно|хорошо)\s*$/i.test(b.innerText || ''));
    if (btn) { btn.setAttribute('data-vke-cookie', '1'); return true; } }
  return false; }"""


# Рекламные окна VK поверх страницы, которые просто закрываем: «Красивый адрес для вашей
# страницы» (vk.ru/edit, 2026-12) и «Link an email address» (vk.ru/settings, 2026-12: закрыло
# собой кнопку языка у 7 аккаунтов). Только по заголовку — окна подтверждения не трогаем
PROMO_TITLES = ("Красивый адрес для вашей страницы",)
FIND_PROMO = r"""(titles) => {
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const own = e => [...e.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent).join(' ').trim();
  // просьба привязать почту — на любом из языков; только заголовок окна, не текст страницы
  const mail = /^(link|add|привя\S*|укаж\S*|добав\S*)\s.*(e-?mail|почт)/i;
  const head = [...document.querySelectorAll('body *')].find(e => titles.includes(own(e)) && vis(e)) ||
    [...document.querySelectorAll('[role=dialog], .popup_box_container, .box_layout')].filter(vis)
      .map(b => b.querySelector('h1, h2, [role=heading], .box_title')).find(h => h && vis(h) && mail.test((h.innerText || '').trim()));
  if (!head) return '';
  document.querySelectorAll('[data-vke-promo-x]').forEach(e => e.removeAttribute('data-vke-promo-x'));
  const box = head.closest('.popup_box_container, [role=dialog], .box_layout') || head.parentElement;
  const wrap = (box && box.parentElement) || document;
  const x = [...wrap.querySelectorAll('.box_x_button, .popup_box_close, [aria-label="Закрыть"], [aria-label="Close"]')]
    .find(vis);
  if (x) x.setAttribute('data-vke-promo-x', '1');
  return (head.innerText || '').trim(); }"""


def close_promo(page) -> bool:
    """Закрыть такое окно, если оно открыто. True — было."""
    try:
        title = page.evaluate(FIND_PROMO, list(PROMO_TITLES))
    except Exception:
        return False
    if not title:
        return False
    try:
        x = page.locator("[data-vke-promo-x]")
        if x.count():
            x.first.click(timeout=3000)
        else:
            page.keyboard.press("Escape")
        say(f"окно VK «{title}» — закрыл")
        pause(page, 500, 900)
    except Exception:
        pass
    return True


def guard_promo(page) -> None:
    """Такое окно всплывает и посреди шага, поверх нужной кнопки: Playwright перед каждым
    нажатием сам проверит, не открыто ли оно, и закроет."""
    try:
        box = page.locator("[role=dialog], .popup_box_container").filter(has_text=re.compile(
            "|".join(PROMO_TITLES) + r"|(link|add) an? e-?mail|привя\S* .*почт", re.I))
        page.add_locator_handler(box.first, lambda _box: close_promo(page), no_wait_after=True)
    except Exception as exc:
        say(f"слежение за окнами VK не включилось ({exc.__class__.__name__})")


# Окно, открытое до нашего нажатия «Изменить» у языка, — чужое, на каком бы языке ни было.
# Капчу не трогаем. Крестик — кнопка без текста; нет её — Escape
FIND_STRAY = r"""() => { /* vke-stray */
  document.querySelectorAll('[data-vke-stray-x]').forEach(e => e.removeAttribute('data-vke-stray-x'));
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const box = [...document.querySelectorAll('[role=dialog], .popup_box_container')].filter(vis).pop();
  if (!box || /captcha/i.test(box.innerHTML)) return '';
  const x = [...box.querySelectorAll('button, [role=button], .box_x_button')].find(b => vis(b) && !(b.innerText || '').trim());
  if (x) x.setAttribute('data-vke-stray-x', '1');
  return (box.innerText || '').trim().split('\n')[0].slice(0, 60) || 'без заголовка'; }"""


def close_stray(page) -> None:
    """Закрыть чужие окна перед выбором языка (их бывает и два подряд)."""
    for _ in range(3):
        try:
            title = page.evaluate(FIND_STRAY)
            if not isinstance(title, str) or not title:
                return
            x = page.locator("[data-vke-stray-x]")
            if x.count():
                x.first.click(timeout=3000)
            else:
                page.keyboard.press("Escape")
            say(f"язык: поверх настроек окно «{title}» — закрыл")
        except Exception:
            return
        pause(page, 500, 900)


def accept_cookies(page) -> None:
    try:
        if page.evaluate(FIND_COOKIE_OK):
            page.locator("[data-vke-cookie]").first.click(timeout=3000)
            say("плашка про cookie — принял")
            pause(page, 500, 900)
    except Exception:
        pass


def appear(loc, ms: int = WAIT_MS) -> bool:
    try:
        loc.first.wait_for(state="visible", timeout=ms)
        return True
    except Exception:
        return False


def diag(page, task: dict, step: str) -> None:
    """Снимок и список полей страницы — по нему чинят шаг, если VK что-то поменял."""
    try:
        DIAG_DIR.mkdir(parents=True, exist_ok=True)
        stem = re.sub(r"[^\w\-]+", "_", f"{task.get('name', '')}_{step}")[:80]
        page.screenshot(path=str(DIAG_DIR / f"{stem}.png"))
        host, path = vk_login._url_parts(page)
        try:
            snap = page.locator("body").aria_snapshot()
        except Exception as exc:
            snap = f"aria_snapshot n/a: {exc.__class__.__name__}"
        (DIAG_DIR / f"{stem}.txt").write_text(f"{host}{path}\n{snap}", encoding="utf-8")
    except Exception:
        pass


# латинские двойники русских букв (как в vk_edit.one_alphabet на сайте): заявки, поставленные
# до этой проверки, могли их нести — VK такое имя не сохраняет
_LAT_TO_CYR = str.maketrans("AaBCcEeHKMOoPpTXxyY", "АаВСсЕеНКМОоРрТХхуУ")


def one_alphabet(word: str) -> str:
    w = str(word or "")
    if re.search(r"[А-Яа-яЁё]", w) and re.search(r"[A-Za-z]", w):
        return w.translate(_LAT_TO_CYR)
    return w


# Поля «Моих данных», которые VK пометил ошибкой (aria-invalid), и подпись под ними;
# плюс его известная подпись про имя — её он пишет и без пометки поля
FORM_INVALID = """() => [...document.querySelectorAll(
    '[aria-invalid="true"]:not([data-vke-oldbad])')].filter(e => {
    const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; }).map(e => {
  const item = e.closest('[class*="FormItem"]') || e.parentElement;
  const low = item && item.querySelector('[class*="bottom"], [class*="Bottom"]');
  return {label: (e.getAttribute('aria-label') || '').trim(),
          text: ((low && low.innerText) || '').trim()}; })"""
NAME_BAD = "на одном языке"
FIELD_STEP = {"введите имя": "name", "введите фамилию": "name", "пол": "sex"}
# Чужие поля, помеченные ошибкой ещё до нас (пустая дата рождения, когда меняем имя):
# это не ответ на нашу правку. own — подписи полей, которые правим ('' — списки даты)
MARK_OLD_BAD = """own => document.querySelectorAll('[aria-invalid="true"]').forEach(e => {
  const l = (e.getAttribute('aria-label') || '').trim().toLowerCase();
  if (!own.includes(l)) e.setAttribute('data-vke-oldbad', '1'); })"""


def mark_old_bad(page, steps) -> None:
    own = [k for k, s in FIELD_STEP.items() if s in steps] + ([""] if "bday" in steps else [])
    try:
        page.evaluate(MARK_OLD_BAD, own)
    except Exception:
        pass


def form_errors(page, before) -> tuple[str, str]:
    """(шаг, подпись VK), если VK пометил поле ошибкой после наших правок, иначе ('', '').
    Шаг '' при непустой подписи — поле не узнали. before — строки страницы до правок
    (None — не прочитались: тогда известную подпись про имя не ищем, чтобы не принять
    старую за новую)."""
    try:
        bad = page.evaluate(FORM_INVALID) or []
    except Exception:
        bad = []
    for b in bad:
        step = FIELD_STEP.get(norm(b.get("label")), "bday" if not b.get("label") else "")
        return step, (b.get("text") or "поле отмечено ошибкой")[:150]
    if before is None:
        return "", ""
    try:
        lines = page.locator("body").inner_text(timeout=5000).splitlines()
    except Exception:
        return "", ""
    for line in lines:
        s = " ".join(line.split())
        if s and len(s) < 160 and s not in before and NAME_BAD in s.lower():
            return "name", s
    return "", ""


CHECKS = []          # ответы VK на проверку полей (validateProfileInfo) в текущей попытке
CHECKING = []        # проверки, которые ушли в VK, а ответа ещё нет


def name_verdict(task: dict, typed: set) -> str:
    """Что VK ответил на проверку имени целиком — того, что мы набрали (typed: first, last):
    ok — принял, bad — отказал, crash — ответил сбоем (error_code 10), '' — ответа ещё нет.
    Подписи под полем верить нельзя: «…на одном языке» VK пишет, когда новое имя уже
    русское, а фамилия ещё старая, и она остаётся, если следующая проверка — та, что с
    обоими полями, — кончилась сбоем (1.2.3, 6.2.3, 8.2.3, 2026-12)."""
    for r in reversed(CHECKS):
        try:
            sent = parse_qs(r.request.post_data or "")
            names = {k: sent[k + "_name"][0] for k in ("first", "last") if k + "_name" in sent}
            if not typed <= set(names) or any(norm(v) != norm(task[k]) for k, v in names.items()):
                continue
            data = json.loads(r.text() or "")
        except Exception:
            continue
        if data.get("error"):
            return "crash"
        return "ok" if (data.get("response") or {}).get("success") is True else "bad"
    return ""


def body_lines(page):
    try:
        return {" ".join(x.split()) for x in page.locator("body").inner_text(timeout=5000).splitlines()}
    except Exception:
        return None


def type_into(page, el, text: str) -> None:
    """Набрать поверх выделенного, как человек, — без стирания: VK проверяет поле на
    каждое изменение, и на пустое имя отвечал «Все поля должны быть заполнены…» и
    окном «Что-то пошло не так» ещё до «Сохранить» (2026-12)."""
    el.click()
    pause(page, 300, 700)
    el.press("Control+A")
    pause(page, 150, 350)
    el.type(text, delay=random.randint(70, 140))
    pause(page, 400, 900)


# Что показано в поле. У списков VK (combobox) своё значение пустое — выбранное («Мужской»,
# «Апр») нарисовано рядом, отдельной подписью. Из-за пустого значения скрипт считал, что
# пол и дата не те, «менял» их на те же — и кнопка «Сохранить» не загоралась, а после
# сохранения писал «не сохранил» (1.1.1, 1.1.4, 1.1.6 — 2026-12).
VALUE_JS = """e => {
  if (e.tagName === 'SELECT') { const o = e.options[e.selectedIndex]; return o ? o.text : ''; }
  if (e.tagName !== 'INPUT' && e.tagName !== 'TEXTAREA') return (e.innerText || '').trim();
  const v = (e.value || '').trim();
  if (v || e.getAttribute('role') !== 'combobox') return v;
  // VKUI CustomSelect: подпись выбранного — vkuiCustomSelectInput__title в той же группе
  // (id.vk.ru, 2026-12). Нет подписи или в ней заглушка — ничего не выбрано
  const g = e.closest('[class*="CustomSelectInput__inputGroup"]');
  const title = g && g.querySelector('[class*="CustomSelectInput__title"]');
  const t = title ? (title.textContent || '').trim() : '';
  return t && t !== (e.getAttribute('placeholder') || '').trim() ? t : ''; }"""


def value_of(el) -> str:
    try:
        return el.evaluate(VALUE_JS, timeout=3000) or ""
    except Exception:
        pass
    try:
        return el.input_value(timeout=3000) or ""
    except Exception:
        try:
            return el.inner_text(timeout=3000) or ""
        except Exception:
            return ""


def is_locked(el) -> bool:
    """Поле закрыто для правки (disabled / aria-disabled). readonly не считаем: списки VK
    так и рисуются — в них не печатают, а выбирают."""
    try:
        return bool(el.evaluate(
            "e => e.disabled || e.getAttribute('aria-disabled') === 'true' || "
            "!!e.closest('[aria-disabled=true], fieldset[disabled]')", timeout=3000))
    except Exception:
        return False


def choose(page, el, ok, what: str = "") -> str:
    """_choose_once, а не выбралось — ещё раз (окно сбоя закрыв): список VK бывает
    закрыт окном или не успевает (пол, 2026-12)."""
    why = _choose_once(page, el, ok, what)
    if why.startswith("VK не принял выбор") or why == GLITCH_TEXT or \
            "не открылся" in why or "нет нужного значения" in why:
        if glitch_open(page):
            close_glitch(page)
        pause(page, 1500, 2500)
        say(f"список «{what}»: выбираю ещё раз")
        why = _choose_once(page, el, ok, what)
    return why


def _choose_once(page, el, ok, what: str = "") -> str:
    """Выбрать пункт выпадающего списка VK (combobox → option) по условию ok(текст).
    '' — выбрали и VK показал выбранное, иначе почему нет — словами для админа."""
    label = f"«{what}»" if what else "со значениями"
    if is_locked(el):
        return f"VK не даёт менять: список {label} закрыт"
    try:
        el.click(timeout=8000)
    except Exception:
        # список есть, но не нажимается: чаще всего его закрыло окно VK
        if glitch_open(page):
            close_glitch(page)
            return GLITCH_TEXT
        dlg = dialog_text(page)
        if dlg:
            page.keyboard.press("Escape")
            return f"мешает окно VK: «{dlg[:100]}»"
        return f"список {label} не нажимается"
    pause(page, 900, 1500)
    # список рисуется не сразу (у дня — 31 пункт): ждём его, а не считаем пустым
    opts = []
    for _ in range(10):
        opts = list_options(page, el)
        if opts:
            break
        pause(page, 400, 600)
    tried = shown = False
    for o in opts:
        try:
            if not o.is_visible():
                continue
            shown = True
            if not ok(o.inner_text(timeout=2000)):
                continue
            tried = True
            o.scroll_into_view_if_needed(timeout=3000)
            pause(page, 300, 600)
            o.click(timeout=5000)
            pause(page, 800, 1400)
            for _ in range(12):           # VK рисует выбранное не сразу (до ~6 с)
                if ok(value_of(el)):
                    return ""
                pause(page, 400, 600)
            break
        except Exception:
            continue
    try:
        page.keyboard.press("Escape")
    except Exception:
        pass
    if tried:
        say(f"список {label}: нажали пункт, а VK его не выбрал")
        return f"VK не принял выбор в списке {label}"
    if not shown:            # пунктов не видели вовсе — это не «нет значения» (8.2.3, 2026-12)
        return f"список {label} не открылся"
    return f"в списке {label} нет нужного значения"


def list_options(page, el) -> list:
    """Пункты открытого списка этого поля. Только видимые [role=option]: у списков VK
    рядом бывает скрытый служебный список с теми же пунктами — нажатие по нему
    проходит без ошибки, но ничего не выбирает (2.1.1, 2026-12)."""
    ids = []
    for attr in ("aria-controls", "aria-owns"):
        try:
            ids += (el.get_attribute(attr, timeout=1000) or "").split()
        except Exception:
            pass
    sels = [f'[id="{i}"] [role="option"]' for i in ids if re.fullmatch(r"[\w:.\-]+", i)]
    for sel in (", ".join(sels), '[role="option"]:visible'):
        if not sel:
            continue
        try:
            found = page.locator(sel).all()
        except Exception:
            continue
        if found:
            return found
    return []


def human_error(exc: Exception) -> str:
    """Исключение скрипта → понятная админу строка (полный текст — в логе). Свои
    сообщения (RuntimeError из goto и т.п.) уже словами — их оставляем."""
    text = str(exc)
    pw = type(exc).__module__.startswith("playwright") or "Call log" in text
    if "Timeout" in exc.__class__.__name__ or (pw and "Timeout" in text[:80]):
        m = re.search(r'name="([^"]{1,40})"', text)
        return ("VK не ответил вовремя" +
                (f": «{m.group(1)}» не нажимается" if m else " — страница не отреагировала"))
    if pw and "closed" in text[:160]:
        return "окно профиля закрылось посреди правки"
    if pw or not text.strip():
        return f"сбой скрипта ({exc.__class__.__name__}) — подробности в логе"
    return text.strip().splitlines()[0][:150]


def dialog_text(page) -> str:
    """Текст открытого окна (подтверждение кодом и т.п.), если оно есть."""
    try:
        d = page.get_by_role("dialog")
        if d.count() and d.first.is_visible():
            return norm(d.first.inner_text(timeout=2000))[:160]
    except Exception:
        pass
    return ""


GLITCH_RX = re.compile("|".join(GLITCH), re.I)
CLOSE_RX = re.compile(r"^\s*(закрыть|ок|ok)\s*$", re.I)


def glitch_modal(page):
    """Окно VK «Что-то пошло не так» (dialog/alertdialog с этим текстом) или None."""
    try:
        for el in page.locator("[role=dialog], [role=alertdialog]").filter(
                has_text=GLITCH_RX).all()[:5]:
            if el.is_visible():
                return el
    except Exception:
        pass
    return None


def glitch_open(page) -> bool:
    return glitch_modal(page) is not None or any(m in dialog_text(page) for m in GLITCH)


def close_glitch(page) -> bool:
    """Закрывает окно «Что-то пошло не так»: его кнопкой «Закрыть»/«ОК», крестиком, Escape.
    True — окна больше нет. Не закрылось — дальше всё равно перезагрузка страницы."""
    box = glitch_modal(page)
    finds = []
    if box is not None:           # сначала — внутри самого окна: за ним бывают свои «Закрыть»
        finds += [lambda: box.get_by_role("button", name=CLOSE_RX),
                  lambda: box.get_by_text(CLOSE_RX),
                  lambda: box.locator("[aria-label*=акрыть], [aria-label*=lose]")]
    finds += [lambda: page.get_by_role("button", name=CLOSE_RX),
              lambda: page.locator("[aria-label*=акрыть], [aria-label*=lose]")]
    for find in finds:
        try:
            found = find().all()[:5]
        except Exception:
            continue
        for el in found:
            try:
                if not el.is_visible():
                    continue
                el.click(timeout=3000)
                pause(page, 500, 900)
            except Exception:
                continue
            if not glitch_open(page):
                return True
    try:
        page.keyboard.press("Escape")
        pause(page, 500, 900)
    except Exception:
        pass
    return not glitch_open(page)


# токены и ключи в запросах VK — в журнал не пишем
_SECRET_KV = re.compile(r"((?:access_)?token|hash|sign|auth|sid|key|csrf|cookie)([^=&\"]*)(=|\":\s*\")([^&\"]{4,})",
                        re.I)


# ответ VK на последнее сохранение «Моих данных» (текст), None — не ушло или не прочитан
# toast — VK сам показал «Изменения сохранены», и запрос сохранения уже вернулся
LAST_SAVE = {"text": None, "toast": False}


def save_refused() -> bool:
    """VK ответил на сохранение ошибкой — значит, ничего не принял (и имя не ушло на
    проверку): его можно отправить ещё раз."""
    return '"error"' in (LAST_SAVE["text"] or "")


def saved_for_sure(outcome: str) -> bool:
    """VK сам подтвердил последнее сохранение окном «Изменения сохранены»: перезагружать
    страницу только ради сверки незачем (пользователь, 2026-12). Без окна — сверяем."""
    return outcome == "saved" and LAST_SAVE["toast"] and not save_refused()


def log_save(sent: list):
    """В журнал: что ушло в VK при сохранении и что он ответил (без токенов) — по этому
    видно, почему VK пишет «Что-то пошло не так». Вернёт текст ответа или None."""
    if not sent:
        say("сохранение: запрос в VK не ушёл")
        return None
    r = sent[0]
    try:
        body = r.post_data or ""
    except Exception:
        body = ""
    try:
        resp = r.response()
        status, text = (resp.status, resp.text()) if resp else ("нет ответа", "")
    except Exception as exc:
        status, text = f"ответ не прочитан ({exc.__class__.__name__})", ""
    url = _SECRET_KV.sub(r"\1\2\3***", str(r.url).split("?")[0])
    say(f"сохранение: {r.method} {url[:150]}")
    say("  ушло: " + _SECRET_KV.sub(r"\1\2\3***", body)[:800])
    say(f"  ответ {status}: " + _SECRET_KV.sub(r"\1\2\3***", text or "")[:800])
    return text or None


# окно VK о лимите смен личных данных: «это последняя попытка … до 20 января»
LIMIT_MARKS = ("последн", "попытк")
LIMIT_OK = re.compile(r"^\s*(сохранить|изменить|продолжить|подтвердить|да\b.*|хорошо|понятно|"
                      r"всё равно .*|все равно .*|ок|ok)\s*$", re.I)


def box_text(box) -> str:
    try:
        return " ".join((box.inner_text(timeout=2000) or "").split())
    except Exception:
        return ""


def limit_ask(page):
    """Открытое окно VK о последней попытке сменить личные данные, или None."""
    try:
        boxes = page.locator("[role=dialog], [role=alertdialog]").all()[:5]
    except Exception:
        return None
    for box in boxes:
        try:
            if box.is_visible() and all(m in norm(box_text(box)) for m in LIMIT_MARKS):
                return box
        except Exception:
            continue
    return None


def confirm_in(page, box) -> bool:
    """Нажать в окне кнопку согласия (не «Отмена»/«Закрыть»)."""
    try:
        for b in box.get_by_role("button", name=LIMIT_OK).all():
            if b.is_visible():
                b.click(timeout=5000)
                pause(page, 800, 1400)
                return True
    except Exception:
        pass
    return False


# «Сохранить» VK бледная, пока менять нечего: бывает, что выключена только классом/aria
LOOKS_OFF_JS = r"""e => e.getAttribute('aria-disabled') === 'true' ||
  /(^|[\s_-])disabled/i.test(e.className || '') || !!e.closest('[aria-disabled="true"]')"""


def enabled(btn) -> bool | None:
    """Кнопка активна (яркая)? None — не нашлась за секунду (VK перерисовывает её, пока
    идёт запрос)."""
    try:
        on = btn.is_enabled(timeout=1000)
    except Exception:
        return None
    if not on:
        return False
    try:
        return not btn.evaluate(LOOKS_OFF_JS, timeout=1000)
    except Exception:
        return on


def press_save(page, btn, grey_ok: bool = False) -> str:
    """Жмёт «Сохранить» и ждёт ответа VK: saved | moderation | error:<текст> | unknown.
    grey_ok — без всплывашки «сохранено» считать сохранённым, когда запрос сохранения (первый
    POST после нажатия) вернулся, а кнопка снова серая и окна сбоя нет («Мои данные»).
    Запрос сохранения ещё в пути — ждём его, прежде чем вернуть ответ: перезагрузка после
    нас оборвала бы его."""
    LAST_SAVE.update(text=None, toast=False)
    # жмём, когда кнопка стала яркой: VK включает её, проверив поля, — до этого
    # нажатие либо ничего не даёт, либо кончается «Что-то пошло не так»
    for i in range(25):               # до ~12 с
        if enabled(btn):
            if i:
                say(f"«Сохранить» стала активной через ~{i // 2 + 1} с")
            pause(page, 800, 1500)
            break
        pause(page, 400, 600)
    else:
        return "error:" + SAVE_OFF
    before, seen = body(page), notices(page)
    mark_notices(page)
    native = []                   # системное окно браузера (alert): его в странице не видно
    sent, landed = [], []         # запрос сохранения — первый POST после нажатия: ушёл / вернулся

    def on_dialog(d):
        native.append(norm(d.message))
        try:
            # «ОК» только у сообщения; вопрос (confirm) отклоняем — как Playwright без нас
            d.accept() if d.type == "alert" else d.dismiss()
        except Exception:
            pass

    def on_request(r):
        try:
            if sent or r.method != "POST" or r.resource_type not in ("xhr", "fetch"):
                return
            # «Мои данные»: сохранение — accountPersonal.saveProfileInfo (через execute);
            # статистику VK (statEvents) и проверку полей (validate…) не ждём
            what = (str(getattr(r, "url", "")) + (getattr(r, "post_data", "") or "")).lower()
            if "saveprofileinfo" not in what and (
                    "statevents" in what or "validateprofileinfo" in what):
                return
            sent.append(r)
        except Exception:
            pass

    def on_done(r):
        if sent and r is sent[0] and not landed:
            landed.append(r)

    def flying() -> bool:
        return bool(sent) and not landed
    page.on("dialog", on_dialog)
    page.on("request", on_request)
    page.on("requestfinished", on_done)
    page.on("requestfailed", on_done)
    try:
        btn.click()
        confirmed = False         # окно «последняя попытка» уже подтвердили
        quiet = 0                 # проверок подряд: запросы вернулись, кнопка серая
        for i in range(30):
            pause(page, 500, 700)
            if native:
                return "error:" + (GLITCH_TEXT if any(m in native[0] for m in GLITCH)
                                   else "VK открыл окно: " + native[0][:160])
            watch(page, seen)
            text, fresh = body(page), fresh_notices(page)

            def new(marks):      # появилось после нажатия: на странице или свежей всплывашкой
                return any((m in text and m not in before) or m in fresh for m in marks)
            box = limit_ask(page) if grey_ok and not confirmed else None
            if box is not None:
                # «это последняя попытка изменить данные до …»: человек тут подтверждает, а
                # без подтверждения VK ничего не сохраняет (2026-12: так и было). Проверяем
                # раньше «сохранено»: в тексте окна может быть «будут сохранены»
                ask = box_text(box)
                say("VK спросил: «" + ask[:220] + "» — подтверждаю")
                if confirm_in(page, box):
                    confirmed, quiet = True, 0
                    before = body(page)
                    continue
                say("кнопку подтверждения в окне не нашёл")
                page.keyboard.press("Escape")
                return "error:VK спросил «" + ask[:120] + "», а кнопку подтверждения скрипт не нашёл"
            if new(MODERATION):
                return "moderation"
            # сбой — раньше «сохранено»: «изменения не сохранены» тоже содержит «сохранен»
            dlg = dialog_text(page)
            if new(GLITCH) or any(m in dlg for m in GLITCH):
                close_glitch(page)
                return "error:" + GLITCH_TEXT
            if new(SAVED) and not new(("не сохранен",)):
                say("VK подтвердил сохранение: всплывашка «Изменения сохранены»")
                for _ in range(5):        # окно и ответ на запрос приходят почти вместе
                    if not flying():
                        break
                    pause(page, 500, 700)
                LAST_SAVE["toast"] = new(SAVED_TOAST) and not flying()
                return "saved"
            if dlg:
                page.keyboard.press("Escape")
                return "error:VK открыл окно: " + dlg
            # пока запрос идёт, кнопка тоже серая — поэтому ждём, чтобы он вернулся, и ещё
            # пару секунд: окно сбоя и всплывашка «на проверке» рисуются после ответа
            if grey_ok and landed and enabled(btn) is False:
                quiet += 1
                if quiet >= 4:
                    say("всплывашки «Изменения сохранены» не было: запрос вернулся, кнопка "
                        "погасла — сверю по форме")
                    return "saved"
            else:
                quiet = 0
            if i >= 13 and not flying():   # прежние ~8 с — и сохранение не в пути
                break
        for _ in range(40):               # запрос всё ещё идёт — не обрываем его
            if not flying():
                break
            pause(page, 500, 700)
        return "unknown"
    finally:
        if grey_ok:               # «Мои данные»: ответ VK — в журнал правки
            try:
                LAST_SAVE["text"] = log_save(sent)
            except Exception:
                pass
        for ev, fn in (("dialog", on_dialog), ("request", on_request),
                       ("requestfinished", on_done), ("requestfailed", on_done)):
            try:
                page.remove_listener(ev, fn)
            except Exception:
                pass


# --- проверки до правок --------------------------------------------------------

def session_ids(page) -> set[str]:
    """Кто вошёл на vk.ru: числовой id (window.vk.id) и адрес своей страницы из шапки."""
    found = set()
    try:
        uid = page.evaluate("() => (window.vk && window.vk.id) ? String(window.vk.id) : ''")
        if re.fullmatch(r"\d{1,20}", uid or ""):
            found.add(uid)
    except Exception:
        pass
    try:
        href = page.locator(HEADER_MENU).first.get_attribute(
            "href", timeout=3000) or ""
        tail = href.rstrip("/").rsplit("/", 1)[-1].lower()
        m = re.fullmatch(r"id(\d{1,20})", tail)
        if m:
            found.add(m.group(1))
        elif re.fullmatch(r"[a-z0-9_.]{2,64}", tail):
            found.add(tail)
    except Exception:
        pass
    return found


def preflight(context, page, task: dict) -> str:
    """Вход есть и это тот самый аккаунт. Вернёт числовой id страницы."""
    verdict, detail = check_vk.look(context, page)
    if verdict != check_vk.ALIVE and (detail == "капча" or vk_login._has_captcha(page)):
        raise Halt("VK показал капчу")
    if verdict != check_vk.ALIVE:
        raise Skip(PREFLIGHT_TEXT.get(verdict, verdict) + (f" ({detail})" if detail else ""),
                   state="proxy" if verdict == check_vk.PROXY else "")
    ids = session_ids(page)
    if not ids:
        diag(page, task, "id")
        raise Skip("не смог прочитать ID страницы — не с чем сверить")
    if str(task["vk_id"]).lower() not in ids:
        # что именно открылось — в сообщение админу: по нему видно, ошибка в панели или в профиле
        got = ", ".join(sorted(ids, key=lambda i: not i.isdigit()))
        raise Skip(f"в профиле другой аккаунт VK: на странице {got}, в панели {task['vk_id']}")
    return next((i for i in ids if i.isdigit()), "")


def current_lang(page):
    """Код языка VK (window.vk.lang): 0 — русский. None — не прочитался."""
    try:
        v = page.evaluate("() => window.vk && window.vk.lang")
    except Exception:
        return None
    return v if isinstance(v, int) and not isinstance(v, bool) else \
        (int(v) if isinstance(v, str) and v.isdigit() else None)


# Интерфейс на русском — по самой странице: window.vk.lang бывает старым, когда страница
# уже переведена (2.1.2, 2026-12: лента на русском, а код языка всё ещё 3)
# Только по левому меню: <html lang> у vk.ru бывает «ru» и на чужом языке (4.1.1, 2026-12:
# код 73, страница на португальском — скрипт решил, что на русском)
UI_RU_JS = r"""() => { /* vke-ui-ru */
  const words = ['Моя страница', 'Профиль', 'Лента', 'Звонки', 'Клипы', 'Новости', 'Мессенджер', 'Друзья', 'Сообщества', 'Фотографии',
                 'Музыка', 'Видео', 'Игры', 'Закладки'];
  const menu = [...document.querySelectorAll('#side_bar, nav')].map(e => e.innerText || '').join('\n');
  if (words.filter(w => menu.includes(w)).length >= 3) return true;
  // меню ещё не нарисовалось или в новом оформлении это другой блок: те же подписи
  // отдельными строками где угодно на странице
  const lines = new Set((document.body.innerText || '').split('\n').map(x => x.trim()));
  if (words.filter(w => lines.has(w)).length >= 4) return true;
  return menu.split('\n').filter(x => x.trim()).length < 3 ? 'empty' : false; }"""


def ui_russian(page) -> bool:
    """Меню VK на русском. Рисуется скриптом позже кода языка — ждём его до ~10 с."""
    for _ in range(10):
        try:
            got = page.evaluate(UI_RU_JS)
        except Exception:             # страница как раз перезагружается
            got = "empty"
        if got != "empty":
            return got is True
        pause(page, 800, 1200)
    return False


# В окне языка VK сначала показывает несколько языков, остальные — за этой строкой
FIND_MORE_LANGS = r"""() => { /* vke-more-langs */
  const box = [...document.querySelectorAll('[role=dialog], [class*="popup" i], [class*="modal" i], [class*="box_layout"]')]
    .filter(b => b.getClientRects().length);
  const own = e => [...e.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent).join(' ').trim();
  for (const b of box) { const a = [...b.querySelectorAll('*')].find(e => e.getClientRects().length &&
      /^((all|other|more) languages|(все|другие|інші|усі) (языки|мови))[\s».…]*$/i.test(own(e)));
    if (a) { a.setAttribute('data-vke-more', '1'); return true; } }
  return false; }"""
# Что за языки в окне — в журнал: по нему видно, почему «Русского» нет
LANG_ROWS = r"""() => { /* vke-lang-rows */
  const box = [...document.querySelectorAll('[role=dialog], [class*="popup" i], [class*="modal" i], [class*="box_layout"]')]
    .filter(b => b.getClientRects().length);
  return box.length ? (box[box.length - 1].innerText || '').split('\n').map(x => x.trim())
    .filter(Boolean).slice(0, 15).map(x => x.slice(0, 30)) : []; }"""


def open_lang_box(page) -> bool:
    """Нажать «Изменить» у языка и дождаться окна с «Русским» (до ~12 с). Не открылось —
    нажать ещё раз: в новом оформлении VK окно бывает медленным."""
    for attempt in range(2):
        close_stray(page)
        try:
            page.locator("[data-vke-lang]").first.click(timeout=5000)
        except Exception:
            pass
        more = False
        for _ in range(8):
            pause(page, 600, 900)
            try:
                if page.evaluate(FIND_RU):
                    return True
                if close_promo(page):       # всплыло вместо окна языка — нажимаем ещё раз
                    page.locator("[data-vke-lang]").first.click(timeout=5000)
                    continue
                if not more and page.evaluate(FIND_MORE_LANGS):
                    more = True
                    say("язык: «Русского» в окне нет — открываю все языки")
                    page.locator("[data-vke-more]").first.click(timeout=5000)
            except Exception:
                pass
    try:
        say("язык: в окне выбора: " + (", ".join(page.evaluate(LANG_ROWS) or []) or "пусто"))
    except Exception:
        pass
    return False


def find_lang_btn(page) -> str:
    """FIND_LANG_BTN, но с ожиданием: настройки VK дорисовываются скриптом, на
    медленном прокси строки «Язык» через 2–3 с ещё нет (4.1.1, 5.1.2, 7.1.4, 2026-12).
    Ждём до ~15 с, не появилась — перезагружаем настройки и ждём ещё раз."""
    why = ""
    for attempt in range(2):
        if attempt:
            say("язык: строки «Язык» нет — перезагружаю настройки")
            goto(page, SETTINGS_URL)
        for _ in range(12):
            why = page.evaluate(FIND_LANG_BTN, LANG_HEAD)
            if not why:
                return ""
            pause(page, 1000, 1500)
    return why


LANG_TRIES = 3        # заходов в окно языка


def lang_cookie(page) -> bool:
    """В аккаунте уже «Русский», а страница на прежнем языке (7.2.2, 2026-12): выбирать его
    ещё раз бесполезно. Меняем язык и в куке remixlang — у кого в самом аккаунте другой
    язык, VK её тут же вернёт, поэтому только после выбора. True — было что менять."""
    try:
        old = [c for c in page.context.cookies() if c.get("name") == "remixlang"]
        say("язык: кука remixlang: " + (", ".join(
            f"{c.get('domain')} = {c.get('value')}" for c in old) or "нет"))
        new = [dict(c, value=str(RU_LANG)) for c in old if c.get("value") != str(RU_LANG)]
        if new:
            page.context.add_cookies(new)
        return bool(new)
    except Exception as exc:
        say(f"язык: куку не поменял ({exc.__class__.__name__})")
        return False


def lang_applied(page, tries: int) -> tuple[bool, object]:
    """Страница стала русской? Лента, до tries раз: на медленном прокси сохранение могло
    не успеть. (да/нет, код языка)."""
    now = None
    for _ in range(tries):
        goto(page, vk_login.VK_FEED_URL)
        now = current_lang(page)
        if now == RU_LANG:
            return True, now
        if ui_russian(page):
            say(f"код языка VK {now}, но страница уже на русском — продолжаю")
            return True, now
        pause(page, 5000, 8000)
    return False, now


def ensure_russian(page, task: dict, res: dict) -> None:
    """VK не на русском — переключаем, как человек: Настройки → Язык → «Изменить» →
    «Русский». Один раз: дальше аккаунт так и остаётся на русском. Не вышло — правку
    не начинаем (по русским подписям поля всё равно не найдутся)."""
    lang = current_lang(page)
    if lang is None or lang == RU_LANG:
        return
    if ui_russian(page):
        say(f"код языка VK {lang}, но страница на русском — не переключаю")
        return
    say(f"язык VK {lang} — переключаю на русский")
    fail = f"VK не на русском (код языка {lang}) и переключить не вышло: "
    goto(page, SETTINGS_URL)
    why = find_lang_btn(page)
    if why:
        say("язык: " + why)
        diag(page, task, "lang")
        raise Skip(fail + why + " — переключите язык вручную")
    open_lang_box(page)
    # VK применяет язык не сразу: страница после выбора бывает ещё на старом. Ждём
    # подольше, а не вышло — выбираем «Русский» ещё раз (2.1.2, 2026-12: с первого раза
    # лента осталась на английском)
    ok, now, found = False, None, True
    for attempt in range(LANG_TRIES):
        if attempt:
            say(f"язык всё ещё {now} — выбираю «Русский» ещё раз" if found else
                "язык: перезагружаю настройки и открываю окно ещё раз")
            goto(page, SETTINGS_URL)
            if find_lang_btn(page):
                break
            open_lang_box(page)
        if page.evaluate(FIND_RU) == "selected":
            # в окне VK «Русский» уже отмечен, а страница на английском: нажатие на
            # отмеченный ничего не делает — выбираем English и сразу снова «Русский»
            say("язык: в окне уже отмечен «Русский», а страница на другом — "
                "выбираю English и снова «Русский»")
            res["stage"], res["lang"] = "steps", lang
            try:
                with page.expect_navigation(wait_until="domcontentloaded", timeout=20000):
                    page.locator("[data-vke-en]").first.click(timeout=5000)
            except Exception as exc:
                say(f"после выбора English перезагрузки не дождался: {exc.__class__.__name__}")
            pause(page, 3000, 5000)
            goto(page, SETTINGS_URL)
            if find_lang_btn(page):
                break
            open_lang_box(page)
        found = page.evaluate(FIND_RU) is True
        if not found:
            say("язык: окно выбора не открылось или в нём нет «Русского»")
            if attempt + 1 < LANG_TRIES:
                continue
            diag(page, task, "lang")
            page.keyboard.press("Escape")
            raise Skip(fail + "в окне выбора нет «Русского» — переключите язык вручную")
        before = notices(page)
        # с этого нажатия аккаунт уже меняем: итог — не «не тронут», и пауза перед
        # следующим аккаунтом нужна так же, как после правки
        res["stage"], res["lang"] = "steps", lang
        try:
            # VK сохраняет язык запросом и сам перезагружает страницу — ждём эту
            # перезагрузку, а не угадываем паузой
            with page.expect_navigation(wait_until="domcontentloaded", timeout=20000):
                ru = page.locator("[data-vke-ru]").first
                if attempt < 2:
                    ru.click(timeout=5000)
                else:          # нажатие мышью дважды не сработало — нажимаем сам пункт
                    ru.evaluate("e => e.click()")
        except Exception as exc:
            say(f"после выбора языка перезагрузки не дождался: {exc.__class__.__name__}")
        pause(page)
        watch(page, before)
        ok, now = lang_applied(page, 3)
        if not ok and lang_cookie(page):
            ok, now = lang_applied(page, 2)
            say("язык: после смены куки " + ("страница на русском" if ok else f"код языка {now}"))
        if ok:
            break
    if not ok:
        diag(page, task, "lang")
        raise Skip(fail + (f"после выбора «Русского» код языка {now}" if found else
                           "окно выбора языка не открылось — переключите язык вручную"))
    say("язык VK переключён на русский")


# --- правки ------------------------------------------------------------------

def personal_fields(page) -> dict | None:
    """Поля «Мои данные». Списки даты — три combobox сразу после «Пол».
    Форма рисуется скриптом через несколько секунд: сначала ждём её, потом читаем
    списки. None — форма так и не появилась."""
    boxes = page.get_by_role("combobox")
    sex = page.get_by_role("combobox", name="Пол", exact=True)
    out = {"first": page.get_by_role("textbox", name="Введите имя", exact=True),
           "last": page.get_by_role("textbox", name="Введите фамилию", exact=True),
           "sex": sex, "save": page.get_by_role("button", name=SAVE)}
    if not appear(out["last"]):
        return None
    appear(sex, 5000)
    # поля появляются раньше данных: пока VK их не заполнил, списки пустые и закрыты —
    # прочитанное тогда было бы неправдой (1.1.1, 2026-12: «не вышло», а всё сохранилось)
    for _ in range(20):
        try:
            if sex.count() and not is_locked(sex.first) and norm(value_of(sex.first)) \
                    and norm(value_of(out["last"].first)):
                break
        except Exception:
            pass
        pause(page, 400, 600)
    try:
        labels = [b.get_attribute("aria-label") or "" for b in boxes.all()]
        i = labels.index("Пол")
        out["date"] = [boxes.nth(i + k) for k in (1, 2, 3)] if len(labels) >= i + 4 else []
    except ValueError:
        out["date"] = []
    # и списки даты: пустые до заполнения — иначе «года нет» и лишняя правка
    for _ in range(10):
        try:
            if all(norm(value_of(el)) for el in out["date"]):
                break
        except Exception:
            pass
        pause(page, 400, 600)
    return out


def bday_checks(bday: str):
    d, m, y = (int(x) for x in bday.split("."))
    return ((lambda t: norm(t) in (str(d), f"{d:02d}")),
            (lambda t: bool(re.search(MONTHS[m - 1], norm(t))) or norm(t) in (str(m), f"{m:02d}")),
            (lambda t: norm(t) == str(y)))


def open_personal(page) -> None:
    """«Мои данные» заново. Адрес с #/personal, по которому уже стоим, браузер не
    перезагружает — тогда форма осталась бы в прежнем виде, поэтому перезагружаем сами."""
    host, _ = vk_login._url_parts(page)
    on_id = host in ("id.vk.ru", "id.vk.com")
    goto(page, PERSONAL_URL)
    if on_id:                 # с другого сайта goto и так загрузил страницу заново
        try:
            page.reload(wait_until="domcontentloaded", timeout=45000)
        except Exception as exc:
            raise RuntimeError(f"«Мои данные» не перезагрузились: {exc.__class__.__name__}") from None
    pause(page, 2000, 3000)
    accept_cookies(page)
    watch(page)


def personal_form(page) -> dict | None:
    """Поля свежей формы. Не нарисовалась за ~20 с — ещё одна перезагрузка: на медленном
    прокси страница бывает пустой, а со второго раза открывается (4.4.1, 2026-12)."""
    for attempt in range(2):
        open_personal(page)
        f = personal_fields(page)
        if f:
            return f
        if not attempt:
            say("«Мои данные»: форма не открылась — перезагружаю страницу")
    return None


def personal_checks(task: dict, f: dict, keep_year: bool):
    """Проверки трёх списков даты. Случайную дату (keep_year) не трогаем, только если на
    странице уже полная дата того же года (1993). Любой другой год — меняем: возраст
    «18–60» пропускал 2003 год, а это неправильная дата (пользователь, 2026-12)."""
    checks = bday_checks(task["bday"])
    if keep_year and len(f["date"]) == 3:
        d0, m0, y0 = (norm(value_of(el)) for el in f["date"])
        if checks[2](y0) and re.fullmatch(r"\d{1,2}", d0) and any(re.search(p, m0) for p in MONTHS):
            return ((lambda t: True), (lambda t: True), checks[2])
    return checks


def personal_matches(task: dict, f: dict, s: str) -> bool:
    """На форме уже то, что просили по шагу s."""
    if s == "name":
        return norm(value_of(f["first"].first)) == norm(task["first"]) and \
            norm(value_of(f["last"].first)) == norm(task["last"])
    if s == "sex":
        return bool(f["sex"].count()) and \
            norm(value_of(f["sex"].first)) == SEX_TEXT.get(task.get("sex"), "")
    if s == "bday":
        checks = personal_checks(task, f, bool(task.get("bday_keep_year")))
        return len(f["date"]) == 3 and all(ok(value_of(el)) for el, ok in zip(f["date"], checks))
    return False


def _personal_guarded(page, task: dict, res: dict) -> None:
    """Один заход; сбой страницы — причиной у несделанных шагов, а не падением всей правки:
    дальше ещё перепроверка по форме."""
    try:
        _personal_once(page, task, res)
    except (Halt, Skip):
        raise
    except Exception as exc:
        say(traceback.format_exc())
        diag(page, task, "personal_error")
        for s in ("name", "sex", "bday"):
            if s in task["steps"] and s not in res["done"] and s not in res["pending"] \
                    and s not in res["failed"]:
                res["failed"][s] = human_error(exc)


def _personal_recheck(page, task: dict, res: dict, pressed: set) -> None:
    """Что числится «не вышло», ещё раз смотрим на свежей форме: VK мог всё сохранить,
    а мы — прочитать раньше времени или споткнуться о страницу. Совпало — засчитываем,
    чтобы не гонять правку повторно."""
    left = [s for s in ("name", "sex", "bday") if s in task["steps"] and s in res["failed"]]
    if not left:
        return
    if time.monotonic() > task.get("deadline_at", float("inf")) - 90:
        say("«Мои данные»: на перепроверку времени нет")
        return
    try:
        open_personal(page)
        f = personal_fields(page)
    except (Halt, Skip):
        raise
    except Exception:
        return
    if not f:
        return

    def same(s):
        try:
            return personal_matches(task, f, s)
        except Exception:
            return False
    for _ in range(6):            # VK заполняет форму не сразу
        if all(same(s) for s in left):
            break
        pause(page, 800, 1200)
    for s in left:
        ok = same(s)
        if ok:
            say(f"«Мои данные»: {STEP_TEXT[s]} на странице уже как надо — "
                f"засчитываю (было: {res['failed'][s]})")
            res["failed"].pop(s)
            res["done"].append(s)
            if s not in pressed:
                res["same"].append(s)


def edit_personal(page, task: dict, res: dict) -> None:
    """Имя, фамилия, пол, дата рождения — одна форма «Мои данные», одна кнопка.
    VK иногда отвечает на сохранение «Что-то пошло не так» или молча не сохраняет часть
    полей — тогда ещё один заход, только по тому, что не сохранилось (как сделал бы человек).
    Перед вторым заходом и в конце — перепроверка по свежей форме."""
    pressed = res.setdefault("_pressed", set())     # по каким шагам жали «Сохранить»
    try:
        _personal_flow(page, task, res, pressed)
    finally:
        res.pop("_pressed", None)


def _personal_flow(page, task: dict, res: dict, pressed: set) -> None:
    _personal_guarded(page, task, res)
    _personal_recheck(page, task, res, pressed)
    # имя VK может молча отправить на проверку — повторная заявка на смену имени ни к чему,
    # поэтому его повторяем только после явного сбоя
    # пол и дату — ещё и после «не нажимается»: список мог быть занят, пока VK грузил форму
    def retry(s):
        why = res["failed"].get(s) or ""
        # не дошли до отправки: сбой страницы или форму не сохраняли из-за соседнего поля
        # и список, где выбор не прошёл: иначе повторялось одно имя, и VK получал новое имя
        # со старым полом
        stuck = why.startswith(("VK не ответил вовремя", "не сохраняли", "VK не принял выбор")) \
            or any(x in why for x in ("не нажимается", "не открылся", "нет нужного значения")) \
            or why.endswith("не открылась")
        if s == "name":       # имя — только если его ещё не отправляли
            return (why.startswith(GLITCH_TEXT) and AGAIN_TEXT not in why) or \
                (stuck and "name" not in pressed)
        return (why.startswith(("VK не сохранил", GLITCH_TEXT)) or stuck) and AGAIN_TEXT not in why
    again = [s for s in ("name", "sex", "bday") if s in task["steps"] and retry(s)]
    if not again:
        return
    if time.monotonic() > task.get("deadline_at", float("inf")) - 150:
        say("«Мои данные»: на второй заход времени нет")
        return
    say("«Мои данные»: VK сохранил не всё — ещё один заход: " + ", ".join(again))
    for s in again:
        res["failed"].pop(s)
    pause(page, 4000, 7000)
    n = len(res["same"])
    _personal_guarded(page, dict(task, steps=again), res)
    # в первый заход эти поля уже меняли: «уже было» про них было бы неправдой
    res["same"][n:] = [s for s in res["same"][n:] if s not in again or s not in pressed]
    _personal_recheck(page, task, res, pressed)


# «Мои данные» сохраняем в два приёма: сначала имя, фамилия и пол, потом дата рождения.
# Всё разом VK отвечал «Что-то пошло не так»: он проверяет форму на каждое изменение
# списка, и окно всплывало на выборе года (2026-12). Порядок — решение пользователя.
# Минус: VK считает смены личных данных («последняя попытка до …»), а здесь их две
SAVE_PARTS = (("name", "sex"), ("bday",))


def _personal_once(page, task: dict, res: dict) -> None:
    form = None
    for part in SAVE_PARTS:
        steps = [s for s in part if s in task["steps"]]
        if steps:
            form = _personal_part(page, task, res, steps, form)


def _personal_part(page, task: dict, res: dict, steps: list, form: dict | None = None):
    """Один приём: форма заново (или form — свежая после сверки прошлого приёма), выставили
    эти поля, «Сохранить», проверка. Вернёт свежую форму, если её можно править дальше."""
    tries, changed = 0, set()
    refused = 0                       # заходов, где форму отправили, а VK ответил сбоем
    while True:
        got = _personal_try_logged(page, task, res, steps, tries, form)
        form = None                   # второй раз — только с перезагрузкой
        if not got:
            return
        outcome, now, checks, sent = got
        if outcome.startswith("invalid:"):
            # VK подписал под полем, что так нельзя: этот шаг — с его словами, остальное
            # сохраняем заново без него (форма перезагрузится, наш ввод в поле уйдёт)
            _, step, bad = outcome.split(":", 2)
            gone = [step] if step in steps else list(steps)
            for s in gone:
                res["failed"][s] = f"VK не принимает: «{bad}»"
            steps[:] = [s for s in steps if s not in gone]
            if not steps:
                return
            continue
        changed |= now                    # поля, которые меняли хоть в одной попытке
        why = outcome[6:] if outcome.startswith("error:") else ""
        refused += why == GLITCH_TEXT and sent
        # повтор — только с запасом: после «Моих данных» ещё город, фото и закрытость
        if why in (GLITCH_TEXT, SAVE_OFF, NOT_SET, NAME_CRASH) and tries < SAVE_RETRIES and \
                refused <= SENT_RETRIES and \
                time.monotonic() < task.get("deadline_at", float("inf")) - 240:
            # как сделал бы человек: окно закрыли, страницу перезагрузили, сохранили ещё раз
            tries += 1
            if why == GLITCH_TEXT and sent and "name" in now and "name" in steps \
                    and not save_refused():
                # имя могло уже уйти на проверку, хоть VK и ответил сбоем: вторую заявку
                # не шлём — о нём решит перепроверка. Ответил VK ошибкой — он ничего не
                # принял, и имя набираем заново (иначе оставалось старым, 2026-12)
                steps.remove("name")
                res["failed"]["name"] = GLITCH_TEXT
                if not steps:
                    return
            say(f"«Мои данные»: {why} — перезагружаю страницу и сохраняю ещё раз ({tries})")
            diag(page, task, f"personal_save{tries}")
            pause(page, 3000, 6000)
            continue
        if why == NAME_CRASH:
            # имя не идёт — остальное (пол) сохраняем без него
            diag(page, task, "personal_name")
            res["failed"]["name"] = why
            steps.remove("name")
            if not steps:
                return
            tries = 0
            changed.discard("name")
            continue
        break
    if why:
        diag(page, task, "personal_save")
        for s in steps:
            res["failed"][s] = why + (AGAIN_TEXT if tries or refused > 1 else "")
        return
    sure = saved_for_sure(outcome)
    # имя сверяем всегда: VK мог отправить его на проверку, а окно показать то же самое
    if sure and "name" not in steps:
        say("«Мои данные»: VK подтвердил сохранение — без перезагрузки")
        res["done"] += steps
        res["same"] += [s for s in steps if s not in changed]
        pause(page, 1500, 2500)
        return None
    fresh = _personal_verify(page, task, res, steps, outcome, changed, checks)
    # сверка только что перезагрузила форму — дату выбираем на ней же, без второй подряд
    return fresh if sure and not any(s in res["failed"] for s in steps) else None


def _personal_try_logged(page, task: dict, res: dict, steps: list, tries: int,
                         form: dict | None = None):
    """_personal_try, а ответы VK на проверку полей (accountPersonal.validate…) — в журнал,
    если VK в них отказал: «Что-то пошло не так» всплывает и до «Сохранить», сразу после
    выбора в списке (2026-12) — значит, ругается сама проверка."""
    CHECKS.clear()
    CHECKING.clear()
    got_resp = CHECKS

    def is_check(q) -> bool:
        return q.method == "POST" and "validateprofileinfo" in (
            str(q.url) + (q.post_data or "")).lower()

    def on_request(q):
        try:
            if is_check(q):
                CHECKING.append(q)
        except Exception:
            pass

    def on_end(q):
        CHECKING[:] = [x for x in CHECKING if x is not q]

    def on_response(r):
        try:
            if is_check(r.request):
                got_resp.append(r)
        except Exception:
            pass
    events = (("response", on_response), ("request", on_request),
              ("requestfinished", on_end), ("requestfailed", on_end))
    try:
        for ev, fn in events:
            page.on(ev, fn)
    except Exception:
        pass
    try:
        return _personal_try(page, task, res, steps, tries, form)
    finally:
        for ev, fn in events:
            try:
                page.remove_listener(ev, fn)
            except Exception:
                pass
        log_checks(got_resp)


def log_checks(resps: list) -> None:
    """В журнал — проверки полей, где VK ответил не «success» (без токенов)."""
    bad = 0
    for r in resps[:12]:
        try:
            text = r.text() or ""
        except Exception:
            continue
        if '"success":true' in text.replace(" ", ""):
            continue
        bad += 1
        try:
            sent = r.request.post_data or ""
        except Exception:
            sent = ""
        say(f"проверка полей VK: ответ {r.status}: " + _SECRET_KV.sub(r"\1\2\3***", text)[:600])
        say("  ушло: " + _SECRET_KV.sub(r"\1\2\3***", sent)[:400])
    if resps and not bad:
        say(f"проверка полей VK: {len(resps)} раз, всё «success»")


def _personal_try(page, task: dict, res: dict, steps: list, tries: int,
                  form: dict | None = None):
    """Открыть форму заново (form — уже открыта), выставить что просили и «Сохранить». Вернёт
    (ответ press_save, что меняли, проверки даты); None — дальше делать нечего (итог уже
    в res). steps может сузиться — список меняем на месте."""
    f = form or personal_form(page)
    if f and tries:
        # после сбоя: что уже стоит как надо — VK всё же сохранил, его не трогаем
        now_ok = []
        for s in steps:
            try:
                if personal_matches(task, f, s):
                    now_ok.append(s)
            except Exception:
                pass
        res["done"] += now_ok
        steps[:] = [s for s in steps if s not in now_ok]
        if not steps:
            return None
    if not f:
        diag(page, task, "personal")
        try:
            lang = norm(page.evaluate("() => document.documentElement.lang"))
        except Exception:
            lang = ""
        # поля ищем по русским подписям: на другом языке формы «не будет»
        why = "форма «Мои данные» не открылась" + \
            (f" — страница не на русском (lang {lang})" if lang and not lang.startswith("ru") else "")
        for s in steps:
            res["failed"][s] = why
        return
    if "name" in steps:
        task["first"], task["last"] = one_alphabet(task["first"]), one_alphabet(task["last"])
    seen = body_lines(page)
    mark_old_bad(page, steps)
    want_sex = SEX_TEXT.get(task.get("sex"), "")
    # дату выбрали наугад: если на странице уже полная дата этого года — оставляем её
    checks = personal_checks(task, f, bool(task.get("bday_keep_year"))) if "bday" in steps else ()
    miss, changed, typed = {}, [], set()
    if "sex" in steps:
        if not f["sex"].count():
            miss["sex"] = "список «Пол» не найден"
        elif norm(value_of(f["sex"].first)) != want_sex:
            why = choose(page, f["sex"].first, lambda t: norm(t) == want_sex, "Пол")
            if why:
                miss["sex"] = why
            else:
                changed.append("sex")
    if "bday" in steps:
        if len(f["date"]) != 3:
            miss["bday"] = "списки даты рождения не найдены"
        else:
            rows = list(zip(f["date"], checks, ("день", "месяц", "год")))
            if int(task["bday"].split(".")[0]) > 28:
                # чисел 29–31 нет в списке, пока в анкете короткий месяц (30.10 при феврале —
                # «нет нужного значения», 2.1.1, 2026-12): сначала месяц и год, потом день
                rows = rows[1:] + rows[:1]
            for el, ok, what in rows:
                if ok(value_of(el)):
                    continue
                why = choose(page, el, ok, what)
                if why:
                    miss["bday"] = why
                    break
                changed.append("bday")
    # имя — последним: VK проверяет форму на каждое изменение, и с новым именем при
    # старом (женском) поле и девичьей фамилии отвечал ошибкой — окно «Что-то пошло не
    # так» закрывало список пола, и пол не выбирался (4.1.5, 2026-12)
    if "name" in steps:
        # оба поля — до первого ввода: иначе осталась бы новая фамилия со старым именем
        if not (f["first"].count() and f["last"].count()):
            miss["name"] = "поле имени не найдено"
        else:
            for key in ("first", "last"):
                if norm(value_of(f[key].first)) != norm(task[key]):
                    type_into(page, f[key].first, task[key])
                    changed.append("name")
                    typed.add(key)
    # окно сбоя всплыло, пока выбирали, — сохранять нечего: перезагрузка и заново
    if GLITCH_TEXT in miss.values() or (changed and glitch_open(page)):
        close_glitch(page)
        return "error:" + GLITCH_TEXT, set(changed), checks, False
    if miss:
        diag(page, task, "personal")
        res["failed"].update(miss)
        flaky = any("не найден" not in why for why in miss.values())
        if ("bday" in miss and "bday" in changed) or (flaky and changed):
            # дату поменяли наполовину (день есть, месяца нет) — такую форму не сохраняем.
            # И вообще не сохраняем частично, если список был, но выбор не прошёл: VK
            # считает смены личных данных, а лишнее сохранение тратит одну
            for s in steps:
                res["failed"].setdefault(s, "не сохраняли: " + "; ".join(miss.values()))
            return
        # списка на странице нет вовсе — остальное сохраняем без него: пол не держит имя
        steps[:] = [s for s in steps if s not in miss]
        if not steps:
            return
    if not changed:
        res["done"] += steps                      # всё уже так, как просили — не сохраняем
        if not tries:                             # после сбоя совпало — VK всё же сохранил
            res["same"] += steps
        return None
    # VK проверяет поля, пока их меняют: даём ему договорить, и если он подписал под
    # полем, что так нельзя, — не жмём «Сохранить» вслепую (ответом было бы «Что-то
    # пошло не так»), а пишем его же слова
    leave_field(page)
    settle(page)
    step, bad = form_errors(page, seen)
    if bad and typed and NAME_BAD in bad.lower():
        verdict = ""
        for _ in range(12):                # на медленном прокси ответ идёт дольше
            verdict = name_verdict(task, typed)
            if verdict:
                break
            pause(page, 800, 1200)
        if verdict == "ok":
            say("имя: VK его принял, подпись «на одном языке» — от прошлой проверки")
            bad = ""
        elif verdict != "bad" and CHECKS:   # проверок не видели вовсе — верим подписи
            say("имя: " + ("VK ответил сбоем на проверку имени" if verdict else
                           "VK не ответил на проверку имени"))
            return "error:" + NAME_CRASH, set(changed), checks, False
    if bad:
        diag(page, task, "personal_invalid")
        return f"invalid:{step}:{bad}", set(changed), checks, False
    # перед «Сохранить» — всё ли на форме так, как просили: сохранять недозаполненное
    # нельзя (VK отвечает «Что-то пошло не так», а смена данных у него на счету)
    off = [s for s in steps if not personal_matches(task, f, s)]
    if off:
        say("перед «Сохранить» на форме не то: " + ", ".join(
            f"{s} = «{form_value(f, s)}»" for s in off) + " — не сохраняю")
        diag(page, task, "personal_unset")
        return "error:" + NOT_SET, set(changed), checks, False
    res.setdefault("_pressed", set()).update(s for s in steps if s in changed)
    outcome = press_save(page, f["save"].first, grey_ok=True)
    # «Что-то пошло не так» — как человек: окно закрыли (press_save уже), пару секунд
    # подождали и нажали «Сохранить» ещё раз на той же странице (пользователь, 2026-12).
    # Имя — только если VK ответил ошибкой (не принял): иначе оно могло уйти на проверку
    for again in range(SAME_PAGE_RESAVES):
        if outcome != "error:" + GLITCH_TEXT or ("name" in changed and not save_refused()):
            break
        say(f"«Мои данные»: {GLITCH_TEXT} — закрыл окно, жму «Сохранить» ещё раз ({again + 1})")
        pause(page, 2500, 4000)
        outcome = press_save(page, f["save"].first, grey_ok=True)
    return outcome, set(changed), checks, True


def form_value(f: dict, s: str) -> str:
    """Что сейчас на форме по шагу — для журнала."""
    try:
        if s == "name":
            return f"{value_of(f['first'].first)} {value_of(f['last'].first)}"
        if s == "sex":
            return value_of(f["sex"].first)
        if s == "bday":
            return " ".join(value_of(el) for el in f["date"])
    except Exception:
        pass
    return "?"


def leave_field(page) -> None:
    """Уйти из последнего поля, как человек кликом мимо: пока фокус в списке (год), VK
    может не засчитать выбор, и «Сохранить» остаётся бледной (пользователь, 2026-12)."""
    try:
        page.evaluate("() => { const a = document.activeElement;"
                      " if (a && a !== document.body && a.blur) a.blur(); }")
    except Exception:
        pass
    # мышью мимо не кликаем: слева меню id.vk.ru, клик мог бы увести со страницы
    pause(page, 500, 900)


def settle(page) -> None:
    """Пауза перед «Сохранить» на «Моих данных»: после каждого изменения VK шлёт проверку
    полей (validateProfileInfo) — жмём, когда она вернулась. Сразу после выбора VK отвечал
    «Что-то пошло не так», а то же самое руками сохранялось (2026-12). Ждём сами проверки:
    networkidle на уже загруженной странице срабатывает сразу, даже если запрос в пути."""
    pause(page, 2000, 3000)
    try:
        page.wait_for_load_state("networkidle", timeout=6000)
    except Exception:
        pass                          # у VK бывают долгие фоновые запросы — не ждём их
    for i in range(20):               # до ~10 с
        if not CHECKING:
            if i:
                say(f"проверка полей VK вернулась ещё через ~{i // 2 + 1} с")
            return
        pause(page, 400, 600)
    say("проверка полей VK не вернулась за ~10 с — дальше без неё")


def _personal_verify(page, task: dict, res: dict, steps: list, outcome: str,
                     changed: set, checks) -> dict | None:
    """Сверка по свежей форме; вернёт эту форму."""
    # сверяем по форме после перезагрузки: на этой же странице в полях то, что выбрали
    # мы сами, а не то, что VK сохранил (бывало, молча сохранял не всё). Запрос
    # сохранения press_save дождался (или ждал его ~25 с) — перезагрузка его не оборвёт
    pause(page, 800, 1400)
    f = personal_form(page)
    if not f:
        diag(page, task, "personal_check")
        for s in steps:
            res["failed"][s] = "сохранили, но форма после перезагрузки не открылась — " \
                               "проверьте профиль"
        return

    def matches(s):
        if s == "bday":           # те же проверки, что при выборе (случайная дата — по году)
            return len(f["date"]) == 3 and all(ok(value_of(el)) for el, ok in zip(f["date"], checks))
        return personal_matches(task, f, s)
    # VK заполняет форму не сразу: «не совпало» — ещё несколько секунд смотрим,
    # прежде чем писать «не сохранил» (1.1.6, 2026-12: сохранилось, а мы прочли рано)
    for _ in range(8):
        try:
            if all(matches(s) for s in steps):
                break
        except Exception:
            pass
        pause(page, 800, 1200)
    text = body(page)
    for s in steps:
        try:
            got = matches(s)
        except Exception:
            got = False
        if got:
            res["done"].append(s)
        elif s == "name" and (outcome == "moderation" or any(m in text for m in MODERATION)):
            res["pending"].append(s)
        else:
            res["failed"][s] = {"name": "VK не сохранил имя", "sex": "VK не сохранил пол",
                                "bday": "VK не сохранил дату рождения"}[s]
    res["same"] += [s for s in steps if s not in changed and s in res["done"]]
    if any(s in res["failed"] for s in steps):
        diag(page, task, "personal_check")
    return f


def city_part(text) -> str:
    """Название города из поля или подсказки: «Москва, Россия» → «москва»."""
    return norm(re.split(r"[,\n(]", str(text or ""), maxsplit=1)[0])


# первый непустой кусок текста подсказки — само название, дальше область
FIRST_TEXT = """e => { const w = document.createTreeWalker(e, NodeFilter.SHOW_TEXT);
  let n; while ((n = w.nextNode())) { const t = n.textContent.trim(); if (t) return t; }
  return ''; }"""


def city_want(text: str) -> tuple[str, str]:
    """«Киров, Калужская область» → («киров», «калужская область»): одноимённые
    города VK различает по области, её можно дописать через запятую."""
    name, _, region = str(text or "").partition(",")
    return city_part(name), norm(region)


def option_matches(o, want: str, region: str) -> bool:
    """Подсказка VK: «Киров» отдельной строкой, под ней «Кировская область»."""
    try:
        name = city_part(o.evaluate(FIRST_TEXT))
        full = norm(o.inner_text(timeout=2000))
    except Exception:
        return False
    return name == want and (not region or region in full)


# подсказка пустого поля — не название города
CITY_EMPTY = re.compile(r"(не указан|не выбран|выберите|укажите|выбрать|введите)\b")


def city_now(box) -> str:
    """Какой город сейчас в поле: значение input, иначе строки самого блока
    (подпись «Город» пропускаем)."""
    el = box.first.get_by_role("combobox")
    if not el.count():
        el = box.first.locator("input")
    if el.count():
        got = city_part(value_of(el.first))
        if got and not CITY_EMPTY.match(got):
            return got
    try:
        lines = [city_part(x) for x in box.first.inner_text(timeout=3000).splitlines()]
    except Exception:
        return ""
    return next((x for x in lines if x and x != "город" and not CITY_EMPTY.match(x)), "")


def city_loaded(page, box, want: str = "") -> str:
    """city_now, но с ожиданием: поле появляется раньше своего значения (до ~6 с). want —
    город только что сохранили: ждём именно его до ~15 с, прежде чем писать «не сохранил»
    (8.2.2, 2026-12: сохранился, а прочли рано)."""
    got = ""
    for _ in range(20 if want else 8):
        got = city_now(box)
        if got and (not want or got == want):
            return got
        pause(page, 600, 900)
    return got


def pick_city(page, want: str, region: str) -> bool:
    """Нажать подсказку с этим городом. Подсказки VK грузит с сервера — ждём до ~15 с.
    Точное совпадение названия: «Киров» не должен стать «Кировском»; одноимённых без
    области — первый, VK ставит выше самый крупный."""
    for _ in range(12):
        try:
            opts = page.get_by_role("option").all()
        except Exception:
            opts = []
        for o in opts:
            if option_matches(o, want, region):
                try:
                    o.click(timeout=5000)
                    return True
                except Exception:
                    continue
        pause(page, 900, 1400)
    return False


CITY_LOST = "VK не сохранил город"
CITY_AGAIN = (CITY_LOST, "поле «Город» не найдено", "VK не предложил город", GLITCH_TEXT, SAVE_OFF)


def edit_city(page, task: dict, res: dict) -> None:
    """Город — в редактировании профиля на самом VK (в VK ID его нет). Не вышло — ещё один
    заход на свежей странице: VK бывает молча не сохраняет (8.2.2, 2026-12)."""
    if "city" not in task["steps"]:
        return
    _city_once(page, task, res)
    why = res["failed"].get("city") or ""
    if not why.startswith(CITY_AGAIN) or \
            time.monotonic() > task.get("deadline_at", float("inf")) - 180:
        return
    say(f"город: {why} — ещё один заход")
    res["failed"].pop("city")
    pause(page, 4000, 7000)
    _city_once(page, task, res)
    # после первого захода «уже стоял» — это он и поставил
    if why == CITY_LOST and "city" in res["same"]:
        res["same"].remove("city")


def _city_once(page, task: dict, res: dict) -> None:
    goto(page, CONTACTS_URL)
    box = page.locator("[data-testid=profile-edit-contacts-city]")
    if not appear(box):
        diag(page, task, "city")
        res["failed"]["city"] = "поле «Город» не найдено"
        return
    el = box.first.get_by_role("combobox")
    if not el.count():
        el = box.first.locator("input")
    want, region = city_want(task["city"])
    # в поле видно только название: с областью сверить нельзя — тогда выбираем заново
    was = city_loaded(page, box)
    if was == want and not region:
        res["done"].append("city")
        res["same"].append("city")
        return
    type_into(page, el.first, task["city"].split(",")[0].strip())
    pause(page, 1500, 2500)
    if not pick_city(page, want, region):
        diag(page, task, "city_pick")
        page.keyboard.press("Escape")
        res["failed"]["city"] = f"VK не предложил город «{task['city']}»"
        return
    pause(page, 600, 1200)
    outcome = press_save(page, page.locator("[data-testid=profile-edit-save-button]").first)
    if outcome == "error:" + SAVE_OFF and was == want:
        # выбрали тот же город с той же областью — менять VK нечего, кнопка не зажглась
        say("город: «Сохранить» не зажглась, а город уже этот — засчитываю")
        res["done"].append("city")
        res["same"].append("city")
        return
    if outcome.startswith("error:"):
        diag(page, task, "city_save")
        res["failed"]["city"] = outcome[6:]
        return
    pause(page, 1500, 2500)
    if saved_for_sure(outcome):
        say("город: VK подтвердил сохранение — без перезагрузки")
        res["done"].append("city")
        return
    goto(page, CONTACTS_URL)
    box = page.locator("[data-testid=profile-edit-contacts-city]")
    now = city_loaded(page, box, want) if appear(box) else None
    if now == want:
        res["done"].append("city")
    else:
        say(f"город: ответ на сохранение «{outcome}», после перезагрузки в поле " +
            ("ничего" if not now else f"«{now}»") + f", а нужен «{want}»")
        diag(page, task, "city_check")
        res["failed"]["city"] = CITY_LOST


def avatar_now(page, uid: str) -> str:
    """Адрес аватарки без ожидания ('' — её сейчас нет)."""
    try:
        img = page.locator(f"#profile_avatar_{uid} img")
        return (img.first.get_attribute("src", timeout=1000) or "") if img.count() else ""
    except Exception:
        return ""


def avatar_src(page, uid: str) -> str:
    try:
        return page.locator(f"#profile_avatar_{uid} img").first.get_attribute(
            "src", timeout=3000) or ""
    except Exception:
        return ""


def photo_key(src: str) -> str:
    """Картинка без сервера и параметров: у того же фото VK отдаёт адрес с другим sun…
    и ?quality=…, и по целому адресу старое фото сошло бы за новое."""
    return urlsplit(src or "").path


def photo_confirm(page, uid: str, before: str, ms: int):
    """Кнопка подтверждения кадра; ждём до ms: большое фото на медленном прокси грузится
    долго. None — не появилась или аватарка уже сменилась и без неё."""
    waited = 0
    while True:
        dlg = page.get_by_role("dialog")
        for b in reversed((dlg.last if dlg.count() else page).get_by_role(
                "button", name=PHOTO_OK).all()):
            if b.is_visible() and b.is_enabled():
                return b
        if waited >= ms:
            return None
        if before and photo_key(avatar_now(page, uid)) not in ("", photo_key(before)):
            return None
        pause(page, 900, 1100)
        waited += 1000


PHOTO_ITEM = "Изменить фото"
# У страницы без фото пункт называется иначе. Такой берём, только если он появился после
# нажатия на аватарку: «Загрузить фото» на самой странице — это альбом
PHOTO_ITEM_ELSE = (r"^(изменить|обновить|сменить|загрузить|добавить|установить|поставить|выбрать)"
                   r"( другое| новое| другую| новую)?( фото| фотографию| аватарку| аватар)( профиля)?$")
# Метка на всём, что было видно до нажатия; потом — пункты, появившиеся после него
MARK_PAGE = """() => document.querySelectorAll('body *').forEach(e => {
  const r = e.getBoundingClientRect();
  if (r.width > 0 && r.height > 0) e.setAttribute('data-vke-was', '1');
  else e.removeAttribute('data-vke-was'); })"""
NEW_ITEMS = r"""(pat) => { const rx = new RegExp(pat, 'i');
  document.querySelectorAll('[data-vke-ava]').forEach(e => e.removeAttribute('data-vke-ava'));
  const own = e => [...e.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent)
    .join(' ').replace(/\s+/g, ' ').trim();
  const fresh = [...document.querySelectorAll('body *:not([data-vke-was])')].filter(e => {
    const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0 && own(e); });
  const hit = fresh.filter(e => rx.test(own(e)));
  if (hit.length === 1) hit[0].setAttribute('data-vke-ava', '1');
  return fresh.map(e => own(e).slice(0, 40)).slice(0, 12); }"""


def photo_menu_item(page):
    """«Изменить фото» в меню аватарки. VK рисует меню то окном, то выпадающим списком
    под аватаркой (1.1.1, 2026-12) — ищем в окне, в меню, а иначе единственный видимый
    пункт с этим текстом на странице."""
    def shown(loc):
        try:
            return [el for el in loc.all()[:5] if el.is_visible()]
        except Exception:
            return []
    for scope in ("[role=dialog]", "[role=menu]"):
        found = shown(page.locator(scope).get_by_text(PHOTO_ITEM, exact=True))
        if found:
            return found[0]
    found = shown(page.get_by_text(PHOTO_ITEM, exact=True))
    return found[0] if len(found) == 1 else None


def open_photo_menu(page, uid: str, choosers: list) -> tuple[object, str]:
    """Нажать аватарку и дождаться пункта смены фото: (пункт, "") или (None, почему нет).
    Выбор файла открылся сразу, без меню, — (None, ""). Меню рисуется скриптом, а нажатие
    до его загрузки уходит в пустоту: ждём до ~8 с, жмём ещё раз, потом — на
    перезагруженной странице, и наконец клавишей Enter: аватарка — кнопка «меню»
    (4.1.2, 2026-12: страница открыта, а меню после нажатия нет)."""
    items, opened = [], False
    for how in ("нажатие", "второе нажатие", "после перезагрузки", "Enter"):
        if how == "после перезагрузки":
            say("фото: меню аватарки нет — перезагружаю страницу")
            goto(page, PAGE_URL.format(uid=uid))
            if not appear(page.locator(f"#profile_avatar_{uid}")):
                break
            pause(page, 2500, 4000)
        try:
            page.evaluate(MARK_PAGE)
            ava = page.locator(f"#profile_avatar_{uid}").first
            if how == "Enter":
                ava.press("Enter", timeout=8000)
            else:
                ava.click(timeout=8000)
        except Exception as exc:
            say(f"фото: аватарка не нажалась ({exc.__class__.__name__})")
            continue
        for _ in range(8):
            pause(page, 800, 1200)
            if choosers:
                return None, ""
            item = photo_menu_item(page)
            if item is not None:
                return item, ""
            try:
                items = page.evaluate(NEW_ITEMS, PHOTO_ITEM_ELSE) or []
                other = page.locator("[data-vke-ava]")
                if other.count():
                    say("фото: в меню аватарки вместо «Изменить фото» — "
                        f"«{norm(other.first.inner_text(timeout=2000))}»")
                    return other.first, ""
            except Exception:
                items = []
        opened = opened or bool(items)
        say(f"фото: меню аватарки ({how}) — появилось: " +
            (", ".join(f"«{x}»" for x in items) or "ничего"))
        if how != "Enter":           # последнее, что открылось, — оставляем для снимка
            page.keyboard.press("Escape")
            pause(page, 800, 1400)
    return None, "в меню аватарки нет «Изменить фото»" if opened else "меню аватарки не открылось"


def unpublish(page, btn) -> str:
    """Снимает галки «в историю» / «на стену» рядом с кнопкой btn. '' — снято или их нет,
    иначе подпись галки, которая не снялась."""
    def publish_on():
        try:
            boxes = btn.evaluate(FIND_BOXES) or []
        except Exception:
            return []
        # включённая галка без подписи: не знаем, не публикация ли это — не подтверждаем
        return [b for b in boxes if b.get("on") and
                (PUBLISH.search(b.get("text") or "") or not norm(b.get("text")))]
    for _ in range(6):
        on = publish_on()
        if not on:
            return ""
        b = on[0]
        if not norm(b.get("text")):
            return "без подписи"
        say("фото: снимаю галку «" + norm(b["text"])[:60] + "»")
        try:
            page.locator(f'[data-vke-boxc="{b["i"]}"]').first.click(timeout=3000)
        except Exception:
            pass
        pause(page, 400, 800)
        if any(x["i"] == b["i"] for x in publish_on()):
            # подпись не переключила — жмём саму галку
            try:
                page.locator(f'[data-vke-box="{b["i"]}"]').first.evaluate("e => e.click()")
            except Exception:
                pass
            pause(page, 400, 800)
            left = [x for x in publish_on() if x["i"] == b["i"]]
            if left:
                return norm(left[0]["text"])[:80]
    on = publish_on()
    return norm(on[0]["text"])[:80] if on else ""


def edit_photo(page, task: dict, res: dict, uid: str) -> None:
    """Фото: своя страница → меню аватарки → «Изменить фото» → файл → подтвердить кадр."""
    if "photo" not in task["steps"]:
        return
    goto(page, PAGE_URL.format(uid=uid))
    av = page.locator(f"#profile_avatar_{uid}")
    if not appear(av):
        diag(page, task, "photo")
        res["failed"]["photo"] = "аватарка на странице не найдена"
        return
    before = avatar_src(page, uid)
    # Выбор файла ловим событием: на живом VK он открывается сразу по «Изменить фото»
    # (разведка 2026-12), запасной путь — кнопка в окне загрузки. Иначе
    # кнопкой в окне загрузки. Всё ищем ТОЛЬКО внутри окна: «Загрузить фото» на самой
    # странице — это альбом.
    choosers, uploaded = [], False

    def on_chooser(fc):          # обычная функция: встроенный метод Playwright не примет
        choosers.append(fc)
    page.on("filechooser", on_chooser)
    try:
        item, why = open_photo_menu(page, uid, choosers)
        if why:
            diag(page, task, "photo_menu")
            page.keyboard.press("Escape")
            res["failed"]["photo"] = why
            return
        if item is not None:
            item.click(timeout=8000)
            pause(page, 2000, 3000)
        dlg = page.get_by_role("dialog")
        if not choosers and dlg.count():
            pick = dlg.last.get_by_role("button", name=re.compile(r"выбрать|загрузить", re.I))
            if pick.count() and pick.first.is_visible():
                pick.first.click()
                for _ in range(12):
                    if choosers:
                        break
                    pause(page, 400, 600)
        if choosers:
            choosers[0].set_files(task["photo"])
            uploaded = True
        elif dlg.count() and dlg.last.locator("input[type=file]").count():
            dlg.last.locator("input[type=file]").first.set_input_files(task["photo"])
            uploaded = True
    finally:
        page.remove_listener("filechooser", on_chooser)
    if not uploaded:
        diag(page, task, "photo_upload")
        page.keyboard.press("Escape")
        res["failed"]["photo"] = "не открылся выбор файла"
        return
    pause(page, 3000, 5000)
    watch(page)
    # кадр и миниатюра: VK просит подтвердить один-два раза
    confirmed = False
    for _ in range(4):
        btn = photo_confirm(page, uid, before, 6000 if confirmed else PHOTO_WAIT_MS)
        if btn is None:
            break
        left = unpublish(page, btn)
        if left:
            diag(page, task, "photo_publish")
            page.keyboard.press("Escape")
            res["failed"]["photo"] = f"не снялась галка «{left}» — фото не сохраняли, " \
                                     "чтобы не вышло поста"
            return
        btn.click()
        confirmed = True
        pause(page, 2500, 4000)
        watch(page)
    goto(page, PAGE_URL.format(uid=uid))
    appear(page.locator(f"#profile_avatar_{uid}"))
    after = avatar_src(page, uid)
    # прежний адрес не прочитался — сравнить не с чем: верим, только если кадр подтвердили
    if after and photo_key(after) != photo_key(before) and (before or confirmed):
        res["done"].append("photo")
    else:
        diag(page, task, "photo_check")
        res["failed"]["photo"] = "фото не сменилось" + \
            ("" if confirmed else " — кнопка сохранения кадра так и не появилась")


def privacy_value(page) -> dict:
    """Строка «Закрытый профиль». Настройки дорисовываются скриптом: ждём до ~15 с, нет —
    перезагружаем и ждём ещё раз (как строку «Язык», см. find_lang_btn)."""
    got = {}
    for attempt in range(2):
        if attempt:
            say("приватность: строки нет — перезагружаю настройки")
        goto(page, PRIVACY_URL)
        for _ in range(12):
            try:
                got = page.evaluate(FIND_PRIV) or {}
            except Exception:             # страница как раз перезагружается
                got = {"why": "настройки приватности не прочитались"}
            if not got.get("why"):
                return got
            pause(page, 1000, 1500)
    return got


def priv_confirm_buttons(page) -> list:
    """Видимые кнопки подтверждения закрытия профиля: в окне (role=dialog) или
    «Всё равно закрыть профиль» где угодно на странице."""
    found = []
    try:
        dlg = page.get_by_role("dialog")
        if dlg.count() and dlg.last.is_visible():
            found = [b for b in dlg.last.get_by_role("button", name=PRIV_OK).all() if b.is_visible()]
        if not found:
            found = [b for b in page.get_by_role("button", name=PRIV_ANYWAY).all() if b.is_visible()]
    except Exception:
        pass
    return found


def edit_private(page, task: dict, res: dict) -> None:
    """Закрытый профиль: Настройки → Приватность → «Закрытый профиль» → «Закрытый»."""
    if "private" not in task["steps"]:
        return
    got = privacy_value(page)
    if got.get("why"):
        diag(page, task, "private")
        res["failed"]["private"] = got["why"]
        return
    if got.get("value") == "закрытый":
        res["done"].append("private")
        res["same"].append("private")
        return
    before = notices(page)
    page.locator("[data-vke-priv]").first.click(timeout=8000)
    pause(page, 1000, 1800)
    n = page.evaluate(FIND_PRIV_OPT)
    if n != 1:
        diag(page, task, "private_menu")
        page.keyboard.press("Escape")
        res["failed"]["private"] = ("в списке нет пункта «Закрытый»" if not n
                                    else f"пунктов «Закрытый» {n} — не знаю, какой нажать")
        return
    asked = []

    def on_dialog(d):            # системный вопрос браузера: Playwright сам бы отказал
        asked.append(norm(d.message))
        try:
            ok = d.type != "alert" and any(m in norm(d.message) for m in PRIV_ASK)
            d.accept() if ok or d.type == "alert" else d.dismiss()
        except Exception:
            pass
    page.on("dialog", on_dialog)
    try:
        page.locator("[data-vke-privopt]").first.click(timeout=8000)
        pause(page, 1500, 2500)
    finally:
        page.remove_listener("dialog", on_dialog)
    if asked:
        say("закрытый профиль: браузер спросил «" + asked[0][:120] + "»")
    watch(page, before)
    # VK переспрашивает окном «Закрытие профиля» — подтверждаем кнопкой этого окна.
    # Окно появляется не сразу: ждём его несколько секунд
    for _ in range(6):
        ok = priv_confirm_buttons(page)
        if ok:
            say("закрытый профиль: VK переспросил — подтверждаю")
            ok[0].click(timeout=5000)
            pause(page, 1500, 2500)
            watch(page, before)
            break
        pause(page, 600, 900)
    pause(page, 1000, 2000)
    got = privacy_value(page)
    if got.get("value") == "закрытый":
        res["done"].append("private")
    else:
        diag(page, task, "private_check")
        res["failed"]["private"] = "VK не закрыл профиль" + \
            (f" — в настройках «{got['value']}»" if got.get("value") else "")


# --- сборка -----------------------------------------------------------------

def find_profile(task: dict) -> dict:
    try:
        profiles = [p for p in undetectable.list_profiles() if isinstance(p, dict)]
    except undetectable.UndetectableError as exc:
        raise Skip(f"антик не ответил: {exc}", state="antik") from None
    if not profiles:
        raise Skip("антик вернул пустой список профилей", state="antik")
    pid = str(task.get("profile_id") or "")
    if pid:
        for p in profiles:
            if str(p.get("id")) == pid:
                return p
    want = undetectable.norm_name(task["name"])
    same = [p for p in profiles if undetectable.norm_name(p.get("name")) == want]
    if not same:
        raise Skip("профиля нет в антике")
    if len(same) > 1:
        raise Skip(f"в антике {len(same)} профиля с этим именем — не знаю, какой править")
    return same[0]


def run(task: dict) -> dict:
    # same — шаги, где на странице уже было то, что просили: их не трогали
    res = {"done": [], "pending": [], "failed": {}, "same": [], "stage": "preflight"}
    deadline = time.monotonic() + float(task.get("budget") or 600)
    task["deadline_at"] = deadline     # шагам с повтором: не выйти за своё время
    lock = ProcessLock(Path(task["run_lock"])) if task.get("run_lock") else None
    try:
        if lock and not lock.acquire():
            raise Skip("прежняя правка ещё идёт — повторите позже")
        prof = find_profile(task)
        why = check_vk.busy_reason(str(prof["id"]), prof.get("name") or "",
                                   str(prof.get("cloud_id") or ""))
        if why:
            raise Skip("занят: " + why)

        def inspect(context, page):
            try:
                return steps(context, page)
            except Halt:
                # без снимка остановку не проверить: на экране могла быть и не капча
                diag(page, task, "halt")
                raise

        def steps(context, page):
            guard_promo(page)
            uid = preflight(context, page, task)
            ensure_russian(page, task, res)
            res["stage"] = "steps"
            jobs = ((edit_personal, ("name", "sex", "bday"), ()),
                    (edit_city, ("city",), ()),
                    (edit_photo, ("photo",), (uid,)),
                    (edit_private, ("private",), ()))
            first = True
            for fn, owns, extra in jobs:
                if not any(s in task["steps"] for s in owns):
                    continue
                if time.monotonic() > deadline:
                    # своё время вышло: дальше не правим, а закрываем профиль сами —
                    # иначе сайт убьёт скрипт и окно останется открытым
                    for s in owns:
                        if s in task["steps"]:
                            res["failed"][s] = "не хватило времени — шаг не делали"
                    continue
                if not first:
                    pause(page, 6000, 15000)
                first = False
                try:
                    fn(page, task, res, *extra)
                except (Halt, Skip):
                    raise
                except Exception as exc:
                    say(traceback.format_exc())
                    diag(page, task, fn.__name__)
                    for s in owns:
                        if s in task["steps"] and s not in res["done"] \
                                and s not in res["pending"] and s not in res["failed"]:
                            res["failed"][s] = human_error(exc)
            return check_vk.ALIVE, ""

        verdict, detail = check_vk.check(prof, inspect=inspect, hold_min=HOLD_MIN)
        if res["stage"] == "preflight":
            # check сам ответил «занят» — до окна дело не дошло
            raise Skip(f"занят: {detail}" if verdict == check_vk.BUSY else (detail or verdict))
    except Skip as exc:
        res.update(message=str(exc), state=exc.state)
    except Halt as exc:
        res.update(message=str(exc), halt=True, state="halt")
    except check_vk.LeftOpen as exc:
        res["warn"] = "профиль не закрылся — закройте его в антике"
        stop = exc.__context__
        if isinstance(stop, Halt):
            # остановку VK не теряем, даже если окно потом не закрылось
            res.update(message=str(stop), halt=True, state="halt")
        elif isinstance(stop, Skip):      # и причину «не трогали» (разлогинен и т.п.)
            res.update(message=str(stop), state=stop.state)
    except undetectable.UndetectableTransportError:
        res.update(message="антик не ответил", state="antik")
    except Exception as exc:
        say(traceback.format_exc())
        res.update(message=human_error(exc))
    finally:
        if lock:
            lock.release()
    return finish(task, res)


def finish(task: dict, res: dict) -> dict:
    steps = task["steps"]
    # шаги, до которых не дошли (остановка, сбой окна): «не делали»
    if res["stage"] == "steps":
        for s in steps:
            if s not in res["done"] and s not in res["pending"] and s not in res["failed"]:
                res["failed"][s] = res.get("message") or "не дошли"
    ok = len(res["done"]) + len(res["pending"])
    if res["stage"] == "preflight":
        res["status"] = "skipped"
    elif not res["failed"]:
        res["status"] = "ok"
    else:
        res["status"] = "partial" if ok else "failed"
    if not res.get("message"):
        res["message"] = "; ".join(f"{STEP_TEXT.get(s, s)}: {why}"
                                   for s, why in res["failed"].items())
    if res.get("warn"):
        res["message"] = "; ".join(x for x in (res["message"], res["warn"]) if x)
    return res


def main() -> None:
    # ответ и предупреждения check_vk («⚠ …») — в UTF-8: в трубе сайта на Windows
    # по умолчанию cp1251, и такой символ уронил бы скрипт уже после правок
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    raw = sys.stdin.read()
    try:
        task = json.loads(raw)
        assert isinstance(task, dict) and task.get("name") and task.get("vk_id")
        task["steps"] = [s for s in task.get("steps") or [] if s in STEPS]
    except Exception:
        print(json.dumps({"status": "skipped", "stage": "preflight",
                          "message": "задание не по формату"}))
        return
    print(json.dumps(run(task), ensure_ascii=True), flush=True)


if __name__ == "__main__":
    main()
