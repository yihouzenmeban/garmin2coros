"""Runtime environment helpers and typed worker configuration (stdlib only)."""
from collections.abc import Mapping
from dataclasses import dataclass, field
import os
from pathlib import Path
import re


PROJECT_ROOT = Path(__file__).resolve().parent.parent
ACCOUNT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
API_KEY_ENV_RE = re.compile(r"GARMIN_[A-Z0-9_]*API_KEY")
VALID_DOMAINS = ("COM", "CN")
VALID_BACKENDS = ("garth", "personal_api")
RUNTIME_ENV_KEYS = {
    "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
    "https_proxy", "http_proxy", "no_proxy",
    "GARMIN_LOGIN_MODE", "GARMIN_BROWSER_HEADLESS", "GARMIN_BROWSER_CI_MODE",
    "GARMIN_BROWSER_TIMEOUT_SECONDS",
}


def validate_id(account_id: object) -> None:
    if not isinstance(account_id, str) or not ACCOUNT_ID_RE.fullmatch(account_id):
        raise ValueError("账号组 id 必须为 1–64 位字母、数字、下划线或连字符，且不能以符号开头。")


def validate_worker_count(key: str, value: object) -> int:
    if type(value) is not int or not 1 <= value <= 8:
        raise ValueError(f"{key} 必须是 1–8 的整数。")
    return value


def validate_api_key(key: str, message: str) -> str:
    if not key.strip() or any(character.isspace() for character in key):
        raise ValueError(message)
    return key


def load_config_values(env: Mapping[str, str] | None = None) -> dict[str, str]:
    if env is not None:
        return dict(env)
    if os.environ.get("SYNC_ACCOUNT_WORKER") != "1" or not os.environ.get("SYNC_ACCOUNT_ID"):
        raise ValueError("请使用 run_sync.sh 从 config.local.json 选择账号组运行。")
    return dict(os.environ)


def apply_runtime_env(env: Mapping[str, str] | None = None) -> None:
    source = load_config_values(env)
    for key in RUNTIME_ENV_KEYS:
        if key in source:
            os.environ[key] = source[key]


@dataclass(frozen=True)
class GarminConfig:
    backend: str
    domain: str
    email: str = field(default="", repr=False)
    password: str = field(default="", repr=False)
    token_salt: str = field(default="", repr=False)
    api_key: str = field(default="", repr=False)
    newest_num: int = 0

    @classmethod
    def from_values(cls, values: Mapping[str, str | int]):
        return cls(
            str(values.get("GARMIN_BACKEND") or "garth"),
            str(values.get("GARMIN_AUTH_DOMAIN") or "COM"),
            *(str(values.get(key) or "") for key in
              ("GARMIN_EMAIL", "GARMIN_PASSWORD", "GARMIN_TOKEN_SALT", "GARMIN_PERSONAL_API_KEY")),
            int(values.get("GARMIN_NEWEST_NUM") or 0),
        )


@dataclass(frozen=True)
class CorosConfig:
    email: str = field(repr=False)
    password: str = field(repr=False)


@dataclass(frozen=True)
class SyncOptions:
    upload_workers: int = 4
    download_workers: int = 4
    full_scan: bool = False


@dataclass(frozen=True)
class StatePaths:
    state_dir: Path
    fit_dir: Path

    @property
    def database(self) -> Path:
        return self.state_dir / "garmin.db"

    @property
    def token_file(self) -> Path:
        return self.state_dir / "garth_token.enc"


@dataclass(frozen=True)
class WorkerSettings:
    account_id: str
    garmin: GarminConfig
    coros: CorosConfig
    options: SyncOptions
    paths: StatePaths


def load_worker_settings(env: Mapping[str, str] | None = None) -> WorkerSettings:
    values = load_config_values(env)
    account_id = values.get("SYNC_ACCOUNT_ID", "")
    if values.get("SYNC_ACCOUNT_WORKER") != "1" or not ACCOUNT_ID_RE.fullmatch(account_id):
        raise ValueError("账号子进程缺少合法的账号组 id。")
    try:
        garmin = GarminConfig.from_values(values)
        options = SyncOptions(
            int(values.get("SYNC_UPLOAD_WORKERS") or 4),
            int(values.get("SYNC_DOWNLOAD_WORKERS") or 4),
            values.get("SYNC_FULL_SCAN") == "1",
        )
    except (ValueError, TypeError):
        raise ValueError("同步数量或并发配置必须为整数。") from None
    if garmin.backend not in VALID_BACKENDS or garmin.domain not in VALID_DOMAINS:
        raise ValueError("Garmin backend 或区域配置错误。")
    if garmin.newest_num < 0:
        raise ValueError("同步数量或并发配置超出允许范围。")
    try:
        validate_worker_count("SYNC_UPLOAD_WORKERS", options.upload_workers)
        validate_worker_count("SYNC_DOWNLOAD_WORKERS", options.download_workers)
    except ValueError:
        raise ValueError("同步数量或并发配置超出允许范围。") from None
    required = [garmin.email, values.get("COROS_EMAIL", ""), values.get("COROS_PASSWORD", "")]
    if garmin.backend == "personal_api":
        if garmin.domain != "COM":
            raise ValueError("Personal API 需要 COM 区域与有效的 API Key。")
        validate_api_key(garmin.api_key, "Personal API 需要 COM 区域与有效的 API Key。")
    else:
        required.extend((garmin.password, garmin.token_salt))
    if any(not value.strip() for value in required):
        raise ValueError("当前账号组缺少必要凭据。")
    root = Path(values.get("SYNC_STATE_ROOT") or PROJECT_ROOT / "db" / "accounts").resolve()
    state = root / account_id
    apply_runtime_env(values)
    return WorkerSettings(
        account_id, garmin, CorosConfig(values["COROS_EMAIL"], values["COROS_PASSWORD"]),
        options, StatePaths(state, state / "garmin-fit"),
    )
