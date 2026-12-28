from contextlib import nullcontext
import hashlib
from pathlib import Path
from typing import Protocol

from .coros_client import CorosActivityUploadError


def calculate_md5_file(file_path) -> str:
    md5 = hashlib.md5()
    buffer = memoryview(bytearray(64 * 1024))
    with open(file_path, "rb", buffering=0) as source:
        while size := source.readinto(buffer):
            md5.update(buffer[:size])
    return md5.hexdigest()


class StorageClient(Protocol):
    bucket: str

    def multipart_upload(self, file_path: str, object_name: str) -> str: ...
    def close(self) -> None: ...


class ImportStageError(RuntimeError):
    def __init__(self, stage: str, error: Exception):
        super().__init__(stage)
        self.stage = stage
        self.error = error


class CorosImporter:
    def __init__(self, client, storage: StorageClient, timings=None):
        self.client = client
        self.storage = storage
        self.timings = timings

    def import_activity(self, activity_id: int, file_path: Path) -> None:
        stage = "上传"
        try:
            checksum = calculate_md5_file(str(file_path))
            with self.timings.measure(stage) if self.timings else nullcontext():
                object_key = self.storage.multipart_upload(
                    str(file_path), f"{self.client.userId}/{checksum}.zip")
            stage = "导入 COROS"
            with self.timings.measure(stage) if self.timings else nullcontext():
                accepted = self.client.uploadActivity(
                    object_key, checksum, f"{activity_id}.zip", file_path.stat().st_size,
                    bucket=self.storage.bucket)
            if not accepted:
                raise CorosActivityUploadError("COROS activity import was not accepted.")
        except Exception as error:
            raise ImportStageError(stage, error) from error

    def close(self) -> None:
        self.storage.close()
