from collections.abc import Callable, Iterator

from .backend import ActivitySummary, GarminBackend, validate_activities


class GarminClient:
    def __init__(self, *, backend: GarminBackend, newest_num: int = 0):
        self.backend = backend
        self.newestNum = int(newest_num)

    def ensure_login(self) -> None:
        self.backend.authenticate()

    def getActivities(self, start: int, limit: int) -> list[ActivitySummary]:
        return validate_activities(self.backend.list_activities(start, limit))

    def getAllActivities(
        self, known_ids: set[int] | None = None, full_scan: bool = False, *,
        is_known_page: Callable[[list[int]], bool] | None = None,
    ) -> list[ActivitySummary]:
        if is_known_page is None and known_ids:
            is_known_page = known_ids.issuperset
        return [item for page in self._activity_pages(full_scan, is_known_page) for item in page]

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
