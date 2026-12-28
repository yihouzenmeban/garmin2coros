"""Shared storage client lifecycle and region selection."""
from typing import Any

from scripts.coros.coros_client import REGION_CONFIG
from scripts.utils.common import build_http_client
from .credentials import CredentialManager
from .sts import StsTokenError, fetch_sts_credentials


PART_SIZE = 5 * 1024 * 1024


class BaseOssClient:
    def __init__(
        self, bucket: str, service: str, v: int = 2, *,
        access_token: str | None = None, region_id: int,
    ):
        self.bucket = bucket
        self.service = service
        self.access_token = access_token
        self.region_id = region_id
        self.v = v
        self.req = build_http_client()
        self.client = None
        self._credentials = CredentialManager(self.initClient, on_close=self._close_session)
        self._credentials.get()

    def _close_session(self, session) -> None:
        raise NotImplementedError

    def initClient(self):
        raise NotImplementedError

    def _upload(self, session, file_path: str, file_name: str) -> str:
        raise NotImplementedError

    def _fetch_credentials(self) -> dict[str, Any]:
        credentials = fetch_sts_credentials(
            self.req, bucket=self.bucket, service=self.service,
            access_token=self.access_token, region_id=self.region_id, version=self.v,
        )
        if self.client is not None and self.bucket != credentials["Bucket"]:
            raise StsTokenError("COROS STS bucket changed during upload; retry the sync.")
        self.bucket = credentials["Bucket"]
        return credentials

    def close(self) -> None:
        try:
            self._credentials.close()
        finally:
            self.req.clear()

    def multipart_upload(self, filePath: str, fileName: str) -> str:
        return self._credentials.run(lambda session: self._upload(session, filePath, fileName))


def create_storage_client(coros_client):
    region_id = coros_client.regionId
    if region_id == 2:
        from .aliyun import AliOssClient as client_class
    elif region_id in (1, 3):
        from .aws import AwsOssClient as client_class
    else:
        raise ValueError("Unsupported COROS region.")
    config = REGION_CONFIG[region_id]
    return client_class(
        bucket=config["bucket"], service=config["service"],
        access_token=coros_client.accessToken, region_id=region_id,
    )
