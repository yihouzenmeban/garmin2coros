"""Browser interaction and service-ticket capture; no token persistence."""
import os
import time
from urllib.parse import parse_qs, urlparse

from .garth_auth import GARTH_BROWSER_USER_AGENT

DEFAULT_TIMEOUT_SECONDS = 300


WEBVIEW_SSO_URL = (
    "https://sso.{domain}/sso/embed"
    "?id=gauth-widget"
    "&embedWidget=true"
    "&gauthHost=https://sso.{domain}/sso"
    "&clientId=GarminConnect"
    "&locale=en_US"
    "&redirectAfterAccountLoginUrl=https://sso.{domain}/sso/embed"
    "&service=https://sso.{domain}/sso/embed"
)


EMAIL_INPUT_SELECTORS = (
    "input[type='email']",
    "input[name*='email']",
    "input[id*='email']",
    "input[autocomplete='username']",
)


PASSWORD_INPUT_SELECTORS = (
    "input[type='password']",
    "input[name*='password']",
    "input[id*='password']",
    "input[autocomplete='current-password']",
)


SUBMIT_BUTTON_SELECTORS = (
    "button[type='submit']",
    "input[type='submit']",
)


POST_LOGIN_BUTTON_SELECTORS = (
    "button:has-text('Continue')",
    "button:has-text('Accept')",
    "button:has-text('Agree')",
    "button:has-text('Remember me')",
)


MANUAL_STEP_URL_KEYWORDS = (
    "captcha",
    "challenge",
    "2fa",
    "mfa",
)


MANUAL_STEP_TEXT_KEYWORDS = (
    "verification code",
    "security code",
    "enter the code",
    "enter code",
    "two-factor",
    "two factor",
    "2fa",
    "mfa",
    "multi-factor",
    "multifactor",
    "captcha",
    "approve sign in",
    "approve this sign in",
)



def env_truthy(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}



def resolve_domain(auth_domain: str) -> str:
    if auth_domain and str(auth_domain).upper() == "CN":
        return "garmin.cn"
    return "garmin.com"



def extract_service_ticket_from_url(url: str) -> str | None:
    parsed = urlparse(url)
    ticket = parse_qs(parsed.query).get("ticket", [None])[0]
    return str(ticket) if ticket else None



def build_playwright_launch_options() -> dict[str, object]:
    proxy_url = (
        os.environ.get("HTTPS_PROXY")
        or os.environ.get("https_proxy")
        or os.environ.get("HTTP_PROXY")
        or os.environ.get("http_proxy")
    )
    options: dict[str, object] = {
        "headless": env_truthy("GARMIN_BROWSER_HEADLESS", default=env_truthy("CI")),
    }
    if proxy_url:
        options["proxy"] = {"server": proxy_url}
    return options



def _load_sync_playwright():
    try:
        from playwright.sync_api import sync_playwright
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "缺少 Playwright 依赖。请先运行:\n"
            "1. .venv/bin/pip install playwright\n"
            "2. .venv/bin/python -m playwright install chromium"
        ) from exc
    return sync_playwright



def _find_first_visible_locator(page, selectors):
    if not hasattr(page, "locator"):
        return None
    for selector in selectors:
        locator = page.locator(selector)
        try:
            if locator.count() and locator.first.is_visible():
                return locator.first
        except Exception:
            continue
    return None



def remaining_ms(deadline: float, maximum: int | None = None) -> int:
    remaining = int((deadline - time.monotonic()) * 1000)
    if remaining <= 0:
        raise TimeoutError("Garmin 浏览器登录超过设定时间。")
    return min(remaining, maximum) if maximum is not None else remaining



def _fill_locator(locator, value: str, deadline: float | None = None) -> bool:
    if locator is None:
        return False
    try:
        current_value = locator.input_value(**({"timeout": remaining_ms(deadline, 3000)} if deadline else {}))
    except Exception:
        current_value = ""
    if current_value != value:
        locator.fill(value, **({"timeout": remaining_ms(deadline, 3000)} if deadline else {}))
    return True



def _click_first_visible_locator(page, selectors, deadline: float | None = None) -> bool:
    locator = _find_first_visible_locator(page, selectors)
    if locator is None:
        return False
    locator.click(timeout=remaining_ms(deadline, 3000) if deadline else 3000)
    return True



def requires_manual_takeover(page) -> bool:
    current_url = str(getattr(page, "url", "")).lower()
    if any(keyword in current_url for keyword in MANUAL_STEP_URL_KEYWORDS):
        return True

    if hasattr(page, "locator"):
        try:
            body = page.locator("body")
            content = ""
            if body.count():
                content = str(body.first.inner_text()).lower()
        except Exception:
            content = ""
    else:
        content = ""

    if any(keyword in content for keyword in MANUAL_STEP_TEXT_KEYWORDS):
        return True

    return False



def attempt_auto_login(page, login_email: str | None, login_password: str | None,
                       deadline: float | None = None) -> bool:
    if not login_email or not login_password:
        return False

    email_locator = _find_first_visible_locator(page, EMAIL_INPUT_SELECTORS)
    password_locator = _find_first_visible_locator(page, PASSWORD_INPUT_SELECTORS)
    submit_locator = _find_first_visible_locator(page, SUBMIT_BUTTON_SELECTORS)

    if not email_locator or not password_locator or not submit_locator:
        return False

    _fill_locator(email_locator, login_email, deadline)
    _fill_locator(password_locator, login_password, deadline)
    submit_locator.click(timeout=remaining_ms(deadline, 3000) if deadline else 3000)
    return True



def capture_service_ticket(
    domain: str,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    playwright_factory=None,
    login_email: str | None = None,
    login_password: str | None = None,
) -> str:
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    deadline = time.monotonic() + max(int(timeout_seconds), 1)
    playwright_factory = playwright_factory or _load_sync_playwright()
    sign_in_url = WEBVIEW_SSO_URL.format(domain=domain)
    ci_mode = env_truthy("GARMIN_BROWSER_CI_MODE", default=env_truthy("GITHUB_ACTIONS"))

    with playwright_factory() as playwright:
        browser = playwright.chromium.launch(timeout=remaining_ms(deadline, 30000), **build_playwright_launch_options())
        try:
            context = browser.new_context(user_agent=GARTH_BROWSER_USER_AGENT)
            page = context.new_page()
            page.goto(sign_in_url, wait_until="domcontentloaded", timeout=remaining_ms(deadline))
            page.set_default_timeout(remaining_ms(deadline, 3000))
            has_login_credentials = bool(login_email and login_password)
            auto_login_attempted = attempt_auto_login(page, login_email, login_password, deadline=deadline)

            if ci_mode:
                print("浏览器已打开，当前为 CI/headless 模式，将自动尝试 Garmin 登录。")
            else:
                print("浏览器已打开，请在页面中完成 Garmin 登录和 MFA。")
            if auto_login_attempted:
                print("脚本已自动填写 Garmin 账号密码，并尝试提交登录表单。")
            elif has_login_credentials:
                print("脚本会继续等待登录表单渲染，并自动尝试填写 Garmin 账号密码。")
            else:
                print("脚本暂未完成自动填表，请在浏览器中继续登录。")
            print("登录成功后，脚本会自动抓取 serviceTicketId 并生成加密 token。")

            ticket = None
            manual_takeover_announced = False
            while time.monotonic() < deadline and not ticket:
                page.set_default_timeout(remaining_ms(deadline, 3000))
                ticket = extract_service_ticket_from_url(page.url)
                if ticket or page.is_closed():
                    break
                if not auto_login_attempted and has_login_credentials:
                    auto_login_attempted = attempt_auto_login(page, login_email, login_password, deadline=deadline)
                    if auto_login_attempted:
                        print("检测到 Garmin 登录表单已就绪，脚本已自动填写并提交。")
                _click_first_visible_locator(page, POST_LOGIN_BUTTON_SELECTORS, deadline=deadline)
                ticket = extract_service_ticket_from_url(page.url)
                if ticket:
                    break
                if not manual_takeover_announced and requires_manual_takeover(page):
                    if ci_mode:
                        raise RuntimeError("CI 模式下 Garmin 登录进入 MFA/验证码/确认页，无法人工接管。")
                    manual_takeover_announced = True
                    print("检测到 Garmin 需要人工接管（MFA/验证码/确认页），请在浏览器中完成后等待脚本继续。")
                page.wait_for_timeout(remaining_ms(deadline, 500))
        except PlaywrightTimeoutError:
            raise TimeoutError("Garmin 浏览器登录操作超时。") from None
        finally:
            browser.close()

    if ticket:
        return ticket
    raise TimeoutError(
        f"在 {timeout_seconds} 秒内未捕获到 Garmin serviceTicketId。"
    )
