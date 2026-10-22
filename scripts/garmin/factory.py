from collections.abc import Mapping
from pathlib import Path

try:
    from ..worker_config import GarminConfig
except ImportError:
    from worker_config import GarminConfig
from . import garmin_client


def create_garmin_client(config: GarminConfig | Mapping[str, str | int], *,
                         token_path: str | Path | None = None) -> garmin_client.GarminClient:
    if isinstance(config, Mapping):
        config = GarminConfig.from_values(config)
    if config.backend == "personal_api":
        if config.domain != "COM":
            raise ValueError("personal_api 当前仅支持 COM 国际区。")
        from .com.personal_api import PersonalApiBackend
        backend = PersonalApiBackend(config.api_key)
    elif config.backend == "garth":
        from .cn.garth_backend import GarthBackend
        options = {} if token_path is None else {"token_path": str(token_path)}
        backend = GarthBackend(config.email, config.password, config.domain,
                               token_salt=config.token_salt, **options)
    else:
        raise ValueError("不支持的 Garmin backend。")
    return garmin_client.GarminClient(newest_num=config.newest_num, backend=backend)
