"""COROS STS credential fetch and region-specific storage clients (SDKs loaded lazily)."""
import base64
from contextlib import ExitStack
from dataclasses import dataclass, field
from http.cookies import SimpleCookie
import json
import os
import threading
from typing import Any

from scripts.coros.coros_client import REGION_CONFIG
from scripts.oss.credentials import CredentialManager, UploadSession
from scripts.utils.common import build_http_client


STS_DECODE_SALT = "9y78gpoERW4lBNYL"
PART_SIZE = 5 * 1024 * 1024


class StsTokenError(Exception):
    pass


class AliOssError(RuntimeError):
    pass


def _decode_credentials(encoded: str) -> Any:
    raw = base64.b64decode(encoded.replace(STS_DECODE_SALT, "")).decode("utf-8")
    return json.loads(raw)


def fetch_sts_credentials(
    http_client,
    *,
    bucket: str,
    service: str,
    access_token: str | None,
    region_id: int,
    version: int = 2,
) -> dict[str, Any]:
    import urllib3

    if not isinstance(access_token, str) or not access_token:
        raise StsTokenError("COROS login is required to obtain upload credentials.")
    region_config = REGION_CONFIG.get(region_id)
    if region_config is None:
        raise StsTokenError("Unsupported COROS region for upload credentials.")
    service_fields = {
        "aliyun": ("AccessKeySecret", "SecurityToken"),
        "aws": ("SecretAccessKey", "SessionToken"),
    }
    if service not in service_fields:
        raise StsTokenError("Unsupported COROS storage service.")

    cookies = SimpleCookie()
    cookies[region_config["TOKEN"]] = access_token
    cookies[region_config["CREGION"]] = str(region_id)
    cookie_header = cookies.output(header="", sep="; ").strip()
    url = f"{region_config['hostname']}/api/proxy/oss/sts"
    try:
        response = http_client.request(
            "GET", url,
            fields={"bucket": bucket, "service": service, "v": version},
            headers={"Cookie": cookie_header, "Accept": "application/json"},
            timeout=urllib3.Timeout(connect=10, read=30),
        )
    except Exception as error:
        raise StsTokenError(f"COROS STS request failed ({type(error).__name__}).") from error

    if response.status != 200:
        raise StsTokenError(f"COROS STS request failed: HTTP {response.status}.")
    try:
        payload = json.loads(response.data)
    except (ValueError, TypeError) as error:
        raise StsTokenError("COROS STS response is not valid JSON (HTTP 200).") from error

    code = payload.get("code") if isinstance(payload, dict) else None
    if code != 200:
        safe_code = code if isinstance(code, int) else "unknown"
        raise StsTokenError(f"COROS STS request rejected: code={safe_code}.")
    data = payload.get("data")
    encoded_credentials = data.get("credentials") if isinstance(data, dict) else None
    if not isinstance(encoded_credentials, str) or not encoded_credentials:
        raise StsTokenError("COROS STS response has no credentials.")
    try:
        credentials = _decode_credentials(encoded_credentials)
    except Exception as error:
        raise StsTokenError(
            f"COROS STS credentials could not be decoded ({type(error).__name__})."
        ) from error

    required_fields = ("AccessKeyId", "Region", "Bucket", *service_fields[service])
    if not isinstance(credentials, dict):
        raise StsTokenError("COROS STS credentials are not a JSON object.")
    missing = [
        field for field in required_fields
        if not isinstance(credentials.get(field), str) or not credentials[field]
    ]
    if missing:
        raise StsTokenError(
            f"COROS STS credentials are missing required fields: {', '.join(missing)}."
        )
    return credentials


@dataclass(frozen=True)
class _AliSession(UploadSession):
    local: threading.local = field(default_factory=threading.local)
    clients: ExitStack = field(default_factory=ExitStack)


class _BaseOssClient:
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


class AliOssClient(_BaseOssClient):
    def __init__(
        self, bucket="coros-oss", service="aliyun", v=2, *,
        access_token: str | None = None, region_id: int = 2,
    ):
        self._clients_lock = threading.Lock()
        super().__init__(bucket, service, v, access_token=access_token, region_id=region_id)

    def _close_session(self, session: _AliSession) -> None:
        session.clients.close()

    def initClient(self) -> _AliSession:
        import oss2

        credentials = self._fetch_credentials()
        region = credentials["Region"]
        if not region.startswith("oss-"):
            region = f"oss-{region}"
        auth = oss2.StsAuth(
            credentials["AccessKeyId"], credentials["AccessKeySecret"], credentials["SecurityToken"],
        )
        self.client = oss2.Bucket(auth, f"https://{region}.aliyuncs.com", self.bucket, connect_timeout=30)
        session = _AliSession(self.bucket, self.client)
        session.clients.callback(self.client.session.session.close)
        session.local.client = self.client
        return session

    def _upload_client(self, session: _AliSession):
        if not hasattr(session.local, "client"):
            import oss2

            client = oss2.Bucket(
                session.client.auth, session.client.endpoint, session.bucket, connect_timeout=30,
            )
            with self._clients_lock:
                session.clients.callback(client.session.session.close)
            session.local.client = client
        return session.local.client

    def _upload(self, session: _AliSession, filePath: str, fileName: str) -> str:
        from oss2 import SizedFileAdapter, determine_part_size
        from oss2.models import PartInfo

        client = self._upload_client(session)
        key = f"fit_zip/{fileName}"
        total_size = os.path.getsize(filePath)
        if total_size < PART_SIZE:
            result = client.put_object_from_file(key, filePath)
            if result.status != 200:
                raise AliOssError("阿里云文件上传失败")
            return key
        init_result = client.init_multipart_upload(key)
        if init_result.status != 200:
            raise AliOssError("初始化阿里云分片上传异常")
        upload_id = init_result.upload_id
        part_size = determine_part_size(total_size, preferred_size=PART_SIZE)
        parts = []
        try:
            with open(filePath, "rb") as fileobj:
                part_number = 1
                offset = 0
                while offset < total_size:
                    num_to_upload = min(part_size, total_size - offset)
                    result = client.upload_part(
                        key, upload_id, part_number, SizedFileAdapter(fileobj, num_to_upload),
                    )
                    if result.status != 200:
                        raise AliOssError("阿里云分片上传失败")
                    parts.append(PartInfo(part_number, result.etag))
                    offset += num_to_upload
                    part_number += 1
            result = client.complete_multipart_upload(key, upload_id, parts)
            if result.status != 200:
                raise AliOssError("阿里云分片合并失败")
        except Exception:
            try:
                client.abort_multipart_upload(key, upload_id)
            except Exception:
                pass
            raise
        return key


class AwsOssClient(_BaseOssClient):
    def __init__(
        self, bucket="eu-coros", service="aws", v=2, *,
        access_token: str | None = None, region_id: int = 3,
    ):
        super().__init__(bucket, service, v, access_token=access_token, region_id=region_id)

    def _close_session(self, session: UploadSession) -> None:
        session.client.close()

    def initClient(self) -> UploadSession:
        import boto3
        from botocore.config import Config

        credentials = self._fetch_credentials()
        self.client = boto3.client(
            "s3",
            region_name=credentials["Region"],
            aws_access_key_id=credentials["AccessKeyId"],
            aws_secret_access_key=credentials["SecretAccessKey"],
            aws_session_token=credentials["SessionToken"],
            config=Config(
                connect_timeout=10, read_timeout=30, max_pool_connections=8,
                retries={"max_attempts": 2, "mode": "standard"},
            ),
        )
        return UploadSession(self.bucket, self.client)

    def _upload(self, session: UploadSession, filePath: str, fileName: str) -> str:
        from boto3.s3.transfer import TransferConfig

        config = TransferConfig(
            multipart_threshold=PART_SIZE,
            max_concurrency=1,
            multipart_chunksize=PART_SIZE,
            use_threads=False,
        )
        object_key = f"fit_zip/{fileName}"
        session.client.upload_file(filePath, Bucket=session.bucket, Key=object_key, Config=config)
        return object_key


def create_storage_client(coros_client):
    region_id = coros_client.regionId
    if region_id == 2:
        client_class = AliOssClient
    elif region_id in (1, 3):
        client_class = AwsOssClient
    else:
        raise ValueError("Unsupported COROS region.")
    config = REGION_CONFIG[region_id]
    return client_class(
        bucket=config["bucket"], service=config["service"],
        access_token=coros_client.accessToken, region_id=region_id,
    )
