from typing import Protocol, TypedDict, cast
try:
    from ..utils.sync_errors import GarminAuthenticationError
except ImportError:
    from utils.sync_errors import GarminAuthenticationError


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
