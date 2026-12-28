"""Garmin backend protocol, shared client pagination, and backend factory."""
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Protocol, TypedDict, cast

from scripts.config import GarminConfig
from scripts.utils.sync_errors import GarminAuthenticationError


class GarminApiError(RuntimeError):
    """A safe error that never embeds a response body or authorization header."""


class PersonalApiAuthenticationError(GarminAuthenticationError, GarminApiError):
    pass


class ActivitySummary(TypedDict):
    activityId: int


def validate_activities(value: object) -> list[ActivitySummary]:
    if not isinstance(value, list) or any(
        not isinstance(item, dict) or type(item.get("activityId")) is not int
        or item["activityId"] <= 0 for item in value
    ):
        raise ValueError("Invalid Garmin activity list.")
    return cast(list[ActivitySummary], value)


class GarminBackend(Protocol):
    def authenticate(self) -> None: ...
    def list_activities(self, start: int, limit: int) -> list[ActivitySummary]: ...
    def prepare_downloads(self) -> None: ...
    def download_activity(self, activity_id: int) -> bytes: ...
    def close(self) -> None: ...


class GarminClient:
    def __init__(self, *, backend: GarminBackend, newest_num: int = 0):
        self.backend = backend
        self.newestNum = int(newest_num)

    def ensure_login(self) -> None:
        self.backend.authenticate()

    def getActivities(self, start: int, limit: int) -> list[ActivitySummary]:
        return validate_activities(self.backend.list_activities(start, limit))

    def get_activity_ids(
        self, *, full_scan: bool, is_known_page: Callable[[list[int]], bool],
    ) -> list[int]:
        return [item["activityId"] for page in self._activity_pages(full_scan, is_known_page) for item in page]

    def _activity_pages(
        self, full_scan: bool, is_known_page: Callable[[list[int]], bool] | None,
    ) -> Iterator[list[ActivitySummary]]:
        start = 0
        known_pages = 0
        maximum = 0 if full_scan else self.newestNum
        while not maximum or start < maximum:
            limit = min(100, maximum - start) if maximum else 100
            activities = self.getActivities(start=start, limit=limit)
            yield activities
            if len(activities) < limit:
                break
            if not full_scan and is_known_page is not None:
                known = is_known_page([item["activityId"] for item in activities])
                known_pages = known_pages + 1 if known else 0
                if known_pages >= 2:
                    break
            start += limit

    def prepare_downloads(self) -> None:
        self.backend.prepare_downloads()

    @property
    def validates_downloaded_zip(self) -> bool:
        return getattr(self.backend, "validates_downloaded_zip", False) is True

    def downloadFitActivity(self, activity_id: int) -> bytes:
        return self.backend.download_activity(activity_id)

    def close_downloads(self) -> None:
        self.backend.close()


def create_garmin_client(
    config: GarminConfig | Mapping[str, str | int], *,
    token_path: str | Path | None = None,
) -> GarminClient:
    if isinstance(config, Mapping):
        config = GarminConfig.from_values(config)
    if config.backend == "personal_api":
        if config.domain != "COM":
            raise ValueError("personal_api 当前仅支持 COM 国际区。")
        from scripts.garmin.com.personal_api import PersonalApiBackend
        backend = PersonalApiBackend(config.api_key)
    elif config.backend == "garth":
        from scripts.garmin.cn.garth_backend import GarthBackend
        options = {} if token_path is None else {"token_path": str(token_path)}
        backend = GarthBackend(
            config.email, config.password, config.domain,
            token_salt=config.token_salt, **options,
        )
    else:
        raise ValueError("不支持的 Garmin backend。")
    return GarminClient(newest_num=config.newest_num, backend=backend)
