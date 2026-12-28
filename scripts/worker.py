"""Single-account worker: sync lifecycle, auth check, and token refresh."""
import argparse
from collections.abc import Callable
import os
import sys
import time

from scripts.config import WorkerSettings, load_worker_settings


def sync_account(settings: WorkerSettings) -> int:
    started = time.monotonic()
    from scripts.sync.service import main
    return main(time.monotonic() - started, settings=settings)


def check_auth(settings: WorkerSettings) -> int:
    from scripts.garmin.client import GarminApiError, create_garmin_client
    from scripts.utils.sync_errors import GARMIN_AUTH_EXIT_CODE, is_garmin_auth_error, network_error_detail

    client = None
    try:
        client = create_garmin_client(settings.garmin, token_path=settings.paths.token_file)
        client.ensure_login()
        activities = client.getActivities(0, 1)
        print("Garmin 认证与运动读取检查通过。", flush=True)
        if activities:
            print(f"最近运动 ID：{activities[0]['activityId']}；请在 Garmin Connect 中核对账号。", flush=True)
        else:
            print("当前账号没有运动记录，无法通过运动 ID 核对账号。", flush=True)
        return 0
    except Exception as error:
        detail = str(error) if isinstance(error, GarminApiError) else network_error_detail(error)
        print(f"Garmin 认证检查失败：{detail}", file=sys.stderr, flush=True)
        return GARMIN_AUTH_EXIT_CODE if is_garmin_auth_error(error) else 1
    finally:
        if client is not None:
            client.close_downloads()


def _garmin_env(settings: WorkerSettings) -> dict[str, str]:
    return {
        "GARMIN_EMAIL": settings.garmin.email,
        "GARMIN_PASSWORD": settings.garmin.password,
        "GARMIN_TOKEN_SALT": settings.garmin.token_salt,
        "GARMIN_AUTH_DOMAIN": settings.garmin.domain,
    }


def refresh_token_mode(settings: WorkerSettings, kind: str) -> int:
    if settings.garmin.backend == "personal_api":
        raise ValueError("personal_api 不支持浏览器或密码刷新；请使用 --check-auth。")
    from scripts.garmin.cn.token_generator import (
        generate_token, generate_token_via_browser, print_token_result,
    )

    try:
        if kind == "browser":
            result = generate_token_via_browser(
                env=_garmin_env(settings),
                timeout_seconds=int(os.environ.get("GARMIN_BROWSER_TIMEOUT_SECONDS", "300")),
                token_path=settings.paths.token_file,
            )
        else:
            result = generate_token(env=_garmin_env(settings), token_path=settings.paths.token_file)
    except Exception as exc:
        print(f"Generate Garmin token failed: {exc}", file=sys.stderr)
        return 1
    print_token_result(result, browser=kind == "browser")
    return 0


def refresh_in_browser(settings: WorkerSettings, *, headless: bool) -> int:
    from scripts.garmin.cn.garth_auth import load_garth, read_encrypted_token
    from scripts.garmin.cn.token_generator import generate_token_via_browser

    os.environ.update(
        GARMIN_BROWSER_HEADLESS="1" if headless else "0",
        GARMIN_BROWSER_CI_MODE="1" if headless else "0",
    )
    try:
        generate_token_via_browser(
            env=_garmin_env(settings),
            timeout_seconds=int(os.environ.get("GARMIN_BROWSER_TIMEOUT_SECONDS", "600")),
            token_path=settings.paths.token_file,
        )
        # A retry shares this worker process: replace the previous in-memory session.
        load_garth().client.loads(read_encrypted_token(str(settings.paths.token_file), settings.garmin.token_salt))
        return 0
    except Exception:
        print("Garmin 浏览器认证失败，请检查配置或网络。", file=sys.stderr)
        return 1


def run(
    settings: WorkerSettings, mode: str, *,
    sync: Callable = sync_account, refresh: Callable = refresh_in_browser,
) -> int:
    if mode not in {"default", "--headless-only", "--browser-only"}:
        raise ValueError("不支持的同步模式。")
    personal = settings.garmin.backend == "personal_api"
    if personal and mode == "--browser-only":
        raise ValueError("personal_api 不支持 --browser-only；请使用 --check-auth。")
    if mode == "--browser-only":
        status = refresh(settings, headless=False)
        if status:
            return status
    os.environ.update(GARMIN_BROWSER_HEADLESS="1", GARMIN_BROWSER_CI_MODE="1")
    status = sync(settings)
    if status != 3 or personal or mode != "default":
        return status
    print("Garmin 认证失败，打开浏览器刷新后重试当前组。", flush=True)
    status = refresh(settings, headless=False)
    if status:
        return status
    os.environ.update(GARMIN_BROWSER_HEADLESS="1", GARMIN_BROWSER_CI_MODE="1")
    return sync(settings)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="执行已隔离的单账号同步")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--headless-only", action="store_true")
    modes.add_argument("--browser-only", action="store_true")
    modes.add_argument("--check-auth", action="store_true")
    modes.add_argument("--refresh-token", choices=("browser", "password"))
    args = parser.parse_args(argv)
    try:
        settings = load_worker_settings()
        if args.check_auth:
            return check_auth(settings)
        if args.refresh_token:
            return refresh_token_mode(settings, args.refresh_token)
        mode = "--headless-only" if args.headless_only else "--browser-only" if args.browser_only else "default"
        return run(settings, mode)
    except ValueError as error:
        print(f"配置错误：{error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
