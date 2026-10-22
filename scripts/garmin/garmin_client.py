from .backend import ActivitySummary, GarminBackend, validate_activities


class GarminClient:
    def __init__(self, email="", password="", auth_domain="", newest_num=0,
                 token_salt=None, token_path=None, *, backend: GarminBackend | None = None):
        if backend is None:
            from .cn.garth_backend import GarthBackend

            options = {} if token_path is None else {"token_path": token_path}
            backend = GarthBackend(email, password, auth_domain, token_salt=token_salt, **options)
        self.backend = backend
        self.newestNum = int(newest_num)

    def ensure_login(self) -> None:
        self.backend.authenticate()

    def getActivities(self, start: int, limit: int) -> list[ActivitySummary]:
        return validate_activities(self.backend.list_activities(start, limit))

    def getAllActivities(self, known_ids: set[int] | None = None, full_scan: bool = False) -> list[ActivitySummary]:
        all_activities = []
        start = 0
        known_pages = 0
        maximum = 0 if full_scan else self.newestNum
        while not maximum or start < maximum:
            limit = min(100, maximum - start) if maximum else 100
            activities = validate_activities(self.getActivities(start=start, limit=limit))
            all_activities.extend(activities)
            known_pages = known_pages + 1 if known_ids and all(item["activityId"] in known_ids for item in activities) else 0
            if len(activities) < limit or (not full_scan and known_pages >= 2):
                break
            start += limit
        return all_activities

    def prepare_downloads(self) -> None:
        self.backend.prepare_downloads()

    def downloadFitActivity(self, activity_id: int) -> bytes:
        return self.backend.download_activity(activity_id)

    def close_downloads(self) -> None:
        self.backend.close()
