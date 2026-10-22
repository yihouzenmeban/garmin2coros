#!/usr/bin/env python3

import os
import sys
from pathlib import Path

CURRENT_DIR = os.path.split(os.path.abspath(__file__))[0]
config_path = str(Path(__file__).resolve().parents[2])
project_root = config_path.rsplit("/", 1)[0]
PROJECT_ROOT = Path(project_root)
PROJECT_VENV_PYTHON = PROJECT_ROOT / ".venv" / "bin" / "python"
for path in (config_path, project_root):
    if path not in sys.path:
        sys.path.append(path)

from .browser_login import DEFAULT_TIMEOUT_SECONDS, capture_service_ticket, resolve_domain
from .oauth import (get_oauth_consumer, get_oauth1_token, exchange_oauth2_token,
                    encode_garth_token, fetch_username)
from config import dispatch_cli
from runtime_setup import prepare_runtime
from garmin.cn.generate_garth_token import (
    apply_runtime_env,
    load_garmin_env,
)


def maybe_reexec_with_project_venv() -> None:
    if os.environ.get("GARMIN_SKIP_VENV_REEXEC") == "1":
        return
    if not PROJECT_VENV_PYTHON.exists():
        return

    current_python = Path(os.path.abspath(sys.executable))
    project_python = Path(os.path.abspath(str(PROJECT_VENV_PYTHON)))
    if current_python == project_python:
        return

    os.environ["GARMIN_SKIP_VENV_REEXEC"] = "1"
    os.execv(
        str(project_python),
        [str(project_python), str(PROJECT_ROOT / "scripts" / "garmin" / "generate_garth_token_browser.py"), *sys.argv[1:]],
    )


def resolve_runtime() -> dict[str, object]:
    try:
        from requests import get
        from requests_oauthlib import OAuth1Session
        from garmin.garth_token_store import write_encrypted_token
        from config import GARTH_TOKEN_FILE
    except ModuleNotFoundError as exc:
        if exc.name not in {"config", "garmin"}:
            raise RuntimeError(
                "缺少 Python 依赖 "
                f"`{exc.name}`。请先确认已安装 requirements-garmin-legacy.txt 中依赖"
            ) from exc
        try:
            from requests import get
            from requests_oauthlib import OAuth1Session
            from scripts.garmin.garth_token_store import write_encrypted_token
            from scripts.config import GARTH_TOKEN_FILE
        except ModuleNotFoundError as exc:
            raise RuntimeError(
                "缺少 Python 依赖 "
                f"`{exc.name}`。请先确认已安装 requirements-garmin-legacy.txt 中依赖"
            ) from exc
    runtime = {}
    runtime["http_get"] = get
    runtime["oauth1_session_class"] = OAuth1Session
    runtime["write_encrypted_token"] = write_encrypted_token
    runtime["token_path"] = GARTH_TOKEN_FILE
    return runtime


def generate_token_via_browser(
    runtime: dict[str, object] | None = None,
    env: dict[str, str] | None = None,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    playwright_factory=None,
    token_path: str | Path | None = None,
) -> dict[str, object]:
    apply_runtime_env(env=env)
    config = load_garmin_env(env=env)
    if runtime is None and playwright_factory is None:
        prepare_runtime(browser_required=True)
    runtime = dict(runtime or resolve_runtime())
    if token_path is not None:
        runtime["token_path"] = token_path

    token_path = Path(str(runtime["token_path"]))
    write_encrypted_token = runtime["write_encrypted_token"]
    http_get = runtime["http_get"]
    oauth1_session_class = runtime["oauth1_session_class"]

    existed_before = token_path.exists()
    mtime_before = token_path.stat().st_mtime if existed_before else None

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
        ticket=ticket,
        domain=garmin_domain,
        consumer=consumer,
        oauth1_session_class=oauth1_session_class,
    )
    oauth2_token = exchange_oauth2_token(
        oauth1_token=oauth1_token,
        consumer=consumer,
        oauth1_session_class=oauth1_session_class,
    )
    garth_token = encode_garth_token(oauth1_token, oauth2_token)
    username = None
    try:
        username = fetch_username(
            http_get=http_get,
            domain=garmin_domain,
            access_token=str(oauth2_token["access_token"]),
        )
    except Exception:
        pass
    write_encrypted_token(
        str(token_path),
        config["GARMIN_TOKEN_SALT"],
        garth_token,
    )

    token_exists = token_path.exists()
    mtime_after = token_path.stat().st_mtime if token_exists else None
    updated = token_exists and (not existed_before or mtime_after != mtime_before)

    return {
        "token_path": str(token_path),
        "token_exists": token_exists,
        "token_updated": updated,
        "token_existed_before": existed_before,
        "garmin_domain": garmin_domain,
        "garmin_email": config["GARMIN_EMAIL"],
        "username": username,
        "login_mode": "browser",
    }


def main() -> int:
    try:
        maybe_reexec_with_project_venv()
        timeout_seconds = int(
            os.environ.get("GARMIN_BROWSER_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)
        )
        result = generate_token_via_browser(timeout_seconds=timeout_seconds)
    except Exception as exc:
        print(f"Generate Garmin token with browser failed: {exc}", file=sys.stderr)
        return 1

    print("Generate Garmin token with browser succeeded.")
    print(f"Domain: {result['garmin_domain']}")
    print(f"Email: {result['garmin_email']}")
    print(f"Username: {result['username']}")
    print(f"Token path: {result['token_path']}")
    print(f"Token existed before: {result['token_existed_before']}")
    print(f"Token exists now: {result['token_exists']}")
    print(f"Token updated this run: {result['token_updated']}")
    return 0


if __name__ == "__main__":
    dispatch_cli(refresh_token="browser")
    raise SystemExit(main())
