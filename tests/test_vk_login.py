"""Тесты логики входа в VK — на фейковых page/context, без реального браузера."""

import pytest

from vk import vk_login as v


# --- фейки Playwright ----------------------------------------------------------

class FakeElement:
    def __init__(self):
        self.typed = ""
        self.clicked = False
        self.filled = None

    def is_visible(self):
        return True

    def click(self, **kwargs):          # принимает timeout/force, как настоящий
        self.clicked = True

    def evaluate(self, script):         # JS-клик (фолбэк при оверлее)
        self.clicked = True

    def fill(self, value):
        self.filled = value

    def type(self, ch, delay=0):
        self.typed += ch


class FakePage:
    def __init__(self, visible=None, body=""):
        self._visible = set(visible or [])
        self._els = {}
        self._body = body
        self.shots = []

    def goto(self, *a, **k):
        pass

    def set_default_timeout(self, ms):
        pass

    def wait_for_timeout(self, ms):
        pass

    def query_selector(self, sel):
        if sel in self._visible:
            return self._els.setdefault(sel, FakeElement())
        return None

    def inner_text(self, sel):
        return self._body

    def screenshot(self, path):
        self.shots.append(path)


class FakeContext:
    def __init__(self, cookies=None):
        self._cookies = cookies or []

    def cookies(self):
        return self._cookies


def ctx_logged_in():
    return FakeContext([{"name": "remixsid", "value": "abc"}])


def ctx_anon():
    return FakeContext([])


# --- _has_auth_cookie ----------------------------------------------------------

def test_has_auth_cookie_true():
    assert v._has_auth_cookie(ctx_logged_in()) is True


def test_has_auth_cookie_empty_value_false():
    assert v._has_auth_cookie(FakeContext([{"name": "remixsid", "value": ""}])) is False


def test_has_auth_cookie_absent_false():
    assert v._has_auth_cookie(ctx_anon()) is False


# --- _login_field_visible / _fill_first ---------------------------------------

def test_body_text_reads_iframes():
    # капча VK ID часто в iframe — _body_text должен собрать текст со всех фреймов
    class Frame:
        def __init__(self, t): self._t = t
        def inner_text(self, sel): return self._t
    class MultiFramePage:
        def __init__(self): self.frames = [Frame(""), Frame("Confirm you're not a robot")]
    txt = v._body_text(MultiFramePage())
    assert "not a robot" in txt


def test_body_text_normalizes_nbsp():
    # VK ставит неразрывный пробел U+00A0: "not a robot" — маркер с обычным
    # пробелом должен ловиться после нормализации
    class Frame:
        def inner_text(self, sel): return "Confirm you're not a" + chr(0x00A0) + "robot"
    class P:
        def __init__(self): self.frames = [Frame()]
    txt = v._body_text(P())
    assert "not a robot" in txt
    assert any(m in txt for m in v.CAPTCHA_MARKERS)


def test_body_text_fallback_no_frames():
    # фейк-страница без .frames — падаем на inner_text(body), как раньше
    assert "flood" in v._body_text(FakePage(body="Flood control"))


def test_login_field_visible():
    assert v._login_field_visible(FakePage(visible={'input[name="login"]'})) is True
    assert v._login_field_visible(FakePage(visible=set())) is False


def test_fill_first_types_char_by_char():
    page = FakePage(visible={'input[name="login"]'})
    assert v._fill_first(page, v.LOGIN_SELECTORS, "+123") is True
    el = page.query_selector('input[name="login"]')
    assert el.typed == "+123"
    assert el.clicked is True


def test_fill_first_no_field_returns_false():
    assert v._fill_first(FakePage(visible=set()), v.LOGIN_SELECTORS, "x") is False


def test_fill_first_corrects_scrambled_phone():
    # маскированное поле «перемешало» цифры → должны поставить значение целиком
    class ScrambleEl:
        def __init__(self):
            self.typed = ""
            self.fills = []
        def is_visible(self):
            return True
        def click(self, **k):
            pass
        def evaluate(self, s):
            pass
        def fill(self, v):
            self.fills.append(v)
        def type(self, ch, delay=0):
            self.typed += ch
        def input_value(self):
            return "+0 083 106 39 327"        # всегда «скремблено»

    el = ScrambleEl()

    class P(FakePage):
        def query_selector(self, sel):
            return el if sel == 'input[name="login"]' else None

    assert v._fill_first(P(visible={'input[name="login"]'}), v.LOGIN_SELECTORS,
                         "+393286467409") is True
    assert el.fills[-1] == "+393286467409"     # значение поставлено целиком


def test_fill_first_no_correction_when_match():
    # если цифры совпали — целиком не переустанавливаем
    class OkEl(FakeElement):
        def input_value(self):
            return self.typed
    el = OkEl()

    class P(FakePage):
        def query_selector(self, sel):
            return el if sel == 'input[name="login"]' else None

    v._fill_first(P(visible={'input[name="login"]'}), v.LOGIN_SELECTORS, "+123")
    assert el.filled in (None, "")             # повторного fill значением не было


# --- _robust_click: пробивание оверлеев ---------------------------------------

def test_robust_click_normal_ok():
    el = FakeElement()
    assert v._robust_click(el) is True and el.clicked is True


def test_robust_click_falls_back_to_force():
    class OverlayEl(FakeElement):
        def click(self, **kwargs):
            if not kwargs.get("force"):
                raise TimeoutError("intercepts pointer events")
            self.clicked = True
    el = OverlayEl()
    assert v._robust_click(el) is True and el.clicked is True


def test_robust_click_falls_back_to_js():
    class JsOnlyEl(FakeElement):
        def click(self, **kwargs):
            raise TimeoutError("intercepts pointer events")
    el = JsOnlyEl()
    assert v._robust_click(el) is True and el.clicked is True   # сработал evaluate


def test_wait_for_any_finds_then_none():
    assert v._wait_for_any(FakePage(visible={'input[name="login"]'}),
                           v.LOGIN_SELECTORS, timeout_ms=600) is not None
    assert v._wait_for_any(FakePage(visible=set()),
                           v.LOGIN_SELECTORS, timeout_ms=600) is None


# --- _wait_for_next_step -------------------------------------------------------

def test_wait_next_step_logged_in():
    assert v._wait_for_next_step(FakePage(), ctx_logged_in()) == "logged_in"


def test_wait_next_step_password():
    page = FakePage(visible={'input[name="password"]'})
    assert v._wait_for_next_step(page, ctx_anon()) == "password"


def test_wait_next_step_flood():
    page = FakePage(body="error: too many attempts. please try again later. [9]")
    assert v._wait_for_next_step(page, ctx_anon()) == "flood"


def test_wait_next_step_2fa():
    page = FakePage(body="enter the code we sent via sms")
    assert v._wait_for_next_step(page, ctx_anon()) == "2fa"


def test_wait_next_step_captcha():
    page = FakePage(body="please complete the captcha to continue")
    assert v._wait_for_next_step(page, ctx_anon()) == "captcha"


def test_captcha_beats_2fa_text():
    # «введите код с картинки» содержит «код» (2fa-маркер), но это капча
    page = FakePage(body="введите код с картинки ниже")
    assert v._wait_for_next_step(page, ctx_anon()) == "captcha"


class FlickerPage(FakePage):
    """Экран мелькает: первые проверки — текст 2fa, затем появляется поле пароля."""
    def __init__(self, flash_body, then_visible):
        super().__init__(body=flash_body, visible=set())
        self._ticks = 0
        self._then = then_visible

    def wait_for_timeout(self, ms):
        self._ticks += 1
        if self._ticks >= 2:            # экран «догрузился» на форму пароля
            self._body = ""
            self._visible = set(self._then)


def test_transient_2fa_flash_does_not_close():
    # 2fa-текст мелькнул на загрузке, затем появилось поле пароля → это НЕ 2fa
    page = FlickerPage("enter the sms code", then_visible={'input[name="password"]'})
    assert v._wait_for_next_step(page, ctx_anon()) == "password"


def test_stable_2fa_still_detected():
    # устойчивый экран 2fa (держится) — по-прежнему возвращаем 2fa
    page = FakePage(body="enter the code we sent via sms")
    assert v._wait_for_next_step(page, ctx_anon()) == "2fa"


def test_wait_next_step_verify_max():
    page = FakePage(body="confirm sign-in to max messenger")
    assert v._wait_for_next_step(page, ctx_anon()) == "verify"


def test_verify_beats_2fa_text():
    # «Confirmation codes chat» содержит 2fa-маркер, но это экран доп. подтверждения
    page = FakePage(body="press confirm in the confirmation codes chat. confirm using other method")
    assert v._wait_for_next_step(page, ctx_anon()) == "verify"


def test_switch_to_password_from_method_list():
    page = FakePage(visible={'button:has-text("Password")', 'input[name="password"]'})
    assert v._switch_to_password(page) is True


def test_switch_to_password_via_other_method():
    page = FakePage(visible={'button:has-text("Confirm using other method")',
                             'button:has-text("Password")', 'input[name="password"]'})
    assert v._switch_to_password(page) is True


def test_switch_to_password_fails_gracefully():
    assert v._switch_to_password(FakePage(visible=set()), timeout_ms=3000) is False


class DelayedMenuPage(FakePage):
    """Пункт «Password» появляется только после нескольких ожиданий (таймер MAX)."""
    def __init__(self, reveal_after=3):
        super().__init__(visible=set())
        self._ticks = 0
        self._reveal = reveal_after

    def wait_for_timeout(self, ms):
        self._ticks += 1
        if self._ticks >= self._reveal:
            self._visible = {'button:has-text("Password")', 'input[name="password"]'}


def test_switch_to_password_waits_for_delayed_menu():
    # «Enter code from MAX»: меню способов появляется после отсчёта — терпеливо ждём
    page = DelayedMenuPage(reveal_after=3)
    assert v._switch_to_password(page, timeout_ms=30000) is True


def test_registration_detected():
    page = FakePage(body="создание аккаунта: придумайте пароль")
    assert v._wait_for_next_step(page, ctx_anon()) == "registration"


def test_registration_beats_password_field():
    # на форме регистрации тоже есть поле пароля — но это НЕ вход
    page = FakePage(visible={'input[name="password"]'}, body="придумайте пароль")
    assert v._wait_for_next_step(page, ctx_anon()) == "registration"


def test_open_signin_form_ok_when_login_present():
    # поле логина уже на экране → форма входа открыта, ничего делать не нужно
    page = FakePage(visible={'input[name="login"]'})
    assert v._open_signin_form(page) is True


class RevealOnClickPage(FakePage):
    """Экран, где поле логина появляется ТОЛЬКО после клика по кнопке."""
    def __init__(self, opener: str):
        super().__init__(visible={opener})
        self._opener = opener

    def query_selector(self, sel):
        el = super().query_selector(sel)
        if el is not None and sel == self._opener and el.clicked:
            self._visible.add('input[name="login"]')
        return el


def test_open_signin_form_clicks_entry_button():
    # стартовый экран vk.ru: есть «Войти», но поля логина нет — её надо НАЖАТЬ.
    # Раньше функция считала такую кнопку признаком открытой формы и выходила,
    # ничего не нажав → вход падал и профиль закрывался.
    page = RevealOnClickPage('button:has-text("Войти")')
    assert v._open_signin_form(page) is True
    assert page._els['button:has-text("Войти")'].clicked is True


def test_open_signin_form_clicks_other_options():
    # лендинг с QR: форму открывает «Другой способ входа»
    page = RevealOnClickPage('button:has-text("Другой способ входа")')
    assert v._open_signin_form(page) is True


def test_open_signin_form_does_not_click_when_field_present():
    # поле логина уже есть — кнопку «Войти» жать нельзя (отправили бы пустую форму)
    page = FakePage(visible={'input[name="login"]', 'button:has-text("Войти")'})
    assert v._open_signin_form(page) is True
    assert 'button:has-text("Войти")' not in page._els


def test_open_signin_form_false_when_button_does_not_open_form():
    # кнопка есть, но форма так и не открылась → False (наверх уйдёт диагностика)
    page = FakePage(visible={'button:has-text("Sign in")'})
    assert v._open_signin_form(page) is False


def test_open_signin_form_gives_up_when_nothing():
    # ни формы входа, ни «Other sign-in options» — после попыток вернём False
    page = FakePage(visible=set())
    assert v._open_signin_form(page) is False


def test_ensure_signin_screen_ok_when_signin_button():
    # на форме входа есть кнопка «Sign in» → экран пригоден, ничего не делаем
    page = FakePage(visible={'button:has-text("Sign in")', 'input[type="tel"]'})
    assert v._ensure_signin_screen(page) is True


def test_ensure_signin_screen_false_on_create_account_no_back():
    # экран «Create account», кнопки «назад» нет → уйти некуда, вернём False
    page = FakePage(visible=set(),
                    body="create account. you'll use your phone number to sign in.")
    assert v._ensure_signin_screen(page) is False


def test_ensure_signin_screen_ok_on_plain_form():
    # обычная форма (не регистрация, без явной кнопки) — считаем пригодной
    page = FakePage(visible={'input[type="tel"]'}, body="enter your phone")
    assert v._ensure_signin_screen(page) is True


def test_registration_create_account_first_step():
    # первый шаг регистрации VK ID: «Create account», только поле телефона + Continue
    page = FakePage(visible={'input[type="tel"]'},
                    body="create account. you'll use your phone number to sign in to your account.")
    assert v._wait_for_next_step(page, ctx_anon()) == "registration"


def test_registration_detected_by_structure_no_text():
    # вёрстка/текст сменились, маркеров нет — но есть поле «повтор пароля»:
    # структурно это форма создания аккаунта, пароль туда вписывать нельзя
    page = FakePage(visible={'input[name="password"]', 'input[name="repeat_password"]'},
                    body="")
    assert v._wait_for_next_step(page, ctx_anon()) == "registration"


def test_ensure_registration_is_no_account(monkeypatch):
    monkeypatch.setattr(v, "_wait_for_next_step", lambda p, c: "registration")
    page = FakePage(visible={'input[name="login"]', 'button[type="submit"]'})
    assert v.ensure_logged_in(ctx_anon(), page, LOGIN, PWD) == v.VkLoginResult.NO_ACCOUNT


def test_wait_auth_wrong_password():
    page = FakePage(body="incorrect password")
    assert v._wait_for_auth(page, ctx_anon()) == "wrong_password"


def test_ensure_wrong_password(monkeypatch):
    # после пароля VK ответил «Incorrect password» → отдельный статус, без авто-ретрая
    monkeypatch.setattr(v, "_wait_for_next_step", lambda p, c: "password")
    monkeypatch.setattr(v, "_wait_for_auth", lambda p, c: "wrong_password")
    page = FakePage(visible={'input[name="login"]', 'input[name="password"]',
                             'button[type="submit"]'})
    assert v.ensure_logged_in(ctx_anon(), page, LOGIN, PWD) == v.VkLoginResult.WRONG_PASSWORD


def test_wait_next_step_timeout():
    page = FakePage(body="")
    assert v._wait_for_next_step(page, ctx_anon(), attempts=2) == "timeout"


def test_wait_next_step_password_beats_flood_text():
    # поле пароля приоритетнее текстовых маркеров
    page = FakePage(visible={'input[name="password"]'}, body="too many requests")
    assert v._wait_for_next_step(page, ctx_anon()) == "password"


# --- _wait_for_auth ------------------------------------------------------------

def test_wait_auth_logged_in():
    assert v._wait_for_auth(FakePage(), ctx_logged_in()) == "logged_in"


def test_wait_auth_flood():
    assert v._wait_for_auth(FakePage(body="flood control"), ctx_anon()) == "flood"


def test_wait_auth_2fa():
    assert v._wait_for_auth(FakePage(body="подтвердите код"), ctx_anon()) == "2fa"


def test_wait_auth_failed():
    # нейтральный экран без маркеров и без cookie → таймаут = failed
    assert v._wait_for_auth(FakePage(body="загрузка…"), ctx_anon(), attempts=2) == "failed"


# --- ensure_logged_in: ветки результата ---------------------------------------

LOGIN = '+79990000000'
PWD = 'secret'


def test_goto_home_retries_then_succeeds(monkeypatch):
    monkeypatch.setattr(v, "GOTO_ATTEMPTS", 3)

    class P(FakePage):
        def __init__(self):
            super().__init__()
            self.gotos = 0
        def goto(self, *a, **k):
            self.gotos += 1
            if self.gotos < 3:                       # первые две попытки падают
                raise RuntimeError("net::ERR_TUNNEL_CONNECTION_FAILED")
    p = P()
    v._goto_home(p)                                  # не бросает — успех на 3-й
    assert p.gotos == 3


def test_goto_home_reraises_after_all_attempts(monkeypatch):
    monkeypatch.setattr(v, "GOTO_ATTEMPTS", 3)

    class P(FakePage):
        def goto(self, *a, **k):
            raise RuntimeError("net::ERR_TUNNEL_CONNECTION_FAILED")
    with pytest.raises(RuntimeError):                # все попытки упали → пробрасываем
        v._goto_home(P())


def test_ensure_already_logged_in():
    # живая кука пускает на ленту (одной куки без ленты мало — см. протухшие куки ниже)
    page = FakePage()
    page.url = "https://vk.ru/feed"
    assert v.ensure_logged_in(ctx_logged_in(), page, LOGIN, PWD) == v.VkLoginResult.ALREADY


def test_ensure_failed_no_login_field():
    # ни поля логина, ни кнопки «другой способ» — не можем ввести логин
    page = FakePage(visible=set())
    assert v.ensure_logged_in(ctx_anon(), page, LOGIN, PWD) == v.VkLoginResult.FAILED


def test_ensure_logged_in_password_path(monkeypatch):
    monkeypatch.setattr(v, "_wait_for_next_step", lambda p, c: "password")
    monkeypatch.setattr(v, "_wait_for_auth", lambda p, c: "logged_in")
    page = FakePage(visible={'input[name="login"]', 'input[name="password"]',
                             'button[type="submit"]'})
    assert v.ensure_logged_in(ctx_anon(), page, LOGIN, PWD) == v.VkLoginResult.LOGGED_IN


def test_ensure_needs_2fa(monkeypatch):
    # 2fa/звонок: пароль недоступен (switch не удался) → отдаём человеку
    monkeypatch.setattr(v, "_wait_for_next_step", lambda p, c: "2fa")
    monkeypatch.setattr(v, "_switch_to_password", lambda p: False)
    page = FakePage(visible={'input[name="login"]', 'button[type="submit"]'})
    assert v.ensure_logged_in(ctx_anon(), page, LOGIN, PWD) == v.VkLoginResult.NEEDS_2FA


def test_ensure_2fa_call_switches_to_password(monkeypatch):
    # экран звонка/SMS — но можно войти по паролю → используем пароль, не закрываем
    monkeypatch.setattr(v, "_wait_for_next_step", lambda p, c: "2fa")
    monkeypatch.setattr(v, "_switch_to_password", lambda p: True)
    monkeypatch.setattr(v, "_wait_for_auth", lambda p, c: "logged_in")
    page = FakePage(visible={'input[name="login"]', 'input[name="password"]',
                             'button[type="submit"]'})
    assert v.ensure_logged_in(ctx_anon(), page, LOGIN, PWD) == v.VkLoginResult.LOGGED_IN


def test_ensure_verify_switches_to_password(monkeypatch):
    # экран доп. подтверждения (MAX) → сами переключаемся на пароль → вход
    monkeypatch.setattr(v, "_wait_for_next_step", lambda p, c: "verify")
    monkeypatch.setattr(v, "_switch_to_password", lambda p: True)
    monkeypatch.setattr(v, "_wait_for_auth", lambda p, c: "logged_in")
    page = FakePage(visible={'input[name="login"]', 'input[name="password"]',
                             'button[type="submit"]'})
    assert v.ensure_logged_in(ctx_anon(), page, LOGIN, PWD) == v.VkLoginResult.LOGGED_IN


def test_ensure_verify_cannot_switch_is_2fa(monkeypatch):
    # не смогли переключиться на пароль — честно отдаём человеку (needs_2fa)
    monkeypatch.setattr(v, "_wait_for_next_step", lambda p, c: "verify")
    monkeypatch.setattr(v, "_switch_to_password", lambda p: False)
    page = FakePage(visible={'input[name="login"]', 'button[type="submit"]'})
    assert v.ensure_logged_in(ctx_anon(), page, LOGIN, PWD) == v.VkLoginResult.NEEDS_2FA


def test_ensure_flood(monkeypatch):
    monkeypatch.setattr(v, "_wait_for_next_step", lambda p, c: "flood")
    page = FakePage(visible={'input[name="login"]', 'button[type="submit"]'})
    assert v.ensure_logged_in(ctx_anon(), page, LOGIN, PWD) == v.VkLoginResult.FLOOD


def test_ensure_captcha(monkeypatch):
    monkeypatch.setattr(v, "_wait_for_next_step", lambda p, c: "captcha")
    page = FakePage(visible={'input[name="login"]', 'button[type="submit"]'})
    assert v.ensure_logged_in(ctx_anon(), page, LOGIN, PWD) == v.VkLoginResult.CAPTCHA


def test_ensure_timeout_is_failed(monkeypatch):
    monkeypatch.setattr(v, "_wait_for_next_step", lambda p, c: "timeout")
    page = FakePage(visible={'input[name="login"]', 'button[type="submit"]'})
    assert v.ensure_logged_in(ctx_anon(), page, LOGIN, PWD) == v.VkLoginResult.FAILED


def test_ensure_password_field_missing_is_failed(monkeypatch):
    # дошли до экрана пароля, но поля пароля нет → FAILED
    monkeypatch.setattr(v, "_wait_for_next_step", lambda p, c: "password")
    page = FakePage(visible={'input[name="login"]', 'button[type="submit"]'})
    assert v.ensure_logged_in(ctx_anon(), page, LOGIN, PWD) == v.VkLoginResult.FAILED


# --- капча: детект, авто-решение, возврат в поток входа ------------------------

class FakeFrame:
    """Фрейм Playwright: свой url, свой текст и evaluate (JS)."""

    def __init__(self, url="", body="", href=None):
        self.url = url
        self._body = body
        self._href = href
        self.tokens = []            # что применяли через evaluate(js, token)

    def inner_text(self, sel):
        return self._body

    def evaluate(self, script, arg=None):
        if "location.href" in script:
            if self._href is None:
                raise RuntimeError("нет доступа к location")
            return self._href
        self.tokens.append(arg)


class FramePage(FakePage):
    """Страница с фреймами и evaluate — как настоящая при капче в iframe."""

    def __init__(self, frames=(), user_agent="UA/1.0", **kw):
        super().__init__(**kw)
        self.frames = list(frames)
        self._user_agent = user_agent
        self.tokens = []

    def evaluate(self, script, arg=None):
        if "navigator.userAgent" in script:
            return self._user_agent
        if "__capMsgs" in script:          # слушатель/выгрузка сообщений — не токен
            return "[]"
        self.tokens.append(arg)


class SolvedPage(FramePage):
    """Страница, где фрейм капчи ИСЧЕЗАЕТ после применения токена — так выглядит
    принятый VK токен."""

    def evaluate(self, script, arg=None):
        out = super().evaluate(script, arg)
        if self.tokens:                    # токен применён → капча ушла
            self.frames = []
        return out


def frame_page(url="https://id.vk.com/not_robot_captcha?token=1", body="", cls=FramePage):
    return cls(frames=[FakeFrame(url=url, body=body)])


def test_has_captcha_frame_by_url():
    assert v._has_captcha_frame(frame_page()) is True


def test_has_captcha_frame_ignores_other_frames():
    page = FramePage(frames=[FakeFrame(url="https://vk.ru/widget")])
    assert v._has_captcha_frame(page) is False


def test_has_captcha_frame_no_frames_attr_is_false():
    # у страницы нет .frames (фейк/старый Playwright) — не падаем, просто False
    assert v._has_captcha_frame(FakePage()) is False


def test_has_captcha_frame_by_iframe_src():
    page = FramePage(frames=[], visible={'iframe[src*="captcha" i], '
                                         'iframe[src*="not_robot" i], '
                                         'iframe[src*="not-robot" i]'})
    assert v._has_captcha_frame(page) is True


def test_has_captcha_by_text_without_frames():
    assert v._has_captcha(FakePage(body="введите код с картинки")) is True


def test_poll_detects_captcha_iframe_without_text():
    # капча ещё грузится: текста на странице нет, есть только фрейм not_robot.
    # Без этого экран уходил в failed/2fa.
    page = frame_page(body="")
    assert v._wait_for_next_step(page, ctx_anon(), attempts=1) == "captcha"


def test_extract_redirect_uri_from_frame_url():
    page = frame_page()
    assert v._extract_captcha_redirect_uri(page) == \
        "https://id.vk.com/not_robot_captcha?token=1"


def test_extract_redirect_uri_from_iframe_src():
    page = FramePage(frames=[], visible={'iframe[src*="not_robot"]'})
    el = page.query_selector('iframe[src*="not_robot"]')
    el.get_attribute = lambda name: "https://id.vk.com/not_robot_captcha?t=2"
    assert v._extract_captcha_redirect_uri(page) == \
        "https://id.vk.com/not_robot_captcha?t=2"


def test_extract_redirect_uri_from_location_href():
    # у фрейма не проставился .url — спрашиваем сам документ
    page = FramePage(frames=[FakeFrame(url="", href="https://id.vk.com/not_robot?x=3")])
    assert v._extract_captcha_redirect_uri(page) == "https://id.vk.com/not_robot?x=3"


def test_extract_redirect_uri_none_when_no_captcha():
    assert v._extract_captcha_redirect_uri(FramePage(frames=[])) is None


def test_apply_captcha_token_uses_widget_protocol():
    """Токен отдаём ровно теми сообщениями, которыми это делает сам виджет
    (сняты с живого профиля): vk-sak-sdk / VKCaptchaGetResult + VKCaptchaCloseCaptcha.
    Прежние три выдуманных формата VK игнорировал — капча оставалась на экране."""
    page = FramePage(frames=[FakeFrame(url="https://id.vk.com/not_robot_captcha")])
    v._apply_captcha_token(page, "TOKEN")
    assert page.tokens == ["TOKEN"]                       # токен ушёл в скрипт
    js = v.CAPTCHA_APPLY_JS
    assert "'vk-sak-sdk'" in js
    assert "VKCaptchaGetResult" in js and "VKCaptchaCloseCaptcha" in js
    assert "window.postMessage" in js


def test_apply_captcha_token_survives_broken_page():
    class Boom(FramePage):
        def evaluate(self, script, arg=None):
            raise RuntimeError("страница отвалилась")
    v._apply_captcha_token(Boom(frames=[]), "TOKEN")      # не падаем


def test_try_solve_without_proxy_is_false(monkeypatch):
    # без прокси сервис решал бы капчу с чужого IP — VK такой токен не примет
    monkeypatch.setattr(v, "get_api_key", lambda: "key")
    monkeypatch.setattr(v, "solve_vk_captcha", lambda **kw: pytest.fail("не должно вызываться"))
    assert v._try_solve_captcha(frame_page(), None) is False


def test_try_solve_without_api_key_is_false(monkeypatch):
    monkeypatch.setattr(v, "get_api_key", lambda: None)
    monkeypatch.setattr(v, "solve_vk_captcha", lambda **kw: pytest.fail("не должно вызываться"))
    assert v._try_solve_captcha(frame_page(), "1.2.3.4:8080:u:p") is False


def test_try_solve_without_redirect_uri_is_false(monkeypatch):
    monkeypatch.setattr(v, "get_api_key", lambda: "key")
    monkeypatch.setattr(v, "solve_vk_captcha", lambda **kw: pytest.fail("не должно вызываться"))
    assert v._try_solve_captcha(FramePage(frames=[]), "1.2.3.4:8080:u:p") is False


def test_try_solve_passes_uri_ua_and_proxy(monkeypatch):
    seen = {}
    monkeypatch.setattr(v, "get_api_key", lambda: "key")
    monkeypatch.setattr(v, "solve_vk_captcha", lambda **kw: seen.update(kw) or "TOKEN")
    page = frame_page(cls=SolvedPage)
    assert v._try_solve_captcha(page, "1.2.3.4:8080:u:p", "socks5") is True
    assert seen["redirect_uri"] == "https://id.vk.com/not_robot_captcha?token=1"
    assert seen["user_agent"] == "UA/1.0"
    assert seen["proxy"] == "1.2.3.4:8080:u:p"
    assert seen["proxy_type"] == "socks5"
    assert page.tokens == ["TOKEN"]          # токен применён на странице


def test_try_solve_service_error_is_false(monkeypatch):
    def boom(**kw):
        raise v.CaptchaSolverError("нет баланса")

    monkeypatch.setattr(v, "get_api_key", lambda: "key")
    monkeypatch.setattr(v, "solve_vk_captcha", boom)
    assert v._try_solve_captcha(frame_page(), "1.2.3.4:8080:u:p") is False


def test_handle_captcha_unsolved_stays_captcha(monkeypatch):
    monkeypatch.setattr(v, "_try_solve_captcha", lambda p, pr, pt: False)
    shots = []
    step = v._handle_captcha(frame_page(), ctx_anon(), None, "http", shots.append,
                             "03", check_password=True)
    assert step == "captcha"
    assert shots == ["03_captcha"]           # скрин капчи для разбора руками


def test_handle_captcha_solved_returns_next_step(monkeypatch):
    monkeypatch.setattr(v, "_try_solve_captcha", lambda p, pr, pt: True)
    monkeypatch.setattr(v, "_poll", lambda *a, **kw: "password")
    shots = []
    step = v._handle_captcha(frame_page(), ctx_anon(), "1.2.3.4:8080:u:p", "http",
                             shots.append, "03", check_password=True)
    assert step == "password"
    assert shots == ["03_captcha", "03_after_captcha"]


def test_ensure_captcha_solved_continues_to_password(monkeypatch):
    # капчу решили → VK показал пароль → вход доходит до конца
    monkeypatch.setattr(v, "_wait_for_next_step", lambda p, c: "captcha")
    monkeypatch.setattr(v, "_try_solve_captcha", lambda p, pr, pt: True)
    monkeypatch.setattr(v, "_poll", lambda *a, **kw: "password")
    monkeypatch.setattr(v, "_wait_for_auth", lambda p, c: "logged_in")
    page = FakePage(visible={'input[name="login"]', 'input[name="password"]',
                             'button[type="submit"]'})
    assert v.ensure_logged_in(ctx_anon(), page, LOGIN, PWD) == v.VkLoginResult.LOGGED_IN


def test_ensure_captcha_after_password_solved(monkeypatch):
    # капча вылезла ПОСЛЕ пароля — решаем и дожидаемся куки
    monkeypatch.setattr(v, "_wait_for_next_step", lambda p, c: "password")
    monkeypatch.setattr(v, "_wait_for_auth", lambda p, c: "captcha")
    monkeypatch.setattr(v, "_try_solve_captcha", lambda p, pr, pt: True)
    monkeypatch.setattr(v, "_poll", lambda *a, **kw: "logged_in")
    page = FakePage(visible={'input[name="login"]', 'input[name="password"]',
                             'button[type="submit"]'})
    assert v.ensure_logged_in(ctx_anon(), page, LOGIN, PWD) == v.VkLoginResult.LOGGED_IN


def test_ensure_passes_proxy_to_solver(monkeypatch):
    seen = {}
    monkeypatch.setattr(v, "_wait_for_next_step", lambda p, c: "captcha")
    monkeypatch.setattr(v, "_try_solve_captcha",
                        lambda p, pr, pt: seen.update(proxy=pr, ptype=pt) or False)
    page = FakePage(visible={'input[name="login"]', 'button[type="submit"]'})
    assert v.ensure_logged_in(ctx_anon(), page, LOGIN, PWD,
                              proxy="1.2.3.4:8080:u:p",
                              proxy_type="socks5") == v.VkLoginResult.CAPTCHA
    assert seen == {"proxy": "1.2.3.4:8080:u:p", "ptype": "socks5"}


def test_try_solve_false_when_captcha_stays(monkeypatch):
    """Сервис вернул токен, но фрейм капчи остался — VK решение не принял.
    Раньше тут возвращался True, и вход ещё 30 секунд ждал экран, которого не будет."""
    monkeypatch.setattr(v, "get_api_key", lambda: "key")
    monkeypatch.setattr(v, "solve_vk_captcha", lambda **kw: "TOKEN")
    page = frame_page()                       # фрейм никуда не девается
    assert v._try_solve_captcha(page, "1.2.3.4:8080:u:p") is False
    assert page.tokens == ["TOKEN"]           # применить всё же попробовали


def test_try_solve_true_when_captcha_gone(monkeypatch):
    monkeypatch.setattr(v, "get_api_key", lambda: "key")
    monkeypatch.setattr(v, "solve_vk_captcha", lambda **kw: "TOKEN")
    assert v._try_solve_captcha(frame_page(cls=SolvedPage), "1.2.3.4:8080:u:p") is True


class CtxWithInit(FakeContext):
    """Контекст с add_init_script — как настоящий Playwright."""
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.init_scripts = []

    def add_init_script(self, script):
        self.init_scripts.append(script)


def test_watch_captcha_messages_survives_reload():
    """Слушатель вешаем init-скриптом: VK перезагружает страницу, и слушатель,
    поставленный только на текущий документ, исчезал вместе с собранным."""
    ctx = CtxWithInit()
    v._watch_captcha_messages(frame_page(), ctx)
    assert len(ctx.init_scripts) == 1
    assert "__capMsgs" in ctx.init_scripts[0]
    assert "addEventListener" in ctx.init_scripts[0]


def test_watch_captcha_messages_without_context_does_not_crash():
    v._watch_captcha_messages(frame_page())          # старый контекст без init — не падаем


# --- окно-ошибка «не удалось подтвердить номер» --------------------------------

def test_dismiss_error_dialog_clicks_close():
    # модалка открыта → находим её по тексту и закрываем
    page = FakePage(body="Не удалось подтвердить номер, попробуйте другой способ верификации",
                    visible={'button:has-text("Закрыть")'})
    assert v._dismiss_error_dialog(page) is True


def test_dismiss_error_dialog_noop_without_error():
    # обычный экран без ошибки — ничего не трогаем
    page = FakePage(body="выберите способ подтверждения", visible={'button:has-text("Закрыть")'})
    assert v._dismiss_error_dialog(page) is False


class ErrorThenMenuPage(FakePage):
    """Поверх выбора способа висит окно-ошибка; после его закрытия открывается
    доступ к паролю — как в реальном сценарии со скриншота."""
    def __init__(self):
        super().__init__(body="не удалось подтвердить номер, попробуйте другой способ",
                         visible={'button:has-text("Закрыть")'})

    def query_selector(self, sel):
        el = super().query_selector(sel)
        # закрытие ошибки: клик по «Закрыть» убирает модалку и открывает пароль
        if el and 'Закрыть' in sel:
            orig = el.click
            def click(**kw):
                self._body = ""
                self._visible = {'input[name="password"]'}
                return orig(**kw)
            el.click = click
        return el


def test_switch_to_password_dismisses_blocking_error():
    # без закрытия модалки пароль недостижим; helper должен её убрать и дойти до поля
    page = ErrorThenMenuPage()
    assert v._switch_to_password(page, timeout_ms=30000) is True


# --- прямой вход через id.vk.ru/auth ------------------------------------------

def test_auth_entry_url_has_fresh_uuid_each_call(monkeypatch):
    monkeypatch.setattr(v, "VK_AUTH_URL",
                        "https://id.vk.ru/auth?uuid={uuid}&app_id=7497650")
    u1, u2 = v._auth_entry_url(), v._auth_entry_url()
    assert "{uuid}" not in u1 and u1 != u2          # подставлен и каждый раз новый
    assert u1.startswith("https://id.vk.ru/auth?uuid=")
    assert "app_id=7497650" in u1


def test_auth_entry_url_disabled_returns_none(monkeypatch):
    monkeypatch.setattr(v, "VK_AUTH_URL", "")
    assert v._auth_entry_url() is None


def test_goto_home_uses_given_url_then_defaults():
    seen = []

    class RecPage(FakePage):
        def goto(self, url, **k):
            seen.append(url)

    p = RecPage()
    v._goto_home(p, "https://id.vk.ru/auth?uuid=x")
    v._goto_home(p)                                  # без url → домашняя
    assert seen == ["https://id.vk.ru/auth?uuid=x", v.VK_HOME_URL]


# --- лимит входов по паролю ----------------------------------------------------

def test_password_locked_detected():
    page = FakePage(body="произведено слишком много попыток входа в этот аккаунт "
                         "по паролю. воспользуйтесь другим способом входа")
    assert v._wait_for_next_step(page, ctx_anon()) == "password_locked"


def test_password_locked_beats_generic_flood():
    """Текст лимита-по-паролю содержит «слишком много» (маркер flood), но это НЕ
    обычный flood: держится часами, лечится куками, а не повтором пароля."""
    page = FakePage(body="слишком много попыток входа в этот аккаунт по паролю")
    assert v._wait_for_next_step(page, ctx_anon()) == "password_locked"


def test_password_locked_beats_visible_password_field():
    """На этом экране поле пароля ещё видно — не должны вернуть 'password' и снова
    вписать пароль, сжигая попытку."""
    page = FakePage(visible={'input[name="password"]'},
                    body="аккаунт по паролю. воспользуйтесь другим способом")
    assert v._wait_for_next_step(page, ctx_anon()) == "password_locked"


def test_plain_flood_still_flood():
    page = FakePage(body="слишком много запросов, попробуйте позже")
    assert v._wait_for_next_step(page, ctx_anon()) == "flood"


# --- успех по адресу кабинета VK ID -------------------------------------------

class UrlPage(FakePage):
    def __init__(self, url, **kw):
        super().__init__(**kw); self.url = url


def test_account_page_counts_as_logged_in_without_cookie():
    """При прямом входе профиль уходит на id.vk.ru/account, а remixsid ещё нет —
    один вид этой страницы уже успех."""
    page = UrlPage("https://id.vk.ru/account/#/main")
    assert v._on_account_page(page) is True
    assert v._logged_in(page, ctx_anon()) is True
    assert v._wait_for_next_step(page, ctx_anon()) == "logged_in"


def test_auth_page_not_logged_in():
    page = UrlPage("https://id.vk.ru/auth?app_id=7497650")
    assert v._on_account_page(page) is False
    assert v._logged_in(page, ctx_anon()) is False


def test_logged_in_still_true_by_cookie():
    page = UrlPage("https://vk.ru/feed")
    assert v._logged_in(page, ctx_logged_in()) is True


# --- быстрый путь по кукам на ленту vk.ru/feed ---------------------------------

def test_on_feed_true_on_feed_url():
    assert v._on_feed(UrlPage("https://vk.ru/feed")) is True
    assert v._on_feed(UrlPage("https://vk.com/feed")) is True


def test_on_feed_false_when_bounced_to_login():
    # кука протухла → VK увёл на вход, /feed пропал из URL
    assert v._on_feed(UrlPage("https://id.vk.ru/auth?app_id=7497650")) is False
    assert v._on_feed(UrlPage("https://vk.ru/login")) is False


# --- запрет входа через VK ID -------------------------------------------------

def test_auth_forbidden_detected():
    page = FakePage(body="вам запрещена авторизация через vk id")
    assert v._wait_for_next_step(page, ctx_anon()) == "auth_forbidden"


def test_auth_forbidden_beats_visible_password_field():
    page = FakePage(visible={'input[name="password"]'},
                    body="вам запрещена авторизация через vk id")
    assert v._wait_for_next_step(page, ctx_anon()) == "auth_forbidden"


# --- экран «Продолжить как <Имя>» (после куков) --------------------------------

def test_continue_as_selector_clicked():
    """Кнопку «Продолжить как …» надо нажать; голое «Продолжить» (кнопка пароля)
    сюда не попадает."""
    page = FakePage(visible={'button:has-text("Продолжить как")'})
    assert v._click_first(page, v.CONTINUE_AS_SELECTORS) is True
    assert page._els['button:has-text("Продолжить как")'].clicked is True


def test_continue_as_ignores_plain_continue():
    # на экране пароля есть «Продолжить» (SUBMIT), но НЕ «Продолжить как» —
    # continue-as не должен срабатывать
    page = FakePage(visible={'button:has-text("Продолжить")'})
    assert v._click_first(page, v.CONTINUE_AS_SELECTORS) is False


def test_continue_as_clicks_primary_vkui_button():
    """Кнопка «Продолжить как» — VKUI modePrimary; текст разбит по span, ловим по классу."""
    page = FakePage(visible={'button.vkuiButton__modePrimary'})
    assert v._click_first(page, v.CONTINUE_AS_SELECTORS) is True


def test_continue_as_selectors_avoid_secondary_accent():
    """Не берём appearanceAccent: он есть и у «Войти в другой аккаунт»."""
    assert not any("appearanceAccent" in s for s in v.CONTINUE_AS_SELECTORS)

# --- протухшая кука сессии: ей больше не верим, входим паролем -------------------

class BouncePage(FakePage):
    """Открываем ленту — VK уводит на адрес `bounce` (сессия мёртвая или проверка)."""
    def __init__(self, bounce, **kw):
        super().__init__(**kw)
        self.url = "about:blank"
        self._bounce = bounce

    def goto(self, url, **k):
        self.url = self._bounce if "feed" in url else url


def test_has_auth_cookie_deleted_value_false():
    # так VK затирает куку при выходе — это не сессия
    assert v._has_auth_cookie(FakeContext([{"name": "remixsid", "value": "DELETED"}])) is False


def test_bounced_to_login_urls():
    assert v._bounced_to_login(UrlPage("https://id.vk.ru/auth?app_id=1")) is True
    assert v._bounced_to_login(UrlPage("https://login.vk.com/?act=login")) is False  # SSO-переход
    assert v._bounced_to_login(UrlPage("https://id.vk.ru/not_robot_captcha")) is False  # капча
    assert v._bounced_to_login(UrlPage("https://vk.ru/login?u=2")) is True
    assert v._bounced_to_login(UrlPage("https://m.vk.ru/")) is True         # лендинг
    assert v._bounced_to_login(UrlPage("https://vk.ru/feed")) is False
    assert v._bounced_to_login(UrlPage("https://id.vk.ru/account/#/main")) is False   # успех
    assert v._bounced_to_login(UrlPage("about:blank")) is False             # сбой загрузки
    # проверка/капча на сайте — сессия может быть живой; адрес входа в query не считается
    assert v._bounced_to_login(
        UrlPage("https://vk.ru/challenge.html?back=https://id.vk.ru/auth")) is False


def _password_flow(monkeypatch):
    monkeypatch.setattr(v, "_wait_for_next_step", lambda p, c: "password")
    monkeypatch.setattr(v, "_wait_for_auth", lambda p, c: "logged_in")
    return {'input[name="password"]', 'button[type="submit"]'}


def _typed(page, sel='input[name="password"]'):
    el = page._els[sel]
    return el.filled or el.typed


def test_dead_session_cookie_not_trusted_password_entered(monkeypatch):
    """Кука протухла: VK увёл с ленты на вход. Раньше бот верил оставшейся куке и
    отдавал «уже залогинен» (аккаунт «готов», а по факту разлогинен). Теперь ей не
    верим и входим паролем; вызывающему сообщаем, какая кука мёртвая."""
    ctx = FakeContext([{"name": "remixsid", "value": "dead"}])
    page = BouncePage("https://id.vk.ru/auth?app_id=1", visible=_password_flow(monkeypatch))
    dead = []
    res = v.ensure_logged_in(ctx, page, LOGIN, PWD, on_dead_session=dead.append)
    assert res == v.VkLoginResult.LOGGED_IN               # не ALREADY
    assert dead == [{"dead"}]
    assert _typed(page) == PWD
    assert ctx.cookies() == [{"name": "remixsid", "value": "dead"}]   # из профиля не удаляем
    assert v._DEAD_SIDS == {}                             # недоверие — только в пределах входа


def test_unclear_feed_miss_distrusts_cookie_but_keeps_db(monkeypatch):
    """Ушли не на вход (сбой загрузки/проверка): кука тоже не засчитывает вход, но о
    мёртвых куках не сообщаем — базу трогать не за что."""
    ctx = FakeContext([{"name": "remixsid", "value": "maybe"}])
    page = BouncePage("https://vk.ru/challenge.html?x=1", visible=_password_flow(monkeypatch))
    dead = []
    res = v.ensure_logged_in(ctx, page, LOGIN, PWD, on_dead_session=dead.append)
    assert res == v.VkLoginResult.LOGGED_IN               # не ALREADY по старой куке
    assert dead == []


def test_new_session_cookie_counts_after_dead_one():
    """После промаха недоверие только к мёртвому значению: новая кука = вход."""
    ctx = FakeContext([{"name": "remixsid", "value": "dead"}])
    v._DEAD_SIDS[id(ctx)] = {"dead"}
    try:
        assert v._has_auth_cookie(ctx) is False
        ctx._cookies = [{"name": "remixsid", "value": "fresh"}]
        assert v._has_auth_cookie(ctx) is True
    finally:
        v._DEAD_SIDS.pop(id(ctx), None)


def test_all_dead_session_cookies_distrusted(monkeypatch):
    """remixsid бывает несколько (.vk.ru и .vk.com) — не верим ни одному из мёртвых."""
    ctx = FakeContext([{"name": "remixsid", "value": "DELETED", "domain": ".vk.com"},
                       {"name": "remixsid", "value": "a", "domain": ".vk.ru"},
                       {"name": "remixsid", "value": "b", "domain": ".vk.com"}])
    page = BouncePage("https://vk.ru/", visible=_password_flow(monkeypatch))
    dead = []
    res = v.ensure_logged_in(ctx, page, LOGIN, PWD, on_dead_session=dead.append)
    assert res == v.VkLoginResult.LOGGED_IN
    assert dead == [{"a", "b"}]


def test_feed_with_login_form_is_bounce():
    # VK оставил адрес ленты, но показал форму входа поверх — сессия мёртвая
    page = UrlPage("https://vk.ru/feed", visible={'input[name="login"]'})
    assert v._bounced_to_login(page) is True
    assert v._bounced_to_login(UrlPage("https://vk.ru/feed")) is False


def test_live_session_on_feed_still_already():
    ctx = FakeContext([{"name": "remixsid", "value": "live"}])
    page = BouncePage("https://vk.ru/feed")
    dead = []
    assert v.ensure_logged_in(ctx, page, LOGIN, PWD,
                              on_dead_session=dead.append) == v.VkLoginResult.ALREADY
    assert dead == []


def test_on_feed_ignores_feed_in_query():
    # адрес входа несёт ленту в redirect_uri — это не лента
    assert v._on_feed(UrlPage("https://id.vk.ru/auth?redirect_uri=https://vk.ru/feed")) is False
    assert v._on_feed(UrlPage("https://vk.ru/login?to=https://vk.ru/feed")) is False


def test_feed_goto_failure_is_not_reported_as_dead(monkeypatch):
    """Лента не загрузилась (сбой прокси), а вкладка стоит на старом адресе входа —
    это не отказ VK: о мёртвых куках не сообщаем, базу не трогаем."""
    class FailFeed(UrlPage):
        def goto(self, url, **k):
            if "feed" in url:
                raise RuntimeError("net::ERR_TUNNEL_CONNECTION_FAILED")
    ctx = FakeContext([{"name": "remixsid", "value": "x"}])
    page = FailFeed("https://id.vk.ru/auth?app_id=1", visible=_password_flow(monkeypatch))
    dead = []
    v.ensure_logged_in(ctx, page, LOGIN, PWD, on_dead_session=dead.append)
    assert dead == []


def test_login_form_drawn_late_over_feed_is_not_already(monkeypatch):
    """VK оставил адрес ленты и дорисовал форму входа через секунду. Одна проверка
    засчитала бы «уже залогинен» — нужна устойчивость."""
    class LateForm(UrlPage):
        checks = 0

        def query_selector(self, sel):
            if sel == 'input[name="login"]':
                LateForm.checks += 1
                return FakeElement() if LateForm.checks > 1 else None
            return super().query_selector(sel)
    ctx = FakeContext([{"name": "remixsid", "value": "dead"}])
    page = LateForm("https://vk.ru/feed", visible=_password_flow(monkeypatch))
    res = v.ensure_logged_in(ctx, page, LOGIN, PWD)
    assert res != v.VkLoginResult.ALREADY


def test_sid_reissued_during_bounce_also_distrusted(monkeypatch):
    """VK по ходу редиректа на вход перевыдал remixsid — новое значение тоже мёртвое."""
    ctx = FakeContext([{"name": "remixsid", "value": "old"}])

    class Reissue(BouncePage):
        def goto(self, url, **k):
            super().goto(url, **k)
            if "feed" in url:
                ctx._cookies = [{"name": "remixsid", "value": "reissued"}]
    page = Reissue("https://id.vk.ru/auth?app_id=1", visible=_password_flow(monkeypatch))
    dead = []
    res = v.ensure_logged_in(ctx, page, LOGIN, PWD, on_dead_session=dead.append)
    assert res == v.VkLoginResult.LOGGED_IN               # не ALREADY по перевыданной куке
    assert dead == [{"old", "reissued"}]


def test_live_feed_counts_even_for_distrusted_value():
    """Открылась сама лента без формы входа — VK пустил, даже если значение куки
    совпало с тем, что раньше считали мёртвым."""
    ctx = FakeContext([{"name": "remixsid", "value": "x"}])
    v._DEAD_SIDS[id(ctx)] = {"x"}
    try:
        assert v._logged_in(UrlPage("https://vk.ru/feed"), ctx) is True
        assert v._logged_in(UrlPage("https://vk.ru/feed", visible={'input[name="login"]'}),
                            ctx) is False
    finally:
        v._DEAD_SIDS.pop(id(ctx), None)


# --- страница заблокирована VK («ваша страница была взломана») ------------------

BLOCKED_URL = "https://m.vk.com/vkui/blocked/#/welcome"


def test_blocked_page_detected_by_url_only():
    assert v._on_blocked_page(UrlPage(BLOCKED_URL)) is True
    assert v._on_blocked_page(UrlPage("https://vk.ru/feed")) is False
    # по тексту на сайте не судим — те же фразы бывают в постах на стенах
    assert v._on_blocked_page(UrlPage("https://vk.ru/id123",
                                      body="Похоже, ваша страница была взломана")) is False


def test_fast_path_blocked_page_is_vk_blocked(monkeypatch):
    """Случай 1.1.1: сессия живая, но лента уводит на страницу блокировки. Раньше дальше
    шёл VK ID («Продолжить как») и аккаунт получал «готов»."""
    ctx = FakeContext([{"name": "remixsid", "value": "live"}])
    page = BouncePage(BLOCKED_URL)
    dead = []
    res = v.ensure_logged_in(ctx, page, LOGIN, PWD, on_dead_session=dead.append)
    assert res == v.VkLoginResult.BLOCKED
    assert dead == []                       # кука живая — куки из базы не трогаем


def test_vk_id_login_then_blocked_site_is_vk_blocked(monkeypatch):
    """Вход прошёл через VK ID, но сайт показывает блокировку — это не «готов»."""
    monkeypatch.setattr(v, "_ensure_logged_in", lambda *a, **k: v.VkLoginResult.LOGGED_IN)
    page = BouncePage(BLOCKED_URL)
    assert v.ensure_logged_in(ctx_anon(), page, LOGIN, PWD) == v.VkLoginResult.BLOCKED


def test_vk_id_login_confirmed_on_feed(monkeypatch):
    monkeypatch.setattr(v, "_ensure_logged_in", lambda *a, **k: v.VkLoginResult.LOGGED_IN)
    page = BouncePage("https://vk.ru/feed")
    assert v.ensure_logged_in(ctx_logged_in(), page, LOGIN, PWD) == v.VkLoginResult.LOGGED_IN


def test_unclear_site_check_keeps_success(monkeypatch):
    """Лента не загрузилась при проверке — успех не отбираем, понижаем только при
    явной блокировке."""
    monkeypatch.setattr(v, "_ensure_logged_in", lambda *a, **k: v.VkLoginResult.ALREADY)

    class Fail(UrlPage):
        def goto(self, *a, **k):
            raise RuntimeError("net::ERR_TIMED_OUT")
    page = Fail("https://id.vk.ru/account/#/main")
    assert v.ensure_logged_in(ctx_anon(), page, LOGIN, PWD) == v.VkLoginResult.ALREADY


def test_failed_login_not_rechecked_on_site(monkeypatch):
    monkeypatch.setattr(v, "_ensure_logged_in", lambda *a, **k: v.VkLoginResult.CAPTCHA)
    page = BouncePage(BLOCKED_URL)
    assert v.ensure_logged_in(ctx_anon(), page, LOGIN, PWD) == v.VkLoginResult.CAPTCHA


def test_blocked_phrase_in_feed_post_is_not_blocked():
    """Живая лента, а в посте «моя страница заблокирована» — это не блокировка."""
    ctx = FakeContext([{"name": "remixsid", "value": "live"}])
    page = BouncePage("https://vk.ru/feed", body="друзья, моя страница заблокирована, пишите сюда")
    assert v.ensure_logged_in(ctx, page, LOGIN, PWD) == v.VkLoginResult.ALREADY


def test_blocked_path_needs_exact_segment():
    assert v._on_blocked_page(UrlPage("https://vk.ru/blocked")) is True
    assert v._on_blocked_page(UrlPage("https://vk.ru/blockedgamers")) is False   # сообщество
    assert v._on_blocked_page(UrlPage("https://vk.ru/blocked_list")) is False


def test_confirm_catches_late_redirect_to_blocked(monkeypatch):
    """Лента мелькнула и через секунду ушла на блокировку — одного взгляда мало."""
    monkeypatch.setattr(v, "_ensure_logged_in", lambda *a, **k: v.VkLoginResult.LOGGED_IN)

    class LateBlock(UrlPage):
        def wait_for_timeout(self, ms):
            self.url = BLOCKED_URL
    page = LateBlock("https://vk.ru/feed")
    assert v.ensure_logged_in(ctx_logged_in(), page, LOGIN, PWD) == v.VkLoginResult.BLOCKED


def test_stale_blocked_tab_without_load_is_not_blocked(monkeypatch):
    """Лента не загрузилась, а вкладка стоит на старой странице блокировки — не вердикт."""
    class Fail(UrlPage):
        def goto(self, url, **k):
            if "feed" in url:
                raise RuntimeError("net::ERR_TUNNEL_CONNECTION_FAILED")
            self.url = url
    ctx = FakeContext([{"name": "remixsid", "value": "x"}])
    page = Fail(BLOCKED_URL, visible=_password_flow(monkeypatch))
    res = v.ensure_logged_in(ctx, page, LOGIN, PWD)
    assert res != v.VkLoginResult.BLOCKED


def test_vk_id_reports_blocked_page_after_password():
    """VK ID сам сообщает о блокировке — это vk_blocked, а не timeout→failed с повторами."""
    page = UrlPage("https://id.vk.ru/auth", body="ваша страница временно заблокирована")
    assert v._wait_for_auth(page, ctx_anon()) == "vk_blocked"


def test_blocked_text_on_site_page_is_not_vk_blocked():
    """Пароль принят, VK увёл на стену, а там пост «ваша страница была взломана» —
    это не блокировка аккаунта."""
    page = UrlPage("https://vk.ru/id123", body="друг пишет: ваша страница была взломана")
    assert v._wait_for_auth(page, ctx_anon(), attempts=5) != "vk_blocked"


def test_not_loaded_feed_still_recognised_but_no_negative_verdict():
    # лента не догрузилась по таймауту, но открыта живой — это успех
    assert v._settle_on_feed(UrlPage("https://vk.ru/feed"), ctx_logged_in(), loaded=False) == "feed"
    # а старый адрес блокировки/входа без загрузки — не вердикт
    assert v._settle_on_feed(UrlPage(BLOCKED_URL), ctx_logged_in(), loaded=False) == "unclear"


def test_fast_path_already_does_not_reload_feed():
    """Быстрый путь уже проверил ленту с ожиданием — второй загрузки через прокси нет."""
    class Count(UrlPage):
        gotos = 0

        def goto(self, url, **k):
            Count.gotos += 1
            self.url = url
    page = Count("about:blank")
    assert v.ensure_logged_in(ctx_logged_in(), page, LOGIN, PWD) == v.VkLoginResult.ALREADY
    assert Count.gotos == 1
    assert v._FEED_CONFIRMED == set()


def test_vk_id_start_screen_blocked_is_vk_blocked():
    """VK ID на стартовом экране сообщает о блокировке — vk_blocked, а не failed."""
    page = UrlPage("https://id.vk.ru/auth?app_id=1", body="ваша страница была заблокирована")
    assert v.ensure_logged_in(ctx_anon(), page, LOGIN, PWD) == v.VkLoginResult.BLOCKED



# --- маска телефона: исправление вставкой, а не прямой установкой ----------------

class _Kbd:
    def __init__(self, el):
        self.el = el

    def insert_text(self, text):
        self.el.value += text                 # вставка: маска разбирает номер целиком


class MaskEl:
    """Поле с маской: посимвольный ввод «перемешивает», вставка — корректна."""
    def __init__(self, keep=""):
        self.value, self.fills, self.presses, self.keep = "", [], [], keep

    def is_visible(self):
        return True

    def is_enabled(self):
        return True

    def click(self, **k):
        pass

    def evaluate(self, s):
        pass

    def fill(self, v):
        self.fills.append(v)
        self.value = v

    def press(self, key):
        self.presses.append(key)
        if key == "Backspace":
            self.value = self.keep

    def focus(self):
        pass

    def type(self, ch, delay=0):
        self.value = "0" + self.value          # маска переставила цифры

    def input_value(self):
        return self.value

    def get_attribute(self, name):
        return None


def _mask_page(el):
    class P(FakePage):
        def query_selector(self, sel):
            return el if sel == 'input[name="login"]' else None
    pg = P(visible={'input[name="login"]'})
    pg.keyboard = _Kbd(el)
    return pg


def test_scrambled_phone_fixed_by_paste_not_raw_fill():
    """Цифры перемешались — вводим вставкой (маска форматирует номер, VK включает
    «Продолжить»), а не прямой установкой (номер «сырой», кнопка выключена)."""
    el = MaskEl()
    assert v._fill_first(_mask_page(el), v.LOGIN_SELECTORS, "+94705148781") is True
    assert el.value == "+94705148781"
    assert el.fills == [""]                    # только начальная очистка, без fill(value)


def test_submit_disabled_detected():
    class Btn(FakeElement):
        def is_enabled(self):
            return False

        def get_attribute(self, name):
            return None
    btn = Btn()

    class P(FakePage):
        def query_selector(self, sel):
            return btn if sel == 'button[type="submit"]' else None
    assert v._submit_disabled(P(visible={'button[type="submit"]'})) is True



def test_paste_does_not_double_prefix_kept_by_mask():
    """Маска держит «+» после очистки — вставляем остаток, без «++»."""
    el = MaskEl(keep="+")
    pg = _mask_page(el)
    assert v._paste_into(pg, el, "+94705148781") is True
    assert el.value == "+94705148781"


def test_disabled_submit_triggers_reentry_in_login_flow(monkeypatch):
    """После ввода номера «Продолжить» выключена — номер вводится заново, и только
    потом жмём кнопку. Цифры набраны верно (проверка цифр молчит), но VK номер не
    принял — ловит только проверка кнопки."""
    class RawEl(MaskEl):
        def type(self, ch, delay=0):
            self.value += ch                   # цифры верные, но формат «сырой»
    el = RawEl()
    calls = []

    class Btn(FakeElement):
        def is_enabled(self):
            return el.value == "+94705148781" and calls.count("paste") > 0

        def get_attribute(self, name):
            return None
    btn = Btn()

    class P(FakePage):
        def query_selector(self, sel):
            if sel == 'input[name="login"]':
                return el
            if sel == 'button[type="submit"]':
                return btn
            return None
    pg = P(visible={'input[name="login"]', 'button[type="submit"]'})
    pg.keyboard = _Kbd(el)
    real_paste = v._paste_into
    monkeypatch.setattr(v, "_paste_into", lambda *a: calls.append("paste") or real_paste(*a))
    monkeypatch.setattr(v, "_wait_for_next_step", lambda p, c: "timeout")
    v.ensure_logged_in(ctx_anon(), pg, "+94705148781", "pw")
    assert calls == ["paste"] and btn.clicked             # вставка — из проверки кнопки
