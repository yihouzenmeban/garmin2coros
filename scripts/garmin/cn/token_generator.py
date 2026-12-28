"""Password and browser Garth token generation helpers."""
from collections.abc import Callable
from pathlib import Path

from scripts.config import apply_runtime_env, load_config_values
from scripts.runtime_setup import prepare_runtime
from .browser_login import DEFAULT_TIMEOUT_SECONDS, capture_service_ticket
from .garth_auth import (
    apply_browser_user_agent, configure_domain, load_garth,
    remove_garth_user_agent, require_token_path, resolve_domain, write_encrypted_token,
)
from .oauth import (
    encode_garth_token, exchange_oauth2_token, fetch_username,
    get_oauth1_token, get_oauth_consumer,
)


REQUIRED_ENV_KEYS = ("GARMIN_EMAIL", "GARMIN_PASSWORD", "GARMIN_TOKEN_SALT")


def load_garmin_env(env: dict[str, str] | None = None) -> dict[str, str]:
    merged = load_config_values(env)
    config = {
        "GARMIN_AUTH_DOMAIN": str(merged.get("GARMIN_AUTH_DOMAIN", "COM")).strip() or "COM",
        "GARMIN_EMAIL": str(merged.get("GARMIN_EMAIL", "")).strip(),
        "GARMIN_PASSWORD": str(merged.get("GARMIN_PASSWORD", "")),
        "GARMIN_TOKEN_SALT": str(merged.get("GARMIN_TOKEN_SALT", "")),
    }
    missing = sorted(key for key in REQUIRED_ENV_KEYS if not config.get(key))
    if missing:
        raise ValueError(f"Missing required Garmin env: {', '.join(missing)}")
    return config


def _token_path(token_path: str | Path | None, runtime: dict[str, object] | None) -> Path:
    if token_path is None and runtime is not None:
        return require_token_path(runtime.get("token_path"))
    return require_token_path(token_path)


def _persist_token(
    token_path: Path, salt: str, garth_token: str, write_fn, *,
    domain: str, email: str, get_username: Callable[[], str | None], **extra,
) -> dict[str, object]:
    existed_before = token_path.exists()
    mtime_before = token_path.stat().st_mtime if existed_before else None
    write_fn(str(token_path), salt, garth_token)
    token_exists = token_path.exists()
    mtime_after = token_path.stat().st_mtime if token_exists else None
    # Profile lookup can make a separate request and is only used for display.
    try:
        username = get_username()
    except Exception:
        username = None
    return {
        "token_path": str(token_path),
        "token_exists": token_exists,
        "token_updated": token_exists and (not existed_before or mtime_after != mtime_before),
        "token_existed_before": existed_before,
        "garmin_domain": domain,
        "garmin_email": email,
        "username": username,
        **extra,
    }


def _resolve_password_runtime() -> dict[str, object]:
    try:
        garth = load_garth()
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            f"缺少 Python 依赖 `{exc.name}`。请先运行: python3 -m pip install -r requirements-garmin-legacy.txt"
        ) from exc
    return {"garth": garth, "write_encrypted_token": write_encrypted_token}


def _resolve_browser_runtime() -> dict[str, object]:
    try:
        from requests import get
        from requests_oauthlib import OAuth1Session
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            f"缺少 Python 依赖 `{exc.name}`。请先确认已安装 requirements-garmin-legacy.txt 中依赖"
        ) from exc
    return {
        "http_get": get,
        "oauth1_session_class": OAuth1Session,
        "write_encrypted_token": write_encrypted_token,
    }


def generate_token(
    runtime: dict[str, object] | None = None,
    env: dict[str, str] | None = None,
    token_path: str | Path | None = None,
) -> dict[str, object]:
    apply_runtime_env(env=env)
    config = load_garmin_env(env=env)
    path = _token_path(token_path, runtime)
    runtime = runtime or _resolve_password_runtime()
    garth_module = runtime["garth"]
    garmin_domain = configure_domain(garth_module, config["GARMIN_AUTH_DOMAIN"])
    apply_browser_user_agent(garth_module)
    garth_module.login(config["GARMIN_EMAIL"], config["GARMIN_PASSWORD"])
    remove_garth_user_agent(garth_module)
    return _persist_token(
        path,
        config["GARMIN_TOKEN_SALT"],
        garth_module.client.dumps(),
        runtime["write_encrypted_token"],
        domain=garmin_domain,
        email=config["GARMIN_EMAIL"],
        get_username=lambda: garth_module.client.username,
    )


def generate_token_via_browser(
    runtime: dict[str, object] | None = None,
    env: dict[str, str] | None = None,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    playwright_factory=None,
    token_path: str | Path | None = None,
) -> dict[str, object]:
    apply_runtime_env(env=env)
    config = load_garmin_env(env=env)
    path = _token_path(token_path, runtime)
    if runtime is None and playwright_factory is None:
        prepare_runtime(browser_required=True)
    runtime = runtime or _resolve_browser_runtime()

    http_get = runtime["http_get"]
    oauth1_session_class = runtime["oauth1_session_class"]
    garmin_domain = resolve_domain(config["GARMIN_AUTH_DOMAIN"])
    consumer = get_oauth_consumer(http_get, playwright_factory=playwright_factory)
    ticket = capture_service_ticket(
        domain=garmin_domain,
        timeout_seconds=timeout_seconds,
        playwright_factory=playwright_factory,
        login_email=config["GARMIN_EMAIL"],
        login_password=config["GARMIN_PASSWORD"],
    )
    oauth1_token = get_oauth1_token(
        ticket=ticket, domain=garmin_domain, consumer=consumer, oauth1_session_class=oauth1_session_class,
    )
    oauth2_token = exchange_oauth2_token(
        oauth1_token=oauth1_token, consumer=consumer, oauth1_session_class=oauth1_session_class,
    )
    garth_token = encode_garth_token(oauth1_token, oauth2_token)
    return _persist_token(
        path,
        config["GARMIN_TOKEN_SALT"],
        garth_token,
        runtime["write_encrypted_token"],
        domain=garmin_domain,
        email=config["GARMIN_EMAIL"],
        get_username=lambda: fetch_username(http_get, garmin_domain, str(oauth2_token["access_token"])),
        login_mode="browser",
    )


def print_token_result(result: dict[str, object], *, browser: bool) -> None:
    label = "Generate Garmin token with browser" if browser else "Generate Garmin token"
    print(f"{label} succeeded.")
    print(f"Domain: {result['garmin_domain']}")
    if result["username"]:
        print(f"Username: {result['username']}")
    print(f"Token path: {result['token_path']}")
    print(f"Token existed before: {result['token_existed_before']}")
    print(f"Token exists now: {result['token_exists']}")
    print(f"Token updated this run: {result['token_updated']}")
