"""Single-account worker: authentication recovery and sync lifecycle."""
import argparse
from collections.abc import Callable
import os
import sys
import time

try:
    from .worker_config import WorkerSettings, load_worker_settings
except ImportError:
    from worker_config import WorkerSettings, load_worker_settings


def sync_account(settings: WorkerSettings) -> int:
    started = time.monotonic()
    from sync.service import main
    return main(time.monotonic() - started, settings=settings)


def refresh_in_browser(settings: WorkerSettings, *, headless: bool) -> int:
    from garmin.cn.generate_garth_token_browser import generate_token_via_browser
    from garmin.cn.garth_auth import load_garth
    from garmin.cn.garth_token_store import read_encrypted_token
    os.environ.update(GARMIN_BROWSER_HEADLESS="1" if headless else "0",
                      GARMIN_BROWSER_CI_MODE="1" if headless else "0")
    try:
        generate_token_via_browser(
            env={"GARMIN_EMAIL": settings.garmin.email,
                 "GARMIN_PASSWORD": settings.garmin.password,
                 "GARMIN_TOKEN_SALT": settings.garmin.token_salt,
                 "GARMIN_AUTH_DOMAIN": settings.garmin.domain},
            timeout_seconds=int(os.environ.get("GARMIN_BROWSER_TIMEOUT_SECONDS", "600")),
            token_path=settings.paths.token_file)
        # A retry shares this worker process: replace the previous in-memory session.
        load_garth().client.loads(read_encrypted_token(str(settings.paths.token_file), settings.garmin.token_salt))
        return 0
    except Exception:
        print("Garmin 浏览器认证失败，请检查配置或网络。", file=sys.stderr)
        return 1


def run(settings: WorkerSettings, mode: str, *, sync: Callable = sync_account,
        refresh: Callable = refresh_in_browser) -> int:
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
    args = parser.parse_args(argv)
    mode = "--headless-only" if args.headless_only else "--browser-only" if args.browser_only else "default"
    try:
        return run(load_worker_settings(), mode)
    except ValueError as error:
        print(f"配置错误：{error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
