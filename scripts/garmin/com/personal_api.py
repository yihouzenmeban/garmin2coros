import io
import re
import threading
import time
from collections.abc import Callable
import zipfile

import requests

from ..backend import (
    ActivitySummary, GarminApiError, PersonalApiAuthenticationError, validate_activities,
)
try:
    from ...utils.sync_errors import (
        is_transient_network_error, network_error_detail,
    )
except ImportError:
    from utils.sync_errors import (
        is_transient_network_error, network_error_detail,
    )


BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
ACTIVITIES_PATH = "/activitylist-service/activities/search/activities"
DOWNLOAD_PATH = "/download-service/files/activity"
RETRY_STATUSES = {429, 500, 502, 503, 504}


class PersonalApiBackend:
    # download_activity checks every member's CRC before returning the original bytes.
    validates_downloaded_zip = True

    def __init__(self, api_key: str, *, session_factory: Callable = requests.Session,
                 sleep: Callable = time.sleep, clock: Callable = time.monotonic):
        if not api_key.strip() or any(character.isspace() for character in api_key):
            raise ValueError("Garmin Personal API Key 不能为空或包含空白字符。")
        self._api_key = api_key
        self._session_factory = session_factory
        self.sleep = sleep
        self.clock = clock
        self._local = threading.local()
        self._sessions: list[requests.Session] = []
        self._sessions_lock = threading.Lock()
        self._token_lock = threading.Lock()
        self._token = ""
        self._generation = 0
        self._expires_at = 0.0

    def _session(self):
        if not hasattr(self._local, "session"):
            session = self._session_factory()
            with self._sessions_lock:
                self._sessions.append(session)
            self._local.session = session
        return self._local.session

    def _send(self, method: str, path: str, authorization: str, **kwargs):
        for attempt in range(3):
            try:
                response = self._session().request(
                    method, BASE_URL + path,
                    headers={"Authorization": authorization, "Accept": "*/*"},
                    timeout=(10, 30), allow_redirects=False, **kwargs,
                )
            except requests.RequestException as error:
                if not is_transient_network_error(error) or attempt == 2:
                    raise GarminApiError(
                        "Garmin Personal API 网络请求失败：" + network_error_detail(error)
                    ) from None
                self.sleep(0.5 * 2 ** attempt)
                continue
            if response.status_code not in RETRY_STATUSES or attempt == 2:
                return response
            delay = 0.5 * 2 ** attempt
            retry_after = response.headers.get("Retry-After", "")
            if isinstance(retry_after, str) and retry_after.isascii() and retry_after.isdigit():
                # Bound both the wait and parsing of an untrusted header.
                delay = min(int(retry_after[:6]), 30)
            response.close()
            self.sleep(delay)
        raise AssertionError("Unreachable retry state")

    def _access_token(self, rejected_generation: int | None = None) -> tuple[str, int]:
        with self._token_lock:
            if (self._token and self.clock() < self._expires_at
                    and rejected_generation != self._generation):
                return self._token, self._generation
            response = self._send("POST", TOKEN_PATH, "ApiKey " + self._api_key)
            try:
                if response.status_code in {400, 401, 403, 404}:
                    raise PersonalApiAuthenticationError(
                        f"Garmin Personal API Key 无效、已过期、已撤销或区域不匹配（HTTP {response.status_code}）；请检查并更换 Key。"
                    )
                self._check_status(response.status_code, token_request=True)
                token = response.text.strip()
                if not token or not re.fullmatch(r"[A-Za-z0-9_.~+/=-]+", token):
                    raise GarminApiError("Garmin Personal API 返回了无效的访问令牌。")
                self._token = token
                self._generation += 1
                self._expires_at = self.clock() + 86400 - 300
                return self._token, self._generation
            finally:
                response.close()

    @staticmethod
    def _check_status(status: int, *, token_request: bool = False) -> None:
        if status == 200:
            return
        if status in {401, 403}:
            raise PersonalApiAuthenticationError(f"Garmin Personal API 认证失效或权限不足（HTTP {status}）。")
        if status == 404 and not token_request:
            raise GarminApiError("Garmin Personal API 中不存在该运动或资源（HTTP 404）。")
        raise GarminApiError(f"Garmin Personal API 请求失败（HTTP {status}）。")

    def _get(self, path: str, **kwargs):
        token, generation = self._access_token()
        response = self._send("GET", path, "Bearer " + token, **kwargs)
        if response.status_code == 401:
            response.close()
            token, _ = self._access_token(rejected_generation=generation)
            response = self._send("GET", path, "Bearer " + token, **kwargs)
        try:
            self._check_status(response.status_code)
        except Exception:
            response.close()
            raise
        return response

    def authenticate(self) -> None:
        self._access_token()

    def list_activities(self, start: int, limit: int) -> list[ActivitySummary]:
        response = self._get(ACTIVITIES_PATH, params={"start": start, "limit": limit})
        try:
            try:
                data = response.json()
            except ValueError:
                raise GarminApiError("Garmin Personal API 返回了无效的运动列表。") from None
            return validate_activities(data)
        finally:
            response.close()

    def prepare_downloads(self) -> None:
        self.authenticate()

    def download_activity(self, activity_id: int) -> bytes:
        if type(activity_id) is not int or activity_id <= 0:
            raise ValueError("Garmin activity ID 必须是正整数。")
        response = self._get(f"{DOWNLOAD_PATH}/{activity_id}")
        try:
            content = response.content
        finally:
            response.close()
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                if not archive.namelist() or archive.testzip() is not None:
                    raise GarminApiError("Garmin Personal API 返回了损坏的运动 ZIP。")
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError):
            raise GarminApiError("Garmin Personal API 返回了无效的运动 ZIP。") from None
        return content

    def close(self) -> None:
        for session in self._sessions:
            session.close()
        self._sessions.clear()
        self._local = threading.local()
        self._token = ""
        self._expires_at = 0.0
