"""Garth OAuth parameter loading and token exchange."""
import base64
import json
import time
from urllib.parse import parse_qs

from .garth_auth import GARTH_BROWSER_USER_AGENT, GarthOAuthConsumerError
from .browser_login import build_playwright_launch_options, _load_sync_playwright

OAUTH_CONSUMER_URL = "https://thegarth.s3.amazonaws.com/oauth_consumer.json"


OAUTH_CONSUMER_ATTEMPTS = 3


OAUTH_CONSUMER_TIMEOUT_SECONDS = 10


OAUTH_CONSUMER_RETRY_STATUSES = {429, 500, 502, 503, 504}


ANDROID_UA = "com.garmin.android.apps.connectmobile"



def validate_oauth_consumer(consumer: object) -> dict[str, str]:
    if not isinstance(consumer, dict) or not all(
        isinstance(consumer.get(key), str) and consumer[key].strip()
        for key in ("consumer_key", "consumer_secret")
    ):
        raise GarthOAuthConsumerError("响应缺少有效的 OAuth 参数")
    return {
        "consumer_key": consumer["consumer_key"],
        "consumer_secret": consumer["consumer_secret"],
    }



def _get_oauth_consumer_via_browser(playwright_factory=None) -> dict[str, str]:
    factory = playwright_factory or _load_sync_playwright()
    try:
        with factory() as playwright:
            options = build_playwright_launch_options()
            options["headless"] = True
            browser = playwright.chromium.launch(**options)
            try:
                page = browser.new_page()
                response = page.goto(
                    OAUTH_CONSUMER_URL,
                    wait_until="domcontentloaded",
                    timeout=OAUTH_CONSUMER_TIMEOUT_SECONDS * 1000,
                )
                if response is None:
                    raise GarthOAuthConsumerError("浏览器未收到 HTTP 响应")
                if not response.ok:
                    raise GarthOAuthConsumerError(f"浏览器 HTTP {response.status}")
                try:
                    consumer = response.json()
                except ValueError:
                    raise GarthOAuthConsumerError("浏览器响应不是有效的 JSON") from None
                return validate_oauth_consumer(consumer)
            finally:
                browser.close()
    except GarthOAuthConsumerError:
        raise
    except Exception:
        raise GarthOAuthConsumerError("TLS/网络连接异常（Requests 和 Chromium 均失败）") from None



def get_oauth_consumer(http_get, playwright_factory=None) -> dict[str, str]:
    from requests.exceptions import ConnectionError, HTTPError, RequestException, Timeout

    for attempt in range(OAUTH_CONSUMER_ATTEMPTS):
        try:
            response = http_get(OAUTH_CONSUMER_URL, timeout=OAUTH_CONSUMER_TIMEOUT_SECONDS)
            try:
                response.raise_for_status()
                return validate_oauth_consumer(response.json())
            finally:
                response.close()
        except (ConnectionError, Timeout):
            failure = "TLS/网络连接异常"
        except HTTPError as error:
            status = error.response.status_code if error.response is not None else None
            failure = f"HTTP {status}" if status is not None else "HTTP 请求失败"
            if status not in OAUTH_CONSUMER_RETRY_STATUSES:
                raise GarthOAuthConsumerError(failure) from None
        except ValueError:
            raise GarthOAuthConsumerError("响应不是有效的 JSON") from None
        except RequestException:
            raise GarthOAuthConsumerError("HTTPS 请求失败") from None
        if attempt + 1 < OAUTH_CONSUMER_ATTEMPTS:
            print(
                f"Garmin OAuth 参数下载失败（{failure}），"
                f"重试 {attempt + 1}/{OAUTH_CONSUMER_ATTEMPTS - 1}",
                flush=True,
            )
            time.sleep(attempt + 1)

    print("Requests 下载 Garmin OAuth 参数失败，尝试通过无头 Chromium 访问同一地址。", flush=True)
    return _get_oauth_consumer_via_browser(playwright_factory=playwright_factory)



def get_oauth1_token(
    ticket: str,
    domain: str,
    consumer: dict[str, str],
    oauth1_session_class,
) -> dict[str, str]:
    session = oauth1_session_class(
        consumer["consumer_key"],
        consumer["consumer_secret"],
    )
    response = None
    try:
        url = (
            f"https://connectapi.{domain}/oauth-service/oauth/"
            f"preauthorized?ticket={ticket}"
            f"&login-url=https://sso.{domain}/sso/embed"
            "&accepts-mfa-tokens=true"
        )
        response = session.get(
            url,
            headers={"User-Agent": ANDROID_UA},
            timeout=15,
        )
        response.raise_for_status()
        token = {key: values[0] for key, values in parse_qs(response.text).items()}
        token["domain"] = domain
        return token

    finally:
        if response is not None:
            response.close()
        session.close()



def exchange_oauth2_token(
    oauth1_token: dict[str, str],
    consumer: dict[str, str],
    oauth1_session_class,
) -> dict[str, object]:
    session = oauth1_session_class(
        consumer["consumer_key"],
        consumer["consumer_secret"],
        resource_owner_key=oauth1_token["oauth_token"],
        resource_owner_secret=oauth1_token["oauth_token_secret"],
    )
    response = None
    try:
        data = {}
        if oauth1_token.get("mfa_token"):
            data["mfa_token"] = oauth1_token["mfa_token"]
        response = session.post(
            f"https://connectapi.{oauth1_token['domain']}/oauth-service/oauth/exchange/user/2.0",
            headers={
                "User-Agent": ANDROID_UA,
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data=data,
            timeout=15,
        )
        response.raise_for_status()
        token = response.json()
        token["expires_at"] = int(time.time() + token["expires_in"])
        token["refresh_token_expires_at"] = int(
            time.time() + token["refresh_token_expires_in"]
        )
        return token

    finally:
        if response is not None:
            response.close()
        session.close()



def encode_garth_token(oauth1_token: dict[str, object], oauth2_token: dict[str, object]) -> str:
    payload = json.dumps([oauth1_token, oauth2_token])
    return base64.b64encode(payload.encode("utf-8")).decode("utf-8")



def fetch_username(http_get, domain: str, access_token: str) -> str | None:
    response = http_get(
        f"https://connectapi.{domain}/userprofile-service/socialProfile",
        headers={
            "User-Agent": GARTH_BROWSER_USER_AGENT,
            "Authorization": f"Bearer {access_token}",
        },
        timeout=15,
    )
    try:
        response.raise_for_status()
        profile = response.json()
        if isinstance(profile, dict):
            return profile.get("userName")
        return None

    finally:
        response.close()
