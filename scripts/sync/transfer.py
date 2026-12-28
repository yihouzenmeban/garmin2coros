from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
import threading

from scripts.coros.importer import ImportStageError
from scripts.utils.common import atomic_write, valid_zip_archive


valid_archive = valid_zip_archive


class ArchiveCache:
    def __init__(self, directory: Path):
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)

    def path(self, activity_id: int) -> Path:
        if type(activity_id) is not int or activity_id <= 0:
            raise ValueError("Activity ID must be a positive integer.")
        return self.directory / f"{activity_id}.zip"

    def get_or_download(self, activity_id: int, download, *, download_validated: bool = False) -> Path:
        path = self.path(activity_id)
        if path.exists() and valid_archive(path):
            return path
        content = download(activity_id)
        if download_validated is not True and not valid_archive(content):
            raise ValueError("Invalid Garmin activity ZIP.")
        atomic_write(path, content, prefix=".download-")
        return path

    def remove(self, activity_id: int) -> None:
        self.path(activity_id).unlink(missing_ok=True)


@dataclass(frozen=True)
class TransferResult:
    activity_id: int
    stage: str
    error: Exception | None = None


class ActivityTransfer:
    def __init__(
        self, garmin, importer, cache: ArchiveCache,
        download_slots: threading.BoundedSemaphore, timings=None,
    ):
        self.garmin = garmin
        self.importer = importer
        self.cache = cache
        self.download_slots = download_slots
        self.timings = timings

    def run(self, activity_id: int) -> TransferResult:
        stage = "下载"
        try:
            with self.download_slots, self.timings.measure(stage) if self.timings else nullcontext():
                path = self.cache.get_or_download(
                    activity_id, self.garmin.downloadFitActivity,
                    download_validated=getattr(self.garmin, "validates_downloaded_zip", False),
                )
            stage = "导入 COROS"
            self.importer.import_activity(activity_id, path)
            return TransferResult(activity_id, stage)
        except ImportStageError as error:
            return TransferResult(activity_id, error.stage, error.error)
        except Exception as error:
            return TransferResult(activity_id, stage, error)
