"""Логика входа в VK через уже открытый браузер Undetectable (Playwright по CDP).

Самая хрупкая часть — вёрстка формы VK ID меняется, поэтому:
  * факт авторизации определяем по куке `remixsid` (ставится только после входа) —
    это не зависит от вёрстки;
  * сам ввод логина/пароля пробуем по нескольким селекторам;
  * на каждом шаге делаем скриншот в logs/ для отладки.

Актуальный поток VK ID (июнь 2026):
  1. Лендинг показывает вход по QR. Поля логина нет — сначала жмём
     «Other sign-in options» / «Другой способ входа».
  2. Появляется поле телефона (вкладки Phone / Email) и кнопка «Sign in».
  3. Дальше либо экран пароля, либо «no password flow» — VK шлёт SMS-код
     (в MVP не обрабатываем, возвращаем NEEDS_2FA).

Капча: при наличии RUCAPTCHA_API_KEY и прокси аккаунта пробуем решить её через
Rucaptcha (VKCaptchaTask) и продолжить вход. Без ключа/прокси или если сервис не
справился — возвращаем CAPTCHA (нужен человек), как и раньше.
"""

import json
import logging
import os
import random
import re
import uuid
from pathlib import Path
from urllib.parse import urlparse

import cookie_convert
from captcha_solver import CaptchaSolverError, get_api_key, solve_vk_captcha

LOGS_DIR = Path(__file__).parent / "logs"

# Ход капчи пишем в ОБЩИЙ лог бота: служба запускается планировщиком без консоли,
# и print уходил в никуда — причина отказа терялась. Логгер — потомок 'vkbot',
# так что сообщения попадают в logs/bot.log через его хендлеры.
_clog = logging.getLogger("vkbot.captcha")


def _say(msg: str) -> None:
    """Сообщение о ходе капчи в лог; при одиночном запуске скрипта (лог никуда не
    настроен) дополнительно печатаем, чтобы человек видел происходящее."""
    _clog.info(msg)
    if not logging.getLogger("vkbot").handlers:
        print(msg)

# Сколько ждать смену экрана/появление куки (× 500мс). На медленных прокси VK
# ставит remixsid не сразу — короткое окно даёт ложный 'failed'. ~30с по умолчанию.
WAIT_ATTEMPTS = int(os.environ.get("VK_LOGIN_WAIT_ATTEMPTS", "60"))
# Сколько раз (× 500мс) ждать стартовый экран после куков: «Продолжить как»,
# поле логина/пароля или факт входа. ~10с хватает на загрузку silent_token.
CONTINUE_WAIT_ATTEMPTS = int(os.environ.get("VK_CONTINUE_WAIT_ATTEMPTS", "20"))

# Сколько проверок подряд текстовый вердикт verify/2fa должен держаться, прежде чем
# ему верить (× interval_ms). Защита от преждевременного закрытия профиля во время
# загрузки, когда экран мелькает частичным текстом. По умолчанию 3 (~1.5с при 500мс).
STABLE_CHECKS = int(os.environ.get("VK_STABLE_CHECKS", "3"))

# Быстрый путь по кукам: сколько раз (раз в секунду) смотреть, куда VK увёл с ленты,
# и сколько проверок подряд увода на вход считать отказом (мёртвая сессия).
# Тот же счётчик «подряд» и для успеха: форма входа поверх ленты может дорисоваться.
FEED_SETTLE_CHECKS = max(1, int(os.environ.get("VK_FEED_SETTLE_CHECKS", "6")))
FEED_BOUNCE_CHECKS = min(FEED_SETTLE_CHECKS,
                         max(1, int(os.environ.get("VK_FEED_BOUNCE_CHECKS", "2"))))
# Успех (живая лента) — на проверку дольше: редирект на страницу блокировки
# доезжает и через пару секунд после того, как лента уже открылась.
FEED_STABLE_CHECKS = min(FEED_SETTLE_CHECKS,
                         max(1, int(os.environ.get("VK_FEED_STABLE_CHECKS", "3"))))

# Сколько ждать перехода на вход по паролю с экрана MAX-подтверждения. На экране
# «Enter code from MAX» пункт выбора способа появляется только после отсчёта
# (~20-25с) — даём запас. По умолчанию 45с (VK_VERIFY_WAIT_MS).
VERIFY_WAIT_MS = int(os.environ.get("VK_VERIFY_WAIT_MS", "45000"))

# Домашняя страница VK. По умолчанию vk.ru — основной домен VK; vk.com (старый/
# международный) часть прокси/регионов режет (ERR_TUNNEL). Переопределяется через
# VK_HOME_URL (напр. обратно на https://vk.com/).
VK_HOME_URL = os.environ.get("VK_HOME_URL", "https://vk.ru/")

# Лента VK. Быстрый путь по кукам: если в профиль залиты сессионные куки, открываем
# СРАЗУ ленту (а не VK ID) — валидная кука пускает на сам сайт, и профиль оказывается
# на vk.ru/feed, а не на панели id.vk.ru/account. Кука протухла → VK уводит на вход,
# это видно (поля логина/нет /feed в URL) и мы откатываемся на обычный поток VK ID.
VK_FEED_URL = os.environ.get("VK_FEED_URL", "https://vk.ru/feed")

# Прямой вход через VK ID: страница id.vk.ru/auth сразу показывает форму логина
# (телефон/почта), минуя лендинг vk.ru и клик «Войти» — самый ненадёжный шаг
# (VK порой не реагирует на первый клик). uuid — одноразовый: подставляем СВЕЖИЙ
# на каждый вход через {uuid} (фиксированный на всех входах выглядит как автоматика
# и может ломать обмен silent_token). app_id — id приложения VK ID; если VK его
# отзовёт, форма не появится и мы откатимся на лендинг (см. вход ниже).
# Пустая строка (VK_AUTH_URL="") — выключить прямой вход, ходить только через лендинг.
# redirect_uri = id.vk.ru/account — он в белом списке приложения 7497650 (проверено:
# vk.ru/feed VK отклоняет, форма не грузится). После входа профиль паркуется на
# панели VK ID, но для автоматики это успех (remixsid ловим сразу), а человек
# открывает профиль на vk.ru через START_PAGES Undetectable.
VK_AUTH_URL = os.environ.get(
    "VK_AUTH_URL",
    "https://id.vk.ru/auth?response_type=silent_token&uuid={uuid}&v=1.0.2"
    "&app_id=7497650&redirect_uri=https%3A%2F%2Fid.vk.ru%2Faccount"
    "%3Fflow_service%3Dvkid_landing_%2Fid")


def _auth_entry_url() -> str | None:
    """URL прямого входа со свежим uuid, или None если прямой вход выключен."""
    tmpl = (VK_AUTH_URL or "").strip()
    if not tmpl:
        return None
    return tmpl.replace("{uuid}", uuid.uuid4().hex)

# Сколько раз пробовать загрузить дом VK, если страница не открылась (сеть/прокси
# моргают). Один сбой не должен сразу ронять вход — обновляем и пробуем ещё раз.
GOTO_ATTEMPTS = int(os.environ.get("VK_GOTO_ATTEMPTS", "3"))

# Сколько ждать смену экрана после того, как токен капчи применён (× 500мс).
# Rucaptcha отдаёт токен через 10-60с, VK после него ещё думает — берём тот же
# запас, что и на обычное ожидание экрана.
CAPTCHA_WAIT_ATTEMPTS = int(os.environ.get("VK_CAPTCHA_WAIT_ATTEMPTS", str(WAIT_ATTEMPTS)))

# Сколько ждать исчезновения фрейма капчи после применения токена (× 500мс).
# Не дождались — значит VK токен не принял, и дальше ждать смены экрана бесполезно.
CAPTCHA_APPLY_CHECKS = int(os.environ.get("VK_CAPTCHA_APPLY_CHECKS", "20"))

# Кнопка, открывающая ввод логина вместо QR-кода (EN + RU).
OTHER_OPTIONS_SELECTORS = [
    'button:has-text("Other sign-in options")',
    'button:has-text("Другой способ входа")',
    'button:has-text("Другой способ")',
    'button:has-text("другим способом")',
]
# Кнопка «Войти» на СТАРТОВОМ экране vk.ru (лендинг без QR-виджета): она не
# открывает форму сама — по ней надо кликнуть, чтобы появилось поле логина.
# Жмём её только когда поля логина на экране НЕТ (иначе отправили бы пустую форму).
ENTRY_SELECTORS = [
    'button:has-text("Войти")',
    'a:has-text("Войти")',
    '[role="button"]:has-text("Войти")',
    'button:has-text("Sign in")',
    'a:has-text("Sign in")',
    'button:has-text("Log in")',
    'a:has-text("Log in")',
]
# «Продолжить как <Имя>» — VK ID предлагает войти под сохранённым аккаунтом (после
# подстановки куков). Текст кнопки разбит по вложенным <span> (VKUI), поэтому
# has-text("Продолжить как") не срабатывает. Экран узнаём по ТЕКСТУ страницы
# (CONTINUE_AS_MARKERS), а жмём ОСНОВНУЮ кнопку (modePrimary/appearanceAccent):
# «Войти в другой аккаунт» — вторичная (modeSecondary), её не трогаем.
CONTINUE_AS_MARKERS = ("продолжить как", "continue as")
CONTINUE_AS_SELECTORS = [
    'button:has-text("Продолжить как")',
    'button:has-text("Continue as")',
    'button:text-matches("продолжить\\s*как", "i")',
    'button:text-matches("continue\\s*as", "i")',
    # на этом экране primary = «Продолжить как …»; «Войти в другой» — Secondary,
    # поэтому берём именно modePrimary, а не appearanceAccent (он у обеих кнопок)
    'button.vkuiButton__modePrimary',
]
# Вкладка/радио «Email or login» — нужна, если логинимся почтой, а не телефоном.
EMAIL_TAB_SELECTORS = [
    'button:has-text("Email")',
    'input[name="login-view"][placeholder*="mail" i]',
    'label:has-text("Email")',
]
# Возможные селекторы — пробуем по очереди, т.к. VK ID меняет разметку.
LOGIN_SELECTORS = [
    'input[name="login"]',
    'input[name="email"]',
    'input[type="tel"]',
    'input[inputmode="email"]',
    'input[data-test-id="username"]',
]
PASSWORD_SELECTORS = [
    'input[name="password"]',
    'input[type="password"]',
    'input[data-test-id="password"]',
]
# Порядок важен: сперва ЯВНАЯ кнопка входа, и лишь в конце generic
# `button[type="submit"]` — иначе на форме входа он может совпасть с «Sign up».
SUBMIT_SELECTORS = [
    'button:has-text("Sign in")',
    'button:has-text("Войти")',
    'button:has-text("Log in")',
    'button:has-text("Continue")',
    'button:has-text("Продолжить")',
    'button:has-text("Next")',
    'button:has-text("Далее")',
    'button[type="submit"]',
]
# Признак, что мы на ФОРМЕ ВХОДА (а не регистрации) — есть кнопка «Sign in/Войти».
SIGNIN_MARK_SELECTORS = [
    'button:has-text("Sign in")',
    'button:has-text("Войти")',
]
# Стрелка «назад» на экране VK ID — чтобы уйти с ошибочного «Create account».
BACK_SELECTORS = [
    'button[aria-label*="back" i]',
    'button[aria-label*="назад" i]',
    'a[aria-label*="back" i]',
    'div[role="button"][aria-label*="back" i]',
]

# Текстовые маркеры на странице — помогают отличить причину неуспеха.
# «звонок»/«call» — верификация звонком: тоже обрабатываем (пробуем перейти на пароль).
TWOFA_MARKERS = ("код", "sms", "подтверд", "code", "no password", "confirmation",
                 "звонок", "позвон", "call you", "get a call", "code from the call")
# Капча проверяется РАНЬШЕ 2fa: текст «код с картинки» содержит «код» и иначе
# был бы принят за SMS-подтверждение. Маркеры специфичны для капчи.
CAPTCHA_MARKERS = (
    "captcha",
    "капч",
    "не робот",
    "not a robot",
    "код с картинки",
    "с картинки",
    "с изображения",
)
# Маркеры страницы РЕГИСТРАЦИИ (VK не нашёл аккаунт и предлагает создать новый).
# Берём только то, что есть на ФОРМЕ регистрации, а не ссылку «Создать аккаунт»
# на странице логина — иначе будет ложное срабатывание.
REGISTRATION_MARKERS = (
    "придумайте пароль",
    "повторите пароль",
    "create a password",
    "введите имя",
    "введите фамилию",
    "your first name",
    "your last name",
    "создание аккаунта",
    "создание профиля",
    "register a new",
    # Первый шаг регистрации VK ID: «Create account» с одним полем телефона.
    # Берём специфичный подзаголовок, чтобы не спутать со ссылкой «Create account»
    # на форме входа.
    "use your phone number to sign in",
    "создайте аккаунт",
)
# Поля, которые бывают ТОЛЬКО на форме создания аккаунта (у входа их нет).
# Структурный признак надёжнее текста: вёрстка/формулировки VK дрейфуют, а
# «имя/фамилия/повтор пароля» на форме входа не появляются никогда.
REGISTRATION_FIELD_SELECTORS = [
    'input[name="first_name"]',
    'input[name="last_name"]',
    'input[name="repeat_password"]',
    'input[name="password_confirm"]',
    'input[name="password2"]',
]
# Экран доп. подтверждения VK ID (MAX messenger / «Select verification method»).
# Его НЕ отдаём человеку как 2fa — сами переключаемся на вход по паролю.
VERIFY_MARKERS = (
    "select verification method",
    "confirm sign-in to max",
    "enter code from max",
    "confirm using other method",
    "other confirmation options",
    "other verification options",
    "выберите способ подтверждения",
    "подтвердить другим способом",
    "подтверждение входа",
)
# «Confirm using other method» — уводит с MAX/QR на список способов подтверждения.
# text=… — запасной движок Playwright: кликаем по надписи, каким бы тегом она ни была
# (button/a/div/span) — на экране VK ID это часто не <button>.
# Окно-ошибка поверх выбора способа: «Не удалось подтвердить номер, попробуйте
# другой способ верификации». Само по себе оно не фатально — под ним остаётся
# выбор способа, где есть вход по паролю. Но пока модалка открыта, она перехватывает
# клики, и без её закрытия бот не мог уйти на пароль (аккаунт зря уходил человеку).
ERROR_DIALOG_MARKERS = (
    "не удалось подтвердить номер",
    "попробуйте другой способ",
    "couldn't confirm",
    "could not confirm",
    "try another",
    "try a different",
)
ERROR_CLOSE_SELECTORS = [
    'button:has-text("Закрыть")',
    '[role="button"]:has-text("Закрыть")',
    'button:has-text("Close")',
    '[role="button"]:has-text("Close")',
    'text=Закрыть',
    'text=Close',
]
OTHER_METHOD_SELECTORS = [
    'button:has-text("Confirm using other method")',
    'a:has-text("Confirm using other method")',
    '[role="button"]:has-text("Confirm using other method")',
    'text=Confirm using other method',
    # экран «Enter code from MAX» после таймера: ссылка называется иначе
    'button:has-text("Other confirmation options")',
    '[role="button"]:has-text("Other confirmation options")',
    'text=Other confirmation options',
    'text=Other verification options',
    'button:has-text("другим способом")',
    'a:has-text("другим способом")',
    '[role="button"]:has-text("другим способом")',
    'text=другим способом',
    'text=Выбрать другой способ',
    'text=Другие способы подтверждения',
    'text=Другие варианты подтверждения',
    'text=Другой способ подтверждения',
]
# Пункт «Password» в списке способов подтверждения (ведёт к полю пароля).
PASSWORD_METHOD_SELECTORS = [
    'button:has-text("Enter your account password")',
    '[role="button"]:has-text("Enter your account password")',
    'a:has-text("Enter your account password")',
    'text=Enter your account password',
    'button:has-text("Пароль от аккаунта")',
    '[role="button"]:has-text("Пароль от аккаунта")',
    'text=Пароль от аккаунта',
    'button:has-text("Password")',
    '[role="button"]:has-text("Password")',
    'a:has-text("Password")',
    'text=Password',
    'button:has-text("Пароль")',
    '[role="button"]:has-text("Пароль")',
    'text=Пароль',
]
# Неверный пароль VK ID — не ретраим тем же паролем, просим поправить креды.
WRONG_PW_MARKERS = (
    "incorrect password",
    "wrong password",
    "неверный пароль",
    "неправильный пароль",
)
# Лимит входов ПО ПАРОЛЮ на конкретном аккаунте: «Произведено слишком много попыток
# входа в этот аккаунт по паролю. Воспользуйтесь другим способом входа или попробуйте
# через несколько часов». Это НЕ обычный flood (25 мин): держится часами и лечится
# не повтором пароля, а входом по кукам. Проверяем РАНЬШЕ flood — его текст тоже
# содержит «слишком много», иначе уедет в flood_control и будет жечь попытки.
PASSWORD_LOCKED_MARKERS = (
    "аккаунт по паролю",          # RU: ...попыток входа в этот аккаунт по паролю
    "account with a password",    # возможный EN-вариант
)
# Аккаунту ЗАПРЕЩЁН вход через VK ID: «Вам запрещена авторизация через VK ID».
# Терминально — ни пароль, ни повтор не помогут, чинить нечем автоматически.
AUTH_FORBIDDEN_MARKERS = (
    "запрещена авторизация",          # RU
    "authorization is not allowed",   # возможный EN
    "sign-in is not allowed",
)
# VK ЗАБЛОКИРОВАЛ саму страницу («Похоже, ваша страница была взломана…», заморозка).
# Сессия при этом живая: VK ID пускает в кабинет и «Продолжить как», а сайт уводит на
# m.vk.com/vkui/blocked. Без отдельной проверки такой аккаунт получал «готов».
# Терминально для бота — разморозка требует человека (смена пароля/телефон).
BLOCKED_MARKERS = (
    "ваша страница была взломана",
    "страница заблокирована",
    "страница была заблокирована",
    "страница временно заблокирована",
    "страница заморожена",
    "страница была заморожена",
    "your page has been blocked",
    "your page has been frozen",
    "your page was hacked",
)
FLOOD_MARKERS = (
    "flood control",
    "too many requests",
    "too many attempts",
    "try again later",
    "слишком много",
    "слишком частые",
    "попробуйте позже",
    "повторите попытку позже",
)


class VkLoginResult:
    ALREADY = "already_logged_in"
    LOGGED_IN = "logged_in"
    NEEDS_2FA = "needs_2fa"        # требуется SMS/подтверждение — в MVP не обрабатываем
    FLOOD = "flood_control"        # VK временно ограничил частые попытки входа
    CAPTCHA = "captcha"            # капча, которую не удалось решить автоматически — нужен человек
    NO_ACCOUNT = "no_account"      # VK не нашёл аккаунт, ушёл на регистрацию (неверные креды)
    WRONG_PASSWORD = "wrong_password"  # VK: «Incorrect password» — пароль не подошёл
    PASSWORD_LOCKED = "password_locked"  # лимит входов по паролю (часы) — нужны куки
    AUTH_FORBIDDEN = "auth_forbidden"    # VK ID запретил вход этому аккаунту — терминал
    BLOCKED = "vk_blocked"         # VK заблокировал/заморозил страницу — нужен человек
    FAILED = "failed"


def _pause(page, min_ms: int, max_ms: int) -> None:
    """Случайная пауза — чтобы поведение не выглядело роботизированным."""
    page.wait_for_timeout(random.randint(min_ms, max_ms))


def _screenshot(page, name: str) -> None:
    LOGS_DIR.mkdir(exist_ok=True)
    try:
        page.screenshot(path=str(LOGS_DIR / f"{name}.png"))
    except Exception:
        pass  # скриншот — вспомогательный, не должен ронять логин


def _dump_page(page, name: str) -> None:
    """Диагностика (для отладки нераспознанной капчи): список фреймов, их URL и
    первые символы текста + виден ли маркер 'not a robot'. Пишет в logs/<name>.txt,
    чтобы понять, в каком фрейме капча и достаём ли мы её текст. best-effort."""
    try:
        LOGS_DIR.mkdir(exist_ok=True)
        lines = []
        for i, fr in enumerate(getattr(page, "frames", []) or []):
            try:
                url = fr.url
            except Exception:
                url = "?"
            try:
                t = (fr.inner_text("body") or "")
            except Exception as e:
                t = "<нет доступа: " + e.__class__.__name__ + ">"
            robot = ("not a robot" in t.lower()) or ("не робот" in t.lower())
            lines.append(f"frame[{i}] robot={robot} url={url}\n{t[:500]}\n---")
        (LOGS_DIR / f"{name}.txt").write_text("\n".join(lines), encoding="utf-8")
    except Exception:
        pass


# Значения remixsid, с которыми VK уже НЕ пустил на ленту в этом входе (ключ —
# id(context)). Мёртвая кука остаётся в профиле, и без этого каждая проверка «вошли?»
# верила бы ей: пароль не вводился, аккаунт получал «готов», оставаясь разлогиненным.
# Из профиля её не удаляем (ошибиться и снести живую сессию хуже) — просто не верим
# ЭТИМ значениям (всем: их бывает несколько, на .vk.ru и .vk.com); после настоящего
# входа VK выдаёт новое.
_DEAD_SIDS: dict[int, set[str]] = {}
# Входы, где «уже залогинен» дал быстрый путь по ленте (с ожиданием редиректа) —
# повторно открывать ленту для проверки блокировки незачем. Ключ — id(context).
_FEED_CONFIRMED: set[int] = set()


def _session_ids(context) -> set[str]:
    """Значения кук сессии в профиле, которым ещё верим в этом входе."""
    return cookie_convert.session_ids(context.cookies()) - _DEAD_SIDS.get(id(context), set())


def _has_auth_cookie(context) -> bool:
    """remixsid выставляется VK только для авторизованной сессии (без «DELETED» и без
    значений, с которыми VK уже не пустил на ленту в этом входе)."""
    return bool(_session_ids(context))


# Личный кабинет VK ID: при прямом входе профиль после авторизации уходит СЮДА
# (id.vk.ru/account), а remixsid для vk.ru появляется позже — только при переходе
# на сам сайт. Поэтому один вид этой страницы уже означает успешный вход.
ACCOUNT_URL_MARKERS = ("id.vk.ru/account", "id.vk.com/account")


def _on_account_page(page) -> bool:
    try:
        url = (page.url or "").lower()
    except Exception:
        return False
    return any(m in url for m in ACCOUNT_URL_MARKERS)


def _logged_in(page, context) -> bool:
    """Признак успешного входа: кука remixsid, которой верим, ИЛИ мы в кабинете VK ID,
    ИЛИ VK открыл саму ленту (туда пускают только живую сессию — даже если её значение
    совпало с тем, что раньше не пустило)."""
    return (_has_auth_cookie(context) or _on_account_page(page)
            or _on_live_feed(page, context))


def _url_parts(page) -> tuple[str, str]:
    """(хост, путь) текущей страницы — без query: адрес входа часто несёт ленту в
    redirect_uri, и подстрока «vk.ru/feed» там ложно означала бы ленту."""
    try:
        parts = urlparse((page.url or "").lower())
    except Exception:
        return "", ""
    return parts.hostname or "", parts.path or "/"


_SITE_HOSTS = ("vk.ru", "www.vk.ru", "vk.com", "www.vk.com", "m.vk.ru", "m.vk.com")
_ID_HOSTS = ("id.vk.ru", "id.vk.com")


# Адрес ленты VK (vk.ru/feed): сюда попадаем ТОЛЬКО залогиненными. Если кука протухла,
# VK уводит на вход и /feed из URL пропадает — значит быстрый путь не сработал.
def _on_feed(page) -> bool:
    host, path = _url_parts(page)
    return host in _SITE_HOSTS and path.startswith("/feed")


def _on_live_feed(page, context) -> bool:
    """Открыта лента, есть кука сессии и нет формы входа поверх — VK пустил.
    Сначала дешёвая проверка адреса: _poll зовёт это каждые полсекунды."""
    if not _on_feed(page):
        return False
    try:
        has_sid = bool(cookie_convert.session_ids(context.cookies()))
    except Exception:
        return False
    return has_sid and not _login_field_visible(page)


_BLOCKED_PATH = re.compile(r"^/(vkui/)?blocked(/|$)")


def _on_blocked_page(page) -> bool:
    """Сайт VK увёл на страницу блокировки/заморозки аккаунта (m.vk.com/vkui/blocked).
    Только по адресу: по тексту на сайте судить нельзя — те же фразы бывают в постах на
    ленте, стенах и в сообществах, и живой аккаунт ушёл бы в «заблокирован». Текстом
    блокировку ловим лишь на экранах VK ID (см. _poll), где чужого контента нет."""
    host, path = _url_parts(page)
    return host in _SITE_HOSTS and bool(_BLOCKED_PATH.match(path))


def _settle_on_feed(page, context, loaded: bool = True) -> str:
    """Открыли ленту — ждём, куда VK приведёт: 'feed' (живая сессия: лента без формы
    входа FEED_STABLE_CHECKS проверок подряд — форма или блокировка доезжают не
    сразу), 'blocked' (увёл на страницу блокировки), 'bounced' (устойчиво увёл на
    вход), 'unclear' (ничего определённого).
    loaded=False (лента не загрузилась по таймауту) — живую ленту всё равно узнаём, а
    увод на вход и блокировку не засчитываем: на экране может быть старый адрес
    прошлой сессии, а не ответ VK."""
    on_feed = bounced = 0
    for i in range(FEED_SETTLE_CHECKS):
        if loaded and _on_blocked_page(page):
            return "blocked"
        on_feed = on_feed + 1 if _on_live_feed(page, context) else 0
        if on_feed >= FEED_STABLE_CHECKS:
            return "feed"
        bounced = bounced + 1 if loaded and _bounced_to_login(page) else 0
        if bounced >= FEED_BOUNCE_CHECKS:
            return "bounced"
        if i == FEED_SETTLE_CHECKS - 1:
            break
        try:
            page.wait_for_timeout(1000)
        except Exception:
            break
    return "unclear"


# Куда VK уводит с /feed, когда сессия мёртвая: форма входа VK ID, /login или лендинг.
# Сравниваем разобранные хост и путь, а не подстроку: кабинет id.vk.ru/account (это
# успех) и проверка/капча (challenge — сессия может быть живой) сюда НЕ входят.
def _bounced_to_login(page) -> bool:
    """Открыли ленту, а VK явно показал вход — значит, сессия в профиле мёртвая.
    Строгая проверка: по ней снимаются куки из базы, поэтому сомнительное (сбой
    загрузки, капча, SSO-переход через login.vk.*) — НЕ отказ."""
    host, path = _url_parts(page)
    if host in _ID_HOSTS:                      # форма входа VK ID (не кабинет, не капча)
        return path.startswith("/auth") or path.startswith("/login")
    if host in _SITE_HOSTS:
        if path in ("/", "/index.php") or path.startswith("/login"):
            return True
        # VK оставил адрес ленты, но показал форму входа поверх
        return path.startswith("/feed") and _login_field_visible(page)
    return False


def _body_text(page) -> str:
    """Текст страницы, ВКЛЮЧАЯ iframes: капча/подтверждения VK ID часто рендерятся
    в дочернем фрейме, и текст главного фрейма их не видит (капча уходила в 'error'
    вместо 'captcha'). Собираем текст со всех фреймов."""
    frames = None
    try:
        frames = list(page.frames)
    except Exception:
        frames = None
    if not frames:                                  # фейк-страница в тестах / нет frames
        try:
            return re.sub(r"\s+", " ", page.inner_text("body") or "").lower()
        except Exception:
            return ""
    parts = []
    for fr in frames:
        try:
            t = fr.inner_text("body")
            if t:
                parts.append(t)
        except Exception:
            pass
    # Нормализуем пробелы: VK ставит НЕРАЗРЫВНЫЙ пробел (U+00A0) — «not a robot»,
    # и маркер с обычным пробелом не совпадал (капча уходила в error/failed).
    return re.sub(r"\s+", " ", " ".join(parts)).lower()


def _first_visible(page, selectors: list[str]):
    """Первый видимый элемент из списка селекторов (или None).
    Глушим исключения — при гонке навигации query_selector может бросить."""
    for sel in selectors:
        try:
            el = page.query_selector(sel)
            if el and el.is_visible():
                return el
        except Exception:
            continue
    return None


def _robust_click(el) -> bool:
    """Клик, пробивающий оверлеи VK ID: обычный → force → JS.

    На форме VK ID кнопку часто перекрывает контейнер (vkuiPanel), и обычный
    клик висит до таймаута («intercepts pointer events»). force=True кликает по
    элементу, игнорируя перекрытие; JS-клик — крайний фолбэк."""
    try:
        el.click(timeout=4000)
        return True
    except Exception:
        pass
    try:
        el.click(force=True, timeout=4000)
        return True
    except Exception:
        pass
    try:
        el.evaluate("e => e.click()")
        return True
    except Exception:
        return False


def _wait_for_any(page, selectors: list[str], timeout_ms: int = 10000,
                  interval_ms: int = 300):
    """Ждёт появления любого видимого элемента из списка. Возвращает его или None."""
    waited = 0
    while waited < timeout_ms:
        el = _first_visible(page, selectors)
        if el:
            return el
        page.wait_for_timeout(interval_ms)
        waited += interval_ms
    return None


def _digits(s: str) -> str:
    return "".join(c for c in (s or "") if c.isdigit())


def _fill_first(page, selectors: list[str], value: str) -> bool:
    """Вводит value в первое подходящее поле, имитируя ручной набор:
    клик по полю, очистка, затем посимвольная печать со случайной задержкой.

    Поле телефона VK маскируется (само вставляет пробелы) и при посимвольном
    вводе иногда ПЕРЕСТАВЛЯЕТ цифры → 'Invalid request'. Поэтому после набора
    сверяем цифры в поле с нужными и при несовпадении вводим заново ВСТАВКОЙ (как из
    буфера: одно событие ввода, маска разбирает номер целиком). Прямая установка
    (fill) — последний резерв: маска её не обрабатывает, номер остаётся «сырым»
    («+947 051 487 81»), и VK не включает «Продолжить»."""
    el = _first_visible(page, selectors)
    if not el:
        return False
    _robust_click(el)
    _pause(page, 150, 400)
    try:
        el.fill("")  # на случай автоподстановки
    except Exception:
        pass
    for ch in value:
        el.type(ch, delay=random.randint(80, 180))
    _pause(page, 200, 600)  # «человек» дочитал поле перед кликом
    try:
        got = el.input_value()
    except Exception:
        got = None
    if got is not None and _digits(got) != _digits(value):
        if not _paste_into(page, el, value):
            try:
                el.fill("")
                el.fill(value)  # последний резерв — прямая установка
            except Exception:
                pass
    return True


def _clear_field(el) -> str:
    """Очищает поле (Ctrl+A, Backspace); возвращает, что в нём осталось — маска может
    держать фиксированный «+» или код страны."""
    try:
        el.focus()
    except Exception:
        pass
    el.press("Control+A")
    el.press("Backspace")
    try:
        return el.input_value() or ""
    except Exception:
        return ""


def _paste_into(page, el, value: str) -> bool:
    """Очищает поле и вводит value одним событием ввода (keyboard.insert_text — как
    вставка): маска разбирает номер целиком. Префикс, который маска оставила в поле
    («+»), не дублируем. Возвращает True, если цифры в поле совпали с нужными."""
    try:
        left = _clear_field(el)
        rest = value[len(left):] if left and value.startswith(left) else value
        page.keyboard.insert_text(rest)
        _pause(page, 200, 500)
        return _digits(el.input_value()) == _digits(value)
    except Exception:
        return False


def _retype_slowly(page, el, value: str) -> None:
    """Последняя попытка: медленный посимвольный набор — маска успевает обработать
    каждую цифру."""
    try:
        left = _clear_field(el)
        rest = value[len(left):] if left and value.startswith(left) else value
        for ch in rest:
            el.type(ch, delay=random.randint(250, 400))
        _pause(page, 300, 600)
    except Exception:
        pass


# Кнопка отправки формы входа — только она (не «Войти по QR-коду» и т.п.): по ней
# проверяем, принял ли VK введённое.
SUBMIT_CHECK_SELECTORS = [
    'button[type="submit"]',
    'button:has-text("Продолжить")',
    'button:has-text("Continue")',
]


def _submit_disabled(page, wait_ms: int = 2000) -> bool:
    """Кнопка отправки видна и остаётся выключенной (VK не принял введённое). Ждём до
    wait_ms: VK проверяет номер с задержкой и включает кнопку не сразу."""
    waited = 0
    while True:
        el = _first_visible(page, SUBMIT_CHECK_SELECTORS)
        if not el:
            return False
        try:
            off = (not el.is_enabled()) or (el.get_attribute("aria-disabled") == "true")
        except Exception:
            return False
        if not off or waited >= wait_ms:
            return off
        page.wait_for_timeout(250)
        waited += 250


def _click_first(page, selectors: list[str]) -> bool:
    el = _first_visible(page, selectors)
    return _robust_click(el) if el else False


def _login_field_visible(page) -> bool:
    return _first_visible(page, LOGIN_SELECTORS) is not None


def _open_signin_form(page, attempts: int = 4) -> bool:
    """Открывает форму входа VK ID и терпит нестабильность.

    Диагностика показала: на лендинге (QR) кнопка «Other sign-in options» ведёт
    на настоящую форму входа (input[name=login] + кнопка «Sign in»), НО VK иногда
    не реагирует на первый клик (бот повисает) либо уводит на «Create account».
    Поэтому жмём повторно, пока не увидим ПОЛЕ логина; если занесло в регистрацию —
    сначала «назад». Возвращает True, если форма входа открыта.

    Критично: признаком успеха считаем ТОЛЬКО поле логина. Раньше сюда входила и
    кнопка «Войти/Sign in» — но на стартовом экране vk.ru она есть до открытия
    формы, и функция выходила, ничего не нажав: поля логина нет → вход падал
    в FAILED и профиль закрывался. Стартовую «Войти» теперь именно КЛИКАЕМ."""
    for _ in range(attempts):
        if _login_field_visible(page):
            return True                                    # форма входа уже перед нами
        body = _body_text(page)
        if _looks_like_registration(page) or "create account" in body \
           or "phone number to sign in" in body:
            _click_first(page, BACK_SELECTORS)             # ушли в регистрацию — назад
            _pause(page, 400, 900)
        # Лендинг с QR: «Другой способ входа» раскрывает форму.
        _wait_for_any(page, OTHER_OPTIONS_SELECTORS, timeout_ms=4000)
        if _click_first(page, OTHER_OPTIONS_SELECTORS):
            if _wait_for_any(page, LOGIN_SELECTORS, timeout_ms=6000):
                return True
        # Стартовый экран без QR: форму открывает кнопка «Войти».
        if _click_first(page, ENTRY_SELECTORS):
            if _wait_for_any(page, LOGIN_SELECTORS, timeout_ms=6000):
                return True
        _pause(page, 400, 900)
    return _login_field_visible(page)


def _ensure_signin_screen(page, attempts: int = 3) -> bool:
    """VK ID иногда открывает автосессии «Create account» вместо формы входа
    (у пользователя вручную «Other sign-in options» ведёт на «Sign in to VK»).
    Если видим регистрацию — жмём «назад» и переоткрываем вход через
    «Other sign-in options». Возвращаем True, если добрались до формы входа.

    Если вернуться некуда (нет стрелки «назад») — выходим: дальше сработает
    обычный детект регистрации и вход честно вернёт no_account."""
    for _ in range(attempts):
        if _first_visible(page, SIGNIN_MARK_SELECTORS):
            return True                                    # кнопка «Sign in» → это вход
        body = _body_text(page)
        if not _looks_like_registration(page) \
           and "create account" not in body \
           and "phone number to sign in" not in body:
            return True                                    # не регистрация — экран пригоден
        if not _click_first(page, BACK_SELECTORS):
            break                                          # некуда возвращаться
        _pause(page, 500, 1000)
        if _wait_for_any(page, OTHER_OPTIONS_SELECTORS, timeout_ms=5000):
            _click_first(page, OTHER_OPTIONS_SELECTORS)
            _wait_for_any(page, LOGIN_SELECTORS, timeout_ms=8000)
    return _first_visible(page, SIGNIN_MARK_SELECTORS) is not None


def _looks_like_registration(page) -> bool:
    """Структурные признаки формы СОЗДАНИЯ аккаунта, не зависящие от текста:
    именное поле (имя/фамилия/повтор пароля) ИЛИ два видимых поля пароля.
    У формы входа таких признаков нет — ложных срабатываний быть не может.

    Нужно, чтобы не принять «Придумайте пароль» на форме регистрации за поле
    входа и не вписать туда пароль (тогда вход уходит вглубь регистрации)."""
    if _first_visible(page, REGISTRATION_FIELD_SELECTORS):
        return True
    try:                       # у входа одно поле пароля, у регистрации — два (+повтор)
        pw = [e for e in page.query_selector_all('input[type="password"]') if e.is_visible()]
        if len(pw) >= 2:
            return True
    except Exception:
        pass                   # нет query_selector_all (напр. в тестах) — просто пропускаем
    return False


def _has_captcha_frame(page) -> bool:
    """Структурный признак капчи: фрейм/iframe not_robot | captcha.

    Современная капча VK (2025+) живёт во фрейме id.vk.com/not_robot_captcha и на
    странице может не быть НИ ОДНОГО текстового маркера (пока фрейм грузится) —
    тогда экран уходил в 2fa/failed. URL фрейма надёжнее вёрстки и локали."""
    try:
        for frame in page.frames:
            url = (frame.url or "").lower()
            if any(x in url for x in ("captcha", "not_robot", "not-robot")):
                return True
        if page.query_selector(
            'iframe[src*="captcha" i], iframe[src*="not_robot" i], '
            'iframe[src*="not-robot" i]'
        ):
            return True
    except Exception:
        pass      # нет frames/query_selector (напр. в тестах) — полагаемся на текст
    return False


def _has_captcha(page) -> bool:
    """Капча на экране: текст страницы ИЛИ фрейм not_robot/captcha."""
    return any(w in _body_text(page) for w in CAPTCHA_MARKERS) or _has_captcha_frame(page)


def _captcha_frame_url(page) -> str | None:
    """URL фрейма капчи, если он ЕСТЬ на странице сейчас (иначе None).
    Им же проверяем, ушла ли капча после применения токена."""
    try:
        for frame in page.frames:
            url = frame.url or ""
            low = url.lower()
            if any(x in low for x in ("not_robot", "not-robot", "captcha")) and "http" in low:
                return url
    except Exception:
        pass
    return None


# Сборщик postMessage: формат, которым виджет капчи отдаёт решение родителю, VK не
# документирует (и Rucaptcha пишет лишь «используйте токен для взаимодействия с
# сайтом»). Слушатель копит сообщения в window.__capMsgs — по ним видно, как
# выглядит настоящее «решено», и какой ответ приходит на наш токен.
CAPTCHA_MSG_INIT = """
if (!window.__capMsgs) {
    window.__capMsgs = [];
    window.addEventListener('message', function (e) {
        try {
            var d = e.data;
            if (typeof d !== 'string') d = JSON.parse(JSON.stringify(d));
            else d = d.slice(0, 500);
            window.__capMsgs.push({origin: e.origin, data: d});
        } catch (err) {}
    });
}
"""
CAPTCHA_MSG_JS = "() => {" + CAPTCHA_MSG_INIT + "}"


def _watch_captcha_messages(page, context=None) -> None:
    """Ставит сборщик postMessage.

    context задан → вешаем ещё и init-скрипт: VK перезагружает страницу (и капча
    живёт в своём фрейме), а слушатель, поставленный только на текущий документ,
    после навигации исчезает вместе с собранным — именно поэтому window.__capMsgs
    оказывался undefined. Init-скрипт ставится заново на КАЖДЫЙ документ."""
    if context is not None:
        try:
            context.add_init_script(CAPTCHA_MSG_INIT)
        except Exception:
            pass
    try:
        page.evaluate(CAPTCHA_MSG_JS)
    except Exception:
        pass


def _dump_captcha_messages(page, name: str) -> None:
    """Сохраняет собранные сообщения в logs/<name>.json — материал для того, чтобы
    научиться отдавать токен так же, как это делает сам виджет."""
    try:
        raw = page.evaluate("() => JSON.stringify(window.__capMsgs || [])")
        if not raw or raw == "[]":
            return
        LOGS_DIR.mkdir(exist_ok=True)
        (LOGS_DIR / f"{name}.json").write_text(
            json.dumps(json.loads(raw), ensure_ascii=False, indent=2), encoding="utf-8")
        _say(f"→ Капча: переписка виджета сохранена в logs/{name}.json")
    except Exception:
        pass


def _extract_captcha_redirect_uri(page) -> str | None:
    """Полный URL фрейма not_robot/captcha — это redirectUri для Rucaptcha.

    Именно по нему сервис открывает капчу у себя; без него задачу не создать."""
    try:
        url = _captcha_frame_url(page)
        if url:
            return url
        for sel in (
            'iframe[src*="not_robot"]',
            'iframe[src*="not-robot"]',
            'iframe[src*="captcha"]',
        ):
            el = page.query_selector(sel)
            if el:
                src = el.get_attribute("src")
                if src and "http" in src:
                    return src
        # запасной путь: у фрейма мог не проставиться .url — спрашиваем сам документ
        for frame in page.frames:
            try:
                href = frame.evaluate("() => window.location.href")
                if href and any(x in href.lower() for x in ("not_robot", "not-robot", "captcha")):
                    return href
            except Exception:
                continue
    except Exception:
        pass
    return None


def _get_user_agent(page) -> str:
    """UA профиля Undetectable — Rucaptcha решает капчу от того же UA, иначе токен
    не примут (VK сверяет UA + IP)."""
    try:
        return page.evaluate("() => navigator.userAgent") or ""
    except Exception:
        return ""


# Как виджет капчи отдаёт решение родительской странице. Снято с живого профиля
# (logs/<имя>_captcha_messages.json): iframe шлёт наверх ДВА сообщения — результат
# и закрытие. Rucaptcha про применение токена пишет лишь «используйте для
# дальнейшего взаимодействия с сайтом», VK формат не документирует, поэтому
# единственный надёжный источник — сама переписка виджета.
CAPTCHA_APPLY_JS = """
(token) => {
    var send = function (handler, params) {
        window.postMessage({type: 'vk-sak-sdk', handler: handler, params: params || {}}, '*');
    };
    send('VKCaptchaGetResult', {token: token});
    send('VKCaptchaCloseCaptcha', {});
}
"""


def _apply_captcha_token(page, token: str) -> None:
    """Отдаёт токен странице ровно так же, как это делает сам виджет.

    Сообщения шлём из ГЛАВНОГО фрейма: слушатель висит на нём, и origin у нашего
    postMessage тогда тот же (id.vk.ru), что у настоящих сообщений из iframe."""
    try:
        page.evaluate(CAPTCHA_APPLY_JS, token)
    except Exception:
        pass


def _try_solve_captcha(page, proxy: str | None, proxy_type: str = "http") -> bool:
    """Решает капчу через Rucaptcha. True — токен получен И КАПЧА УШЛА.

    Без прокси аккаунта или без ключа — сразу False (ручной режим): сервис должен
    открывать капчу с ТОГО ЖЕ IP, что и профиль, иначе VK токен не примет.

    Раньше True возвращался просто по факту ответа сервиса, и вход ещё 30 секунд
    ждал смены экрана, которой не будет: способ доставки токена VK не документирует,
    и наш вариант может не сработать. Теперь исход проверяем по экрану."""
    if not proxy or not get_api_key():
        return False
    redirect_uri = _extract_captcha_redirect_uri(page)
    if not redirect_uri:
        _say("⚠️  Капча видна, но redirectUri не найден — авто-решение пропущено")
        return False
    user_agent = _get_user_agent(page)
    if not user_agent:
        _say("⚠️  Не удалось получить User-Agent — авто-решение пропущено")
        return False
    _watch_captcha_messages(page)      # слушаем ответ виджета на наш токен
    _say(f"→ Капча: отправляю в Rucaptcha (uri…{redirect_uri[-48:]})")
    try:
        token = solve_vk_captcha(
            redirect_uri=redirect_uri,
            user_agent=user_agent,
            proxy=proxy,
            proxy_type=proxy_type,
        )
    except CaptchaSolverError as exc:
        _say(f"⚠️  Rucaptcha не решил капчу: {exc}")
        return False
    _say("→ Капча: токен получен, применяю…")
    _apply_captcha_token(page, token)
    # ждём, пока фрейм капчи исчезнет — только это и значит, что VK токен принял
    for _ in range(CAPTCHA_APPLY_CHECKS):
        page.wait_for_timeout(500)
        if not _captcha_frame_url(page):
            _say("→ Капча: пройдена")
            return True
    _say("⚠️  Капча: токен применён, но VK его не принял — капча осталась на экране")
    return False


def _handle_captcha(page, context, proxy: str | None, proxy_type: str,
                    shot, prefix: str, check_password: bool, tag: str = "") -> str:
    """Ветка капчи: скрин → авто-решение → ВОЗВРАТ В ОБЫЧНЫЙ ПОТОК.

    Возвращает шаг для продолжения ensure_logged_in (те же строки, что и _poll).
    'captcha' = решить не удалось, нужен человек. check_password передаём дальше:
    после капчи на шаге логина VK обычно показывает пароль, и вход продолжается."""
    shot(f"{prefix}_captcha")
    if not _try_solve_captcha(page, proxy, proxy_type):
        base = f"{tag}_{prefix}" if tag else prefix
        _dump_captcha_messages(page, f"{base}_captcha_messages")
        return "captcha"
    _pause(page, 1500, 2500)
    # registration не проверяем: после капчи текст экрана ещё мигает и даёт ложь
    step = _poll(page, context, CAPTCHA_WAIT_ATTEMPTS, 500,
                 check_password=check_password, check_registration=False)
    shot(f"{prefix}_after_captcha")
    return step


def _poll(page, context, attempts: int, interval_ms: int, check_password: bool,
          check_registration: bool = True) -> str:
    """Общий цикл ожидания экрана VK ID (медленный прокси = долгий спиннер).

    Возвращает: 'logged_in' | 'password' (только если check_password) |
    'registration' | 'flood' | 'captcha' | '2fa' | ('timeout'/'failed').
    Поле пароля приоритетнее текстовых маркеров, чтобы не спутать экраны.

    Текстовые вердикты verify/2fa «отстаиваем» несколько проверок подряд (STABLE):
    при загрузке экран мелькает и частичный текст («confirmation»/«code») ловился
    преждевременно → профиль закрывался как needs_2fa ещё на загрузке. Cookie/поле
    пароля/капча/регистрация — надёжные, срабатывают сразу.
    """
    verify_seen = twofa_seen = blocked_seen = 0
    for _ in range(attempts):
        if _logged_in(page, context):
            return "logged_in"
        body = _body_text(page)
        # Регистрацию проверяем РАНЬШЕ поля пароля: на форме создания аккаунта
        # тоже есть поле пароля («придумайте пароль»), иначе туда впишется пароль.
        # После ввода пароля (check_registration=False) НЕ проверяем — те же фразы
        # бывают на пост-парольных экранах и дают ложный no_account.
        if check_registration and (_looks_like_registration(page)
                                   or any(w in body for w in REGISTRATION_MARKERS)):
            return "registration"
        # Лимит входов по паролю — РАНЬШЕ проверки поля пароля: на этом экране поле
        # ещё видно, и иначе бот повторно впишет пароль и сожжёт очередную попытку.
        if any(w in body for w in PASSWORD_LOCKED_MARKERS):
            return "password_locked"
        # Запрет входа через VK ID — тоже РАНЬШЕ поля пароля (оно на экране видно).
        if any(w in body for w in AUTH_FORBIDDEN_MARKERS):
            return "auth_forbidden"
        # Страница заблокирована/заморожена — VK ID сам сообщает об этом после пароля.
        # Иначе это падало в timeout→failed и повторялось, сжигая входы по паролю.
        # Только на VK ID (на сайте те же фразы бывают в постах) и устоявшимся.
        if _url_parts(page)[0] not in _SITE_HOSTS and any(w in body for w in BLOCKED_MARKERS):
            blocked_seen += 1
            if blocked_seen >= STABLE_CHECKS:
                return "vk_blocked"
        else:
            blocked_seen = 0
        if check_password and _first_visible(page, PASSWORD_SELECTORS):
            return "password"
        if any(w in body for w in FLOOD_MARKERS):
            return "flood"
        # раньше 2fa: текст «код с картинки» содержит «код». Фрейм not_robot ловим
        # отдельно — пока капча грузится, текста на странице может ещё не быть.
        if any(w in body for w in CAPTCHA_MARKERS) or _has_captcha_frame(page):
            return "captcha"
        if any(w in body for w in WRONG_PW_MARKERS):   # «Incorrect password»
            return "wrong_password"
        # экран доп. подтверждения (MAX/выбор способа) — раньше 2fa, т.к. его текст
        # содержит «confirmation». Обрабатываем сами (переключимся на пароль).
        if any(w in body for w in VERIFY_MARKERS):
            verify_seen += 1
            if verify_seen >= STABLE_CHECKS:
                return "verify"
        else:
            verify_seen = 0
        if any(w in body for w in TWOFA_MARKERS):
            twofa_seen += 1
            if twofa_seen >= STABLE_CHECKS:
                return "2fa"
        else:
            twofa_seen = 0
        page.wait_for_timeout(interval_ms)
    return "timeout" if check_password else "failed"


def _dismiss_error_dialog(page) -> bool:
    """Закрывает окно-ошибку «не удалось подтвердить номер», если оно открыто.
    Возвращает True, если что-то закрыли. Без этого модалка перекрывает выбор
    способа, и клики по «Password»/«Confirm using other method» не проходят."""
    try:
        body = (page.inner_text("body") or "").lower()
    except Exception:
        return False
    if not any(m in body for m in ERROR_DIALOG_MARKERS):
        return False
    if _click_first(page, ERROR_CLOSE_SELECTORS):
        _pause(page, 500, 900)
        return True
    return False


def _click_password_method(page) -> bool:
    """Кликает пункт «Password» в списке способов подтверждения VK ID."""
    el = _wait_for_any(page, PASSWORD_METHOD_SELECTORS, timeout_ms=4000)
    return _robust_click(el) if el else False


def _switch_to_password(page, timeout_ms: int = VERIFY_WAIT_MS) -> bool:
    """С экрана доп. подтверждения переходим ко ВВОДУ ПАРОЛЯ. Терпеливо, т.к.:
      * «MAX QR» — сразу есть «Confirm using other method» → список → «Password»;
      * «Enter code from MAX» (с таймером ~20-25с) — пункт выбора способа/меню
        появляется ТОЛЬКО после отсчёта: ждём и периодически пробуем «Password» и
        «Confirm using other method», пока не покажется поле пароля.
    Возвращает True, если появилось поле пароля."""
    waited, interval = 0, 1000
    while waited < timeout_ms:
        _dismiss_error_dialog(page)          # убрать модалку-ошибку, иначе клики не проходят
        if _first_visible(page, PASSWORD_SELECTORS):
            return True
        # уже список способов? жмём «Password»
        if _click_password_method(page) and _wait_for_any(page, PASSWORD_SELECTORS, timeout_ms=6000):
            return True
        # экран подтверждения → «Confirm using other method» (если есть/появилась)
        if _click_first(page, OTHER_METHOD_SELECTORS):
            _pause(page, 700, 1300)
            continue
        page.wait_for_timeout(interval)      # ждём отсчёт таймера MAX — меню появится
        waited += interval
    return _first_visible(page, PASSWORD_SELECTORS) is not None


def _wait_for_next_step(page, context, attempts: int = WAIT_ATTEMPTS,
                        interval_ms: int = 500) -> str:
    """После отправки логина ждём следующий экран: пароль / cookie / 2fa / flood."""
    return _poll(page, context, attempts, interval_ms, check_password=True)


def _wait_for_auth(page, context, attempts: int = WAIT_ATTEMPTS,
                   interval_ms: int = 500) -> str:
    """После отправки пароля ждём авторизацию (cookie) либо причину неуспеха.
    check_registration=False: после пароля registration-маркеры дают ложь."""
    return _poll(page, context, attempts, interval_ms, check_password=False,
                 check_registration=False)


def _goto_home(page, url: str | None = None) -> None:
    """Грузит страницу VK с повторами: сеть/прокси иногда моргают, и один сбой не
    должен сразу ронять вход — обновляем и пробуем ещё раз. Если ВСЕ попытки упали —
    пробрасываем последнюю ошибку (её текст важен: ERR_TUNNEL → bad_proxy)."""
    target = url or VK_HOME_URL
    attempts = max(1, GOTO_ATTEMPTS)
    for i in range(attempts):
        try:
            page.goto(target, wait_until="domcontentloaded")
            return
        except Exception:
            if i >= attempts - 1:
                raise
            page.wait_for_timeout(random.randint(1500, 3000))   # подождать и повторить


def _focus_window(context, page) -> None:
    """Разворачивает и фокусирует окно профиля. Свёрнутое/фоновое окно Chromium
    троттлит рендер — стартовая VK ID висит, пока окно не развернёшь вручную.
    Делаем это программно (bring_to_front + CDP setWindowBounds), чтобы скрипт не
    залипал на пустой странице. Всё best-effort — не поддержано → тихо пропускаем."""
    try:
        page.bring_to_front()
    except Exception:
        pass
    try:
        cdp = context.new_cdp_session(page)
        wid = cdp.send("Browser.getWindowForTarget").get("windowId")
        if wid is not None:
            # из свёрнутого сперва в normal, затем maximized — иначе иногда игнорит
            cdp.send("Browser.setWindowBounds",
                     {"windowId": wid, "bounds": {"windowState": "normal"}})
            cdp.send("Browser.setWindowBounds",
                     {"windowId": wid, "bounds": {"windowState": "maximized"}})
    except Exception:
        pass


def ensure_logged_in(context, page, vk_login: str, vk_password: str, tag: str = "",
                     proxy: str | None = None, proxy_type: str = "http",
                     on_dead_session=None) -> str:
    try:
        result = _ensure_logged_in(context, page, vk_login, vk_password, tag=tag,
                                   proxy=proxy, proxy_type=proxy_type,
                                   on_dead_session=on_dead_session)
        # Ленту только что проверил быстрый путь (с ожиданием редиректа) — второй раз
        # грузить её через прокси незачем.
        if (result in (VkLoginResult.LOGGED_IN, VkLoginResult.ALREADY)
                and id(context) not in _FEED_CONFIRMED):
            result = _confirm_on_site(context, page, result, tag)
        return result
    finally:
        _DEAD_SIDS.pop(id(context), None)   # недоверие живёт только в пределах входа
        _FEED_CONFIRMED.discard(id(context))


def _shot(page, tag: str, name: str) -> None:
    """Скриншот + дамп страницы в logs/<tag>_<name>* (tag — имя профиля)."""
    base = f"{tag}_{name}" if tag else name
    _screenshot(page, base)
    _dump_page(page, base + "_dom")


def _confirm_on_site(context, page, result: str, tag: str = "") -> str:
    """Вход засчитан через VK ID (кабинет, «Продолжить как», пароль) — открываем саму
    ленту. VK ID пускает и аккаунт с ЗАБЛОКИРОВАННОЙ страницей: сайт тогда уводит на страницу
    блокировки, и без этой проверки такой аккаунт получал «готов». Заодно профиль
    остаётся на ленте, где его ждёт человек. Сбой загрузки/неясный экран результат
    не меняют — понижаем только при явной блокировке."""
    try:
        _goto_home(page, VK_FEED_URL)
        _pause(page, 1500, 2500)
    except Exception:
        return result
    if _settle_on_feed(page, context) == "blocked":
        _shot(page, tag, "06_vk_blocked")
        return VkLoginResult.BLOCKED
    # Увод на вход здесь НЕ понижаем: сразу после входа через VK ID сайт ещё может
    # гонять через лендинг/SSO, и ложное «не вошёл» сожгло бы лишний вход по паролю.
    return result


def _ensure_logged_in(context, page, vk_login: str, vk_password: str, tag: str = "",
                      proxy: str | None = None, proxy_type: str = "http",
                      on_dead_session=None) -> str:
    """Гарантирует вход в VK. Возвращает один из VkLoginResult.*

    tag — префикс для скриншотов (имя профиля), чтобы при параллельных входах
    файлы не перезатирали друг друга (logs/<tag>_03_after_login.png).

    proxy / proxy_type — прокси аккаунта (из БД или accounts.json). Нужны только
    для авто-решения капчи: Rucaptcha должен открыть её с того же IP, что и
    профиль. Без прокси или без RUCAPTCHA_API_KEY капча → CAPTCHA (ручной режим).

    on_dead_session(sids) — вызывается, если VK устойчиво увёл с ленты на вход, то есть
    куки сессии remixsid со значениями sids мёртвые: вызывающий может снять их у себя,
    чтобы не подкладывать в профиль снова."""
    vk_login = vk_login or ""        # None-safe: без кредов не падаем на "@" in None
    vk_password = vk_password or ""

    def shot(name: str) -> None:
        _shot(page, tag, name)              # + дамп фреймов и текста (диагностика капчи)

    # Бортовой предел на любые ожидания Playwright: при оверлеях/спиннерах
    # действие падает за 10с, а не висит дефолтные 30с × ретраи.
    try:
        page.set_default_timeout(10000)
    except Exception:
        pass

    _focus_window(context, page)   # развернуть окно, иначе фоновый рендер троттлит
    # Сборщик сообщений капчи ставим СРАЗУ и на все будущие документы: VK
    # перезагружает страницу, и слушатель, поставленный по факту капчи, пропадал.
    _watch_captcha_messages(page, context)
    # Быстрый путь по кукам: сессионные куки уже в профиле (remixsid в контексте) →
    # открываем СРАЗУ ленту vk.ru/feed и проверяем вход. Валидная кука пускает на сам
    # сайт (профиль остаётся на /feed, где его и ждёт человек, а не на панели VK ID).
    # Кука протухла → VK уводит на вход: /feed пропадает из URL или всплывает поле
    # логина — тогда молча откатываемся на обычный поток VK ID ниже.
    sids = _session_ids(context)
    if sids:
        loaded = True
        try:
            _goto_home(page, VK_FEED_URL)
            _pause(page, 1500, 2500)
        except Exception:
            loaded = False      # лента не загрузилась — это сбой сети, а не отказ VK
        verdict = _settle_on_feed(page, context, loaded)
        if verdict == "feed":
            shot("already_logged_in")
            _FEED_CONFIRMED.add(id(context))
            return VkLoginResult.ALREADY
        if verdict == "blocked":
            # сессия живая, но страница заблокирована — VK ID тут не поможет
            shot("00_vk_blocked")
            return VkLoginResult.BLOCKED
        shot("00_feed_miss")   # куки не прошли — дальше обычный поток VK ID
        # С этими куками на ленту не пустили — дальше им не верим (см. _DEAD_SIDS),
        # иначе вход «завершался» по ним же, без пароля. Так и при неясном промахе
        # (сбой загрузки, капча): живую сессию поток ниже всё равно узнает по кабинету
        # VK ID, «Продолжить как» или открытой ленте, а мёртвая кука больше не даст
        # ложное «готов». Добираем и значения, выданные VK по ходу редиректа.
        try:
            sids = sids | cookie_convert.session_ids(context.cookies())
        except Exception:
            pass
        _DEAD_SIDS[id(context)] = sids
        if verdict == "bounced" and on_dead_session:
            try:
                on_dead_session(sids)
            except Exception:
                pass

    # Прямой вход: id.vk.ru/auth сразу отдаёт форму логина, минуя лендинг и клик
    # «Войти». Если выключен (VK_AUTH_URL="") — сразу идём на лендинг.
    entry = _auth_entry_url()
    _goto_home(page, entry)          # с повторами, если страница не загрузилась
    _pause(page, 1800, 3000)

    if _logged_in(page, context):
        shot("already_logged_in")
        return VkLoginResult.ALREADY

    shot("01_login_page")

    # Стартовый экран после куков доезжает не сразу (грузится silent_token), поэтому
    # НЕ проверяем один раз, а ждём: как только увидим «Продолжить как <Имя>» — жмём
    # (вход завершится без логина/пароля); увидим поле логина/пароля или залогинились
    # — выходим из ожидания. Без этого ожидания клик по «Продолжить» промахивался,
    # вход падал в неуспех и профиль закрывался сразу.
    clicked_continue = False
    blocked_seen = 0
    for _ in range(CONTINUE_WAIT_ATTEMPTS):
        if _logged_in(page, context):
            shot("already_logged_in")
            return VkLoginResult.ALREADY
        body = _body_text(page)
        # экран «Продолжить как» узнаём по тексту, жмём основную кнопку
        if any(m in body for m in CONTINUE_AS_MARKERS) and _click_first(page, CONTINUE_AS_SELECTORS):
            shot("01d_continue_as")
            clicked_continue = True
            _pause(page, 1200, 2200)
            break
        # появилось поле логина/пароля или иной определимый экран — дальше обычный путь
        if _login_field_visible(page) or _first_visible(page, PASSWORD_SELECTORS):
            break
        if any(w in body for w in FLOOD_MARKERS + CAPTCHA_MARKERS
               + PASSWORD_LOCKED_MARKERS + AUTH_FORBIDDEN_MARKERS):
            break
        # VK ID сразу сообщает, что страница заблокирована — дальше лендинг сбил бы этот
        # экран и вход ушёл бы в failed с повторами. Только на VK ID и устоявшимся.
        if _url_parts(page)[0] not in _SITE_HOSTS and any(w in body for w in BLOCKED_MARKERS):
            blocked_seen += 1
            if blocked_seen >= STABLE_CHECKS:
                shot("01_vk_blocked")
                return VkLoginResult.BLOCKED
        else:
            blocked_seen = 0
        page.wait_for_timeout(500)

    # Ввод логина пропускаем, если уже нажали «Продолжить как» ИЛИ на экране сразу
    # поле пароля (частичные куки): и там, и там логин уже выбран, а лендинг сбил бы
    # экран. В обоих случаях дальше сразу общий шаг ожидания.
    if not clicked_continue and not _first_visible(page, PASSWORD_SELECTORS):
        # Прямой вход не показал поле логина (VK сменил app_id / отдал не форму) —
        # откатываемся на лендинг vk.ru и открываем форму обычным путём. Так поломка
        # прямой ссылки не роняет вход целиком.
        if entry and not _login_field_visible(page):
            _goto_home(page, VK_HOME_URL)
            _pause(page, 1500, 2500)
            shot("01a_fallback_landing")

        # Шаг 0 — лендинг показывает QR-вход. Раскрываем форму логина:
        # дождаться кнопки «другой способ», пробивающе кликнуть, дождаться поля логина.
        if not _login_field_visible(page):
            opened = _open_signin_form(page)   # жмёт, пока не появится поле логина
            shot("01b_login_form")
            if not opened:
                # Форма так и не открылась — дальше пришлось бы «вслепую» закрыть профиль.
                # Отдельный дамп: видно, что было на стартовом экране и по чему не попали.
                shot("01c_no_signin_form")

        # Если логинимся почтой — переключаемся на вкладку Email.
        if "@" in vk_login:
            _click_first(page, EMAIL_TAB_SELECTORS)
            _pause(page, 400, 900)

        # Шаг 1 — логин (почта/телефон).
        if not _fill_first(page, LOGIN_SELECTORS, vk_login):
            shot("02_no_login_field")
            return VkLoginResult.FAILED
        # Кнопка не включилась — VK не принял номер (маска оставила его «сырым»):
        # вводим заново вставкой, иначе клик по выключенной кнопке ничего не делает и
        # вход падает по таймауту
        if _submit_disabled(page):
            shot("02a_submit_disabled")
            el = _first_visible(page, LOGIN_SELECTORS)
            if el:
                _paste_into(page, el, vk_login)
                if _submit_disabled(page):
                    _retype_slowly(page, el, vk_login)
                    if _submit_disabled(page):
                        shot("02b_submit_still_disabled")   # что именно не принял VK
        _click_first(page, SUBMIT_SELECTORS)
        _pause(page, 1000, 1800)

    # Шаг 2 — ждём появления следующего экрана (медленный прокси = долгий спиннер).
    step = _wait_for_next_step(page, context)
    shot("03_after_login")
    if step == "captcha":
        # Пробуем решить автоматически и продолжить: после капчи VK обычно
        # показывает пароль. Не вышло — вернётся 'captcha' и уйдём к человеку.
        step = _handle_captcha(page, context, proxy, proxy_type, shot, "03",
                               check_password=True, tag=tag)
    if step in ("verify", "2fa"):
        # Любой экран доп. подтверждения (MAX/QR, SMS-код, ЗВОНОК, «выбор способа») —
        # пробуем войти по ПАРОЛЮ: на них внизу есть «Confirm using other method» →
        # «Password» → поле пароля. Только если так не вышло — отдаём человеку.
        shot("03b_verify")
        if _switch_to_password(page):
            shot("03c_password_via_method")
            step = "password"
        else:
            shot("03d_verify_no_password")   # пароль недоступен — человеку
            return VkLoginResult.NEEDS_2FA
    if step == "logged_in":
        return VkLoginResult.LOGGED_IN
    if step == "flood":
        return VkLoginResult.FLOOD
    if step == "password_locked":
        shot("03_password_locked")
        return VkLoginResult.PASSWORD_LOCKED
    if step == "vk_blocked":
        shot("03_vk_blocked")
        return VkLoginResult.BLOCKED
    if step == "auth_forbidden":
        shot("03_auth_forbidden")
        return VkLoginResult.AUTH_FORBIDDEN
    if step == "captcha":
        return VkLoginResult.CAPTCHA
    if step == "wrong_password":
        shot("03_wrong_password")
        return VkLoginResult.WRONG_PASSWORD
    if step == "registration":
        # VK не нашёл аккаунт и ушёл на создание нового — это НЕ вход.
        shot("03_registration")
        return VkLoginResult.NO_ACCOUNT
    if step == "2fa":
        # Пароля нет — VK ушёл на подтверждение по SMS (no-password flow).
        return VkLoginResult.NEEDS_2FA
    if step == "timeout":
        shot("04_timeout_no_next_step")
        return VkLoginResult.FAILED

    # step == "password" — поле пароля появилось, вводим.
    if not _fill_first(page, PASSWORD_SELECTORS, vk_password):
        shot("04_no_password_field")
        return VkLoginResult.FAILED
    _click_first(page, SUBMIT_SELECTORS)
    _pause(page, 1000, 1800)

    # Шаг 3 — ждём авторизацию (cookie remixsid) либо причину неуспеха.
    result = _wait_for_auth(page, context)
    shot("05_after_password")
    if result == "captcha":
        result = _handle_captcha(page, context, proxy, proxy_type, shot, "05",
                                 check_password=False, tag=tag)
    return {
        "logged_in": VkLoginResult.LOGGED_IN,
        "flood": VkLoginResult.FLOOD,
        "password_locked": VkLoginResult.PASSWORD_LOCKED,
        "auth_forbidden": VkLoginResult.AUTH_FORBIDDEN,
        "vk_blocked": VkLoginResult.BLOCKED,
        "captcha": VkLoginResult.CAPTCHA,
        "registration": VkLoginResult.NO_ACCOUNT,
        "2fa": VkLoginResult.NEEDS_2FA,
        "verify": VkLoginResult.NEEDS_2FA,   # доп. подтверждение после пароля — человеку
        "wrong_password": VkLoginResult.WRONG_PASSWORD,
        "failed": VkLoginResult.FAILED,
    }[result]
