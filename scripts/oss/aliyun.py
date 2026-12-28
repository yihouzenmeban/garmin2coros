"""Aliyun uploads with one bucket client per worker thread."""
from contextlib import ExitStack
from dataclasses import dataclass, field
import os
import threading

from .credentials import UploadSession
from .storage import PART_SIZE, BaseOssClient


class AliOssError(RuntimeError):
    pass


@dataclass(frozen=True)
class _AliSession(UploadSession):
    local: threading.local = field(default_factory=threading.local)
    clients: ExitStack = field(default_factory=ExitStack)


class AliOssClient(BaseOssClient):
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
