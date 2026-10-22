"""Typed configuration created once at the account worker boundary."""
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
import re

try:
    from .config import PROJECT_ROOT, apply_runtime_env, load_config_values
except ImportError:
    from config import PROJECT_ROOT, apply_runtime_env, load_config_values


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
        return cls(str(values.get("GARMIN_BACKEND") or "garth"),
                   str(values.get("GARMIN_AUTH_DOMAIN") or "COM"),
                   *(str(values.get(key) or "") for key in
                     ("GARMIN_EMAIL", "GARMIN_PASSWORD", "GARMIN_TOKEN_SALT", "GARMIN_PERSONAL_API_KEY")),
                   int(values.get("GARMIN_NEWEST_NUM") or 0))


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
    if values.get("SYNC_ACCOUNT_WORKER") != "1" or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", account_id):
        raise ValueError("账号子进程缺少合法的账号组 id。")
    try:
        garmin = GarminConfig.from_values(values)
        options = SyncOptions(int(values.get("SYNC_UPLOAD_WORKERS") or 4),
                              int(values.get("SYNC_DOWNLOAD_WORKERS") or 4),
                              values.get("SYNC_FULL_SCAN") == "1")
    except (ValueError, TypeError):
        raise ValueError("同步数量或并发配置必须为整数。") from None
    if garmin.backend not in {"personal_api", "garth"} or garmin.domain not in {"COM", "CN"}:
        raise ValueError("Garmin backend 或区域配置错误。")
    if garmin.newest_num < 0 or not all(1 <= value <= 8 for value in (options.upload_workers, options.download_workers)):
        raise ValueError("同步数量或并发配置超出允许范围。")
    required = [garmin.email, values.get("COROS_EMAIL", ""), values.get("COROS_PASSWORD", "")]
    if garmin.backend == "personal_api":
        if garmin.domain != "COM" or not garmin.api_key or any(char.isspace() for char in garmin.api_key):
            raise ValueError("Personal API 需要 COM 区域与有效的 API Key。")
    else:
        required.extend((garmin.password, garmin.token_salt))
    if any(not value.strip() for value in required):
        raise ValueError("当前账号组缺少必要凭据。")
    root = Path(values.get("SYNC_STATE_ROOT") or PROJECT_ROOT / "db" / "accounts").resolve()
    state = root / account_id
    apply_runtime_env(values)
    return WorkerSettings(account_id, garmin, CorosConfig(values["COROS_EMAIL"], values["COROS_PASSWORD"]),
                          options, StatePaths(state, state / "garmin-fit"))
