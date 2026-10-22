from concurrent.futures import ThreadPoolExecutor
import io
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock
import zipfile

from scripts.garmin import garmin_sync_coros
from sync.transfer import ActivityTransfer, ArchiveCache


def archive_bytes():
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("activity.fit", b"synthetic-fit")
    return output.getvalue()


class ActivityTransferTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cache = ArchiveCache(Path(directory.name))
        self.garmin = Mock()
        self.garmin.downloadFitActivity.return_value = archive_bytes()
        self.importer = Mock()
        self.transfer = ActivityTransfer(self.garmin, self.importer, self.cache,
                                         threading.BoundedSemaphore(1))

    def test_failed_import_keeps_valid_cache_and_retry_reuses_it(self):
        self.importer.import_activity.side_effect = RuntimeError("synthetic failure")
        self.assertIsNotNone(self.transfer.run(11).error)
        self.importer.import_activity.side_effect = None
        self.assertIsNone(self.transfer.run(11).error)
        self.garmin.downloadFitActivity.assert_called_once_with(11)
        self.assertTrue(self.cache.path(11).is_file())
        self.cache.remove(11)
        self.assertFalse(self.cache.path(11).exists())

    def test_corrupt_cache_is_replaced_and_invalid_download_is_not_uploaded(self):
        self.cache.path(11).write_bytes(b"partial download")
        self.assertIsNone(self.transfer.run(11).error)
        self.assertEqual(self.cache.path(11).read_bytes(), archive_bytes())
        self.garmin.downloadFitActivity.return_value = b"invalid zip"
        self.assertEqual(self.transfer.run(22).stage, "下载")
        self.assertEqual(self.importer.import_activity.call_count, 1)
        self.assertFalse(self.cache.path(22).exists())

    def test_corrupt_compressed_cache_is_downloaded_again(self):
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("activity.fit", b"x" * 1000)
        damaged = bytearray(output.getvalue())
        damaged[30 + len("activity.fit")] = 6  # Invalid DEFLATE block type.
        self.cache.path(11).write_bytes(damaged)
        self.assertIsNone(self.transfer.run(11).error)
        self.garmin.downloadFitActivity.assert_called_once_with(11)

    def test_download_limit_is_shared_between_transfers(self):
        active = peak = 0
        lock = threading.Lock()

        def download(activity_id):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(active, peak)
            data = archive_bytes()
            with lock:
                active -= 1
            return data

        self.garmin.downloadFitActivity.side_effect = download
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(self.transfer.run, range(1, 9)))
        self.assertTrue(all(result.error is None for result in results))
        self.assertEqual(peak, 1)
