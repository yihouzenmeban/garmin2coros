from functools import wraps
import logging
import os
import threading
import time

import requests

from scripts.utils.sync_errors import (
    GarminAuthenticationError, is_garmin_auth_error, is_transient_network_error,
    network_error_detail, response_status,
)
from .garth_auth import (
    GarthOAuthConsumerError, GarthTokenStoreError, apply_browser_user_agent,
    configure_domain, has_encrypted_token, load_garth, read_encrypted_token,
    remove_garth_user_agent, require_token_path, write_encrypted_token,
)


ACTIVITIES_PATH = "/activitylist-service/activities/search/activities"
DOWNLOAD_PATH = "/download-service/files/activity"

garth = load_garth()
logger = logging.getLogger(__name__)


class GarminNoLoginException(GarminAuthenticationError):
    pass


def _requires_login(func):
    @wraps(func)
    def wrapper(self, *args, **kwargs):
        try:
            self.authenticate()
            return func(self, *args, **kwargs)
        except GarminAuthenticationError:
            raise
        except Exception as error:
            if is_garmin_auth_error(error):
                raise GarminAuthenticationError("Garmin 认证失效。") from None
            raise
    return wrapper


class GarthBackend:
    def __init__(self, email, password, auth_domain, token_salt=None, *, token_path):
        self.auth_domain = auth_domain
        self.email = email
        self.password = password
        self.garthClient = garth
        self.token_salt = token_salt
        self.token_path = str(require_token_path(token_path))
        self._download_snapshot = None
        self._download_local = threading.local()
        self._download_clients = []
        self._download_lock = threading.Lock()

    def _persist_garth_token(self):
        if not self.token_salt:
            logger.warning("GARMIN_TOKEN_SALT is not configured, skip GARTH_TOKEN persistence.")
            return
        write_encrypted_token(self.token_path, self.token_salt, self.garthClient.client.dumps())

    def _restore_session_from_token(self):
        if not self.token_salt or not has_encrypted_token(self.token_path):
            return False
        self.garthClient.client.loads(read_encrypted_token(self.token_path, self.token_salt))
        # Touch a protected resource to confirm the restored token is still usable.
        self.garthClient.client.username
        remove_garth_user_agent(self.garthClient)
        self._persist_garth_token()
        return True

    def _login_with_password(self):
        if not self.email or not self.password:
            raise GarminNoLoginException(
                "GARMIN_EMAIL and GARMIN_PASSWORD are required when GARTH_TOKEN cannot be restored."
            )
        configure_domain(self.garthClient, self.auth_domain)
        apply_browser_user_agent(self.garthClient)
        self.garthClient.login(self.email, self.password)
        remove_garth_user_agent(self.garthClient)
        self._persist_garth_token()

    def _login_with_browser(self):
        if not self.token_salt:
            raise GarminNoLoginException(
                "GARMIN_TOKEN_SALT is required when GARMIN_LOGIN_MODE=browser."
            )
        try:
            from .token_generator import generate_token_via_browser

            generate_token_via_browser(
                env={
                    "GARMIN_AUTH_DOMAIN": self.auth_domain,
                    "GARMIN_EMAIL": self.email,
                    "GARMIN_PASSWORD": self.password,
                    "GARMIN_TOKEN_SALT": self.token_salt,
                },
                timeout_seconds=int(os.environ.get("GARMIN_BROWSER_TIMEOUT_SECONDS", "300")),
                token_path=self.token_path,
            )
        except (GarminAuthenticationError, GarthOAuthConsumerError):
            raise
        except RuntimeError:
            raise GarminNoLoginException("Garmin 浏览器认证失败。") from None
        except TimeoutError:
            raise GarminNoLoginException("Garmin 浏览器认证超时。") from None
        if not self._restore_session_from_token():
            raise GarminNoLoginException(
                "GARTH_TOKEN browser refresh completed, but session restore still failed."
            )

    def authenticate(self):
        delays = (60, 180)
        for attempt in range(len(delays) + 1):
            try:
                self._ensure_login_once()
                return
            except Exception as error:
                if not is_transient_network_error(error) or attempt == len(delays):
                    raise
                logger.warning(
                    "Garmin 登录网络异常：%s；%s 秒后重试（%s/%s）",
                    network_error_detail(error), delays[attempt], attempt + 2, len(delays) + 1,
                )
                time.sleep(delays[attempt])

    def _ensure_login_once(self):
        try:
            self.garthClient.client.username
            remove_garth_user_agent(self.garthClient)
            return
        except Exception as error:
            if (isinstance(error, requests.exceptions.RequestException) or response_status(error) is not None) and not is_garmin_auth_error(error):
                raise
            logger.debug("No active Garmin session; trying saved GARTH_TOKEN.")

        try:
            if self._restore_session_from_token():
                return
        except GarthTokenStoreError as err:
            logger.warning("Failed to restore GARTH_TOKEN: %s", type(err).__name__)
        except Exception as err:
            if (isinstance(err, requests.exceptions.RequestException) or response_status(err) is not None) and not is_garmin_auth_error(err):
                raise
            logger.warning("GARTH_TOKEN validation failed: %s", type(err).__name__)

        if str(os.environ.get("GARMIN_LOGIN_MODE", "")).strip().lower() == "browser":
            self._login_with_browser()
        else:
            self._login_with_password()

    @_requires_login
    def _download(self, path, **kwargs):
        return self.garthClient.download(path, **kwargs)

    @_requires_login
    def _connectapi(self, path, **kwargs):
        return self.garthClient.connectapi(path, **kwargs)

    def list_activities(self, start: int, limit: int):
        return self._connectapi(path=ACTIVITIES_PATH, params={"start": str(start), "limit": str(limit)})

    def prepare_downloads(self):
        self.authenticate()
        self._download_snapshot = self.garthClient.client.dumps()

    def close(self):
        for client in self._download_clients:
            client.sess.close()
        self._download_clients.clear()
        self._download_snapshot = None
        self._download_local = threading.local()

    def download_activity(self, activity_id: int) -> bytes:
        url = f"{DOWNLOAD_PATH}/{activity_id}"
        if self._download_snapshot is None:
            return self._download(url)
        if not hasattr(self._download_local, "client"):
            client = self.garthClient.Client()
            client.loads(self._download_snapshot)
            client.configure(
                domain=self.garthClient.client.domain, timeout=30, retries=2,
                telemetry_enabled=False, telemetry_send_to_logfire=False,
            )
            client.sess.headers.pop("User-Agent", None)
            self._download_local.client = client
            with self._download_lock:
                self._download_clients.append(client)
        return self._download_local.client.download(url)
