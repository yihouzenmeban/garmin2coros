from concurrent.futures import ThreadPoolExecutor
import io
from pathlib import Path
import tempfile
import threading
import tracemalloc
import unittest
from unittest.mock import Mock, patch
import zipfile

from scripts.sync.transfer import ActivityTransfer, ArchiveCache, valid_archive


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

    def test_valid_archive_preserves_bytes_validation(self):
        empty = io.BytesIO()
        with zipfile.ZipFile(empty, "w"):
            pass
        damaged = bytearray(archive_bytes())
        damaged[30 + len("activity.fit")] ^= 1
        for content, expected in ((archive_bytes(), True), (empty.getvalue(), False),
                                  (b"invalid zip", False), (bytes(damaged), False)):
            with self.subTest(content=content):
                self.assertEqual(valid_archive(content), expected)

    def test_cache_hit_validation_has_bounded_memory(self):
        if tracemalloc.is_tracing():
            self.skipTest("Peak allocation measurement requires an isolated trace.")
        path = self.cache.path(11)
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("activity.fit", b"x" * (8 * 1024 * 1024))

        tracemalloc.start()
        try:
            result = self.cache.get_or_download(11, self.garmin.downloadFitActivity)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        self.assertEqual(result, path)
        self.garmin.downloadFitActivity.assert_not_called()
        self.assertLess(peak, 4 * 1024 * 1024)

    def test_valid_download_buffers_are_cached_and_reused_byte_for_byte(self):
        data = archive_bytes()
        for activity_id, buffer_type in enumerate((bytes, bytearray, memoryview), 1):
            with self.subTest(buffer_type=buffer_type):
                download = Mock(return_value=buffer_type(data))
                path = self.cache.get_or_download(activity_id, download)
                self.assertEqual(path.read_bytes(), data)
                self.assertEqual(self.cache.get_or_download(activity_id, download), path)
                download.assert_called_once_with(activity_id)

    def test_failed_import_keeps_valid_cache_and_retry_reuses_it(self):
        self.importer.import_activity.side_effect = RuntimeError("synthetic failure")
        self.assertIsNotNone(self.transfer.run(11).error)
        self.importer.import_activity.side_effect = None
        self.assertIsNone(self.transfer.run(11).error)
        self.garmin.downloadFitActivity.assert_called_once_with(11)
        self.assertTrue(self.cache.path(11).is_file())
        self.cache.remove(11)
        self.assertFalse(self.cache.path(11).exists())

    def test_personal_api_checks_each_download_once_and_rechecks_cached_files(self):
        from scripts.garmin.client import GarminApiError, GarminClient
        from scripts.garmin.com.personal_api import PersonalApiBackend
        from scripts.tests.test_personal_api import response

        content = archive_bytes()
        damaged = bytearray(content)
        damaged[30 + len("activity.fit")] ^= 1
        session = Mock()
        session.request.side_effect = [
            response(text="synthetic-token"), response(content=content),
            response(content=content), response(content=bytes(damaged)),
        ]
        backend = PersonalApiBackend("synthetic-key", session_factory=lambda: session)
        self.addCleanup(backend.close)
        transfer = ActivityTransfer(GarminClient(backend=backend), self.importer, self.cache,
                                    threading.BoundedSemaphore(1))
        with patch.object(zipfile.ZipFile, "testzip", autospec=True, side_effect=zipfile.ZipFile.testzip) as check:
            self.assertIsNone(transfer.run(11).error)
            self.assertEqual(check.call_count, 1)
            self.assertIsNone(transfer.run(11).error)
            self.assertEqual(check.call_count, 2)
            self.cache.path(11).write_bytes(damaged)
            self.assertIsNone(transfer.run(11).error)
            self.assertEqual(check.call_count, 4)
            self.assertEqual(self.cache.path(11).read_bytes(), content)
            self.assertIsInstance(transfer.run(22).error, GarminApiError)
            self.assertFalse(self.cache.path(22).exists())
            self.assertEqual(self.importer.import_activity.call_count, 3)

    def test_corrupt_cache_is_replaced_and_invalid_download_is_not_uploaded(self):
        self.cache.path(11).write_bytes(b"partial download")
        self.assertIsNone(self.transfer.run(11).error)
        self.assertEqual(self.cache.path(11).read_bytes(), self.garmin.downloadFitActivity.return_value)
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

    def test_crc_corrupt_cache_is_downloaded_again(self):
        damaged = bytearray(archive_bytes())
        damaged[30 + len("activity.fit")] ^= 1
        self.cache.path(11).write_bytes(damaged)
        self.assertIsNone(self.transfer.run(11).error)
        self.garmin.downloadFitActivity.assert_called_once_with(11)
        self.assertEqual(self.cache.path(11).read_bytes(), self.garmin.downloadFitActivity.return_value)

    def test_cache_validation_io_failure_is_reported_without_download(self):
        self.cache.path(11).write_bytes(archive_bytes())
        error = PermissionError("synthetic read failure")
        with patch.object(zipfile, "ZipFile", side_effect=error):
            result = self.transfer.run(11)
        self.assertEqual(result.stage, "下载")
        self.assertIs(result.error, error)
        self.garmin.downloadFitActivity.assert_not_called()
        self.importer.import_activity.assert_not_called()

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
