from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor, wait
import io
import os
from pathlib import Path
import runpy
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import weakref
from scripts import account_config

from scripts.garmin import garmin_sync_coros
from coros.coros_client import CorosActivityUploadError, CorosLoginError
from garmin import garmin_db
from garmin import garth_auth
import config
from scripts.tests.test_transfer import archive_bytes
from worker_config import load_worker_settings, StatePaths
from oss.sts_token_error import StsTokenError


class GarminSyncCorosTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database_dir = Path(directory.name)
        for module in (config, garmin_db):
            self.start_patch(patch.object(module, "DB_DIR", str(self.database_dir)))
        self.start_patch(
            patch.object(config, "GARMIN_FIT_DIR", str(self.database_dir / "fit"))
        )
        self.start_patch(patch.dict(os.environ, {
            "SYNC_ACCOUNT_WORKER": "1", "SYNC_ACCOUNT_ID": "account_a",
            "GARMIN_EMAIL": "test@example.invalid",
            "GARMIN_PASSWORD": "test-password",
            "GARMIN_TOKEN_SALT": "test-salt",
            "GARMIN_AUTH_DOMAIN": "COM",
            "COROS_EMAIL": "test@example.invalid",
            "COROS_PASSWORD": "test-password",
        }))
        self.database = garmin_sync_coros.GarminDB("garmin.db")
        self.database.initDB()
        self.garmin = Mock()
        self.garmin.get_activity_ids.return_value = [11]
        self.garmin.downloadFitActivity.return_value = archive_bytes()
        self.coros = Mock()
        self.coros.regionId = 2
        self.coros.userId = "test-user"
        self.coros.accessToken = "test-login-token"
        self.coros.uploadActivity.return_value = True
        self.storage = Mock()
        self.storage.bucket = "sts-selected-bucket"
        self.storage.multipart_upload.return_value = "fit_zip/test-user/test.zip"
        self.garmin_factory = self.start_patch(
            patch("garmin.garmin_client.GarminClient", return_value=self.garmin)
        )
        self.start_patch(
            patch("sync.service.SyncRepository", return_value=self.database)
        )
        self.coros_factory = self.start_patch(
            patch("sync.service.CorosClient", return_value=self.coros)
        )
        self.ali_factory = self.start_patch(
            patch("oss.ali_oss_client.AliOssClient", return_value=self.storage)
        )
        self.aws_factory = self.start_patch(
            patch("oss.aws_oss_client.AwsOssClient", return_value=self.storage)
        )

    def start_patch(self, patcher):
        patched = patcher.start()
        self.addCleanup(patcher.stop)
        return patched

    def run_sync(self):
        output = io.StringIO()
        errors = io.StringIO()
        exit_code = 0
        settings = replace(load_worker_settings(), paths=StatePaths(self.database_dir, self.database_dir / "fit"))
        with patch("sync.service.load_worker_settings", return_value=settings), redirect_stdout(output), redirect_stderr(errors):
            try:
                runpy.run_path(garmin_sync_coros.__file__, run_name="__main__")
            except SystemExit as exception:
                exit_code = exception.code or 0
        return exit_code, output.getvalue(), errors.getvalue()

    def sync_status(self, activity_id):
        with closing(sqlite3.connect(self.database_dir / "garmin.db")) as connection:
            return connection.execute(
                "SELECT is_sync_coros FROM garmin_activity WHERE activity_id = ?",
                (activity_id,),
            ).fetchone()[0]

    def test_success_marks_synced_and_reports_counts(self):
        exit_code, output, errors = self.run_sync()

        self.assertEqual(exit_code, 0)
        self.assertEqual(errors, "")
        self.assertEqual(self.sync_status(11), 1)
        self.assertIn("获取 Garmin 运动：1 条", output)
        self.assertIn("待同步：1 条", output)
        self.assertIn("同步结果：成功 1 条，失败 0 条", output)
        self.assertEqual(
            self.coros.uploadActivity.call_args.args[0],
            self.storage.multipart_upload.return_value,
        )
        self.assertEqual(
            self.coros.uploadActivity.call_args.kwargs["bucket"], self.storage.bucket
        )
        self.ali_factory.assert_called_once_with(
            bucket="coros-oss", service="aliyun",
            access_token="test-login-token", region_id=2,
        )

    def run_with_simultaneous_results(self):
        def together(futures, *, timeout, return_when):
            if timeout == 0:
                return set(), set(futures)
            return wait(futures, timeout=3)

        with patch.dict(os.environ, {"SYNC_UPLOAD_WORKERS": "3"}), \
             patch("sync.service.wait", side_effect=together):
            return self.run_sync()

    def test_one_connection_per_sync_commits_ready_results_before_cache_cleanup(self):
        self.garmin.get_activity_ids.return_value = [11, 22, 33]
        connect = sqlite3.connect
        connections = []
        committed = []

        def open_database(path):
            connection = connect(path)
            connections.append(connection)
            return connection

        def check_commit(activity_id):
            count = observer.execute(
                "SELECT COUNT(*) FROM garmin_activity WHERE is_sync_coros=1"
            ).fetchone()[0]
            committed.append((activity_id, count))

        with closing(connect(self.database.path)) as observer, \
             patch("sync.repository.sqlite3.connect", side_effect=open_database), \
             patch("sync.service.ArchiveCache.remove", side_effect=check_commit):
            code, _, errors = self.run_with_simultaneous_results()
        self.assertEqual(code, 0, errors)
        self.assertCountEqual(committed, [(11, 3), (22, 3), (33, 3)])
        self.assertEqual(len(connections), 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            connections[0].execute("SELECT 1")

    def test_one_rejected_update_preserves_other_ready_imports_and_retries_only_that_row(self):
        self.garmin.get_activity_ids.return_value = [11, 22, 33]
        with closing(sqlite3.connect(self.database.path)) as observer:
            observer.execute("""CREATE TRIGGER reject_success BEFORE UPDATE ON garmin_activity
                WHEN OLD.activity_id=22 AND NEW.is_sync_coros=1
                BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END""")
            code, output, errors = self.run_with_simultaneous_results()
            rows = observer.execute(
                "SELECT activity_id,is_sync_coros,retry_count FROM garmin_activity ORDER BY id"
            ).fetchall()
        self.assertEqual(code, 1)
        self.assertEqual(rows, [(11, 1, 0), (22, 2, 1), (33, 1, 0)])
        self.assertEqual(self.coros.uploadActivity.call_count, 3)
        self.assertIn("同步结果：成功 2 条，失败 1 条", output)
        self.assertIn("更新同步状态", errors)
        self.assertEqual([p.name for p in (self.database_dir / "fit").iterdir()], ["22.zip"])

    def test_sync_closes_database_after_login_failure(self):
        self.garmin.ensure_login.side_effect = RuntimeError("synthetic failure")
        with closing(sqlite3.connect(self.database.path)) as connection, \
             patch("sync.repository.sqlite3.connect", return_value=connection):
            code, _, _ = self.run_sync()
            self.assertEqual(code, 1)
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute("SELECT 1")

    def test_cleanup_failure_does_not_hide_committed_sync_result(self):
        self.garmin.close_downloads.side_effect = RuntimeError("synthetic-private-error")
        self.storage.close.side_effect = RuntimeError("synthetic-private-error")
        code, output, errors = self.run_sync()
        self.assertEqual(code, 0)
        self.assertEqual(self.sync_status(11), 1)
        self.assertIn("会话清理失败", errors)
        self.assertNotIn("synthetic-private-error", output + errors)

    def test_personal_backend_downloads_archive_through_existing_sync_pipeline(self):
        import zipfile
        from scripts.garmin.garmin_client import GarminClient
        from scripts.garmin.com.personal_api import PersonalApiBackend
        from scripts.tests.test_personal_api import response

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("activity.fit", b"synthetic-fit")
        session = Mock()
        session.request.side_effect = [response(text="synthetic-token"),
                                       response(data=[{"activityId": 11}]),
                                       response(content=buffer.getvalue())]
        session_factory = Mock(return_value=session)
        backend = PersonalApiBackend("synthetic-key", session_factory=session_factory)
        self.garmin_factory.side_effect = GarminClient
        with patch.dict(os.environ, {"GARMIN_BACKEND": "personal_api",
                                     "GARMIN_PERSONAL_API_KEY": "synthetic-key"}), \
             patch("garmin.com.personal_api.PersonalApiBackend", return_value=backend):
            code, output, errors = self.run_sync()
        self.assertEqual(code, 0, errors)
        self.assertEqual(self.sync_status(11), 1)
        self.assertEqual(session.request.call_count, 3)
        session_factory.assert_called_once_with()
        session.close.assert_called_once_with()
        self.assertFalse((self.database_dir / "fit" / "11.zip").exists())
        self.coros.uploadActivity.assert_called_once()
        self.assertNotIn("synthetic-token", output + errors)

    def test_login_tls_failure_reports_safe_reason_and_preserves_pending_records(self):
        from requests import Request
        from requests.exceptions import SSLError

        self.database.saveActivity(11)
        self.garmin.ensure_login.side_effect = SSLError(
            "[SSL: UNEXPECTED_EOF_WHILE_READING] synthetic-private-value",
            request=Request("GET", "https://connectapi.garmin.com/private?token=synthetic-token").prepare(),
        )
        exit_code, output, errors = self.run_sync()
        self.assertEqual(exit_code, 1)
        self.assertIn("UNEXPECTED_EOF_WHILE_READING", errors)
        self.assertIn("connectapi.garmin.com", errors)
        self.assertNotIn("synthetic-", errors)
        self.assertEqual(self.sync_status(11), 0)
        self.storage.multipart_upload.assert_not_called()

    def test_sync_consumes_selected_json_account_values(self):
        profile = account_config.parse_config({"accounts": [{
            "id": "account_a", "options": {"GARMIN_NEWEST_NUM": 6},
            "garmin": {"email": "local@example.invalid", "password": "local-test-password",
                       "token_salt": "local-test-salt", "domain": "CN"},
            "coros": {"email": "coros@example.invalid", "password": "coros-test-password"},
        }]})[0]
        with patch.dict(os.environ, account_config.worker_environment(profile, {}), clear=True):
            exit_code, output, errors = self.run_sync()

        self.assertEqual(exit_code, 0)
        self.assertEqual(errors, "")
        backend = self.garmin_factory.call_args.kwargs["backend"]
        self.assertEqual((backend.email, backend.password, backend.auth_domain),
                         ("local@example.invalid", "local-test-password", "CN"))
        self.assertEqual(backend.token_path, str(self.database_dir / "garth_token.enc"))
        self.assertEqual(self.garmin_factory.call_args.kwargs["newest_num"], 6)
        self.coros_factory.assert_called_once_with(
            "coros@example.invalid", "coros-test-password",
        )

    def test_failed_records_are_retried_even_when_garmin_returns_no_new_records(self):
        self.database.saveActivity(11)
        self.database.updateExceptionSyncStatus(11)
        self.garmin.get_activity_ids.return_value = []

        exit_code, output, errors = self.run_sync()

        self.assertEqual(exit_code, 0)
        self.assertEqual(self.sync_status(11), 1)
        self.garmin.downloadFitActivity.assert_called_once_with(11)

    def test_rejected_import_returns_failure_and_remains_retryable(self):
        self.coros.uploadActivity.return_value = False

        exit_code, output, errors = self.run_sync()

        self.assertEqual(exit_code, 1)
        self.assertEqual(self.sync_status(11), 2)
        self.assertEqual(self.database.getUnSyncActivity(), [11])
        self.assertIn("同步结果：成功 0 条，失败 1 条", output)

    def test_import_exception_returns_failure_and_can_succeed_on_the_next_run(self):
        self.coros.uploadActivity.side_effect = CorosActivityUploadError(
            "COROS activity import rejected: result=9999, status=None."
        )

        exit_code, output, errors = self.run_sync()

        self.assertEqual(exit_code, 1)
        self.assertEqual(self.sync_status(11), 2)
        self.assertIn("result=9999", errors)
        self.coros.uploadActivity.side_effect = None
        self.assertEqual(self.run_sync()[0], 0)
        self.assertEqual(self.sync_status(11), 1)

    def test_failed_download_returns_failure_and_is_not_uploaded(self):
        self.garmin.downloadFitActivity.side_effect = RuntimeError("download failed")

        exit_code, output, errors = self.run_sync()

        self.assertEqual(exit_code, 1)
        self.assertEqual(self.sync_status(11), 2)
        self.storage.multipart_upload.assert_not_called()
        self.coros.uploadActivity.assert_not_called()
        self.assertIn("下载", errors)

    def test_failed_transfers_release_download_data_before_the_next_job(self):
        self.check_failed_transfers_release_download_data(workers=1)

    def test_pool_releases_failed_download_data_while_another_transfer_is_active(self):
        self.check_failed_transfers_release_download_data(workers=2)

    def check_failed_transfers_release_download_data(self, workers):
        class Payload(bytearray):
            status_code = 401

        # Hold one pool slot so the other cannot start a new download before failure accounting.
        release = threading.Event()
        self.garmin.get_activity_ids.return_value = [11, 22, 33] if workers == 1 else [44, 11, 22, 33]
        previous = []
        released = []

        def download(activity_id):
            if activity_id == 44:
                self.assertTrue(release.wait(3))
                return archive_bytes()
            if previous:
                released.append(previous[-1]() is None)
            content = Payload(b"synthetic-private-response")
            previous.append(weakref.ref(content))
            if activity_id == 11:
                return content
            if activity_id == 22:
                try:
                    raise ConnectionError("UNEXPECTED_EOF_WHILE_READING")
                except ConnectionError as cause:
                    error = RuntimeError("private-test-marker")
                    error.response = content
                    raise error from cause
            release.set()
            return archive_bytes()

        self.garmin.downloadFitActivity.side_effect = download
        with patch.dict(os.environ, {"SYNC_UPLOAD_WORKERS": str(workers)}):
            code, output, errors = self.run_sync()
        self.assertEqual(released, [True, True])
        self.assertEqual(code, 3)
        self.assertEqual(self.database.pending_ids(), [11, 22])
        self.assertEqual(self.sync_status(33), 1)
        self.assertIn("下载失败：ValueError", errors)
        self.assertIn("下载失败：RuntimeError；UNEXPECTED_EOF_WHILE_READING", errors)
        self.assertNotIn("private", output + errors)

    def test_only_garmin_authentication_failures_request_browser_recovery(self):
        from utils.sync_errors import GarminAuthenticationError

        self.garmin.get_activity_ids.side_effect = GarminAuthenticationError("Garmin 认证失效")
        self.assertEqual(self.run_sync()[0], 3)
        self.garmin.get_activity_ids.side_effect = None
        self.garmin.downloadFitActivity.side_effect = GarminAuthenticationError("Garmin 认证失效")
        self.assertEqual(self.run_sync()[0], 3)
        self.assertEqual(self.sync_status(11), 2)

    def test_failed_storage_upload_does_not_import_or_mark_synced(self):
        self.storage.multipart_upload.side_effect = RuntimeError("upload failed")

        exit_code, output, errors = self.run_sync()

        self.assertEqual(exit_code, 1)
        self.assertEqual(self.sync_status(11), 2)
        self.coros.uploadActivity.assert_not_called()
        self.assertIn("上传", errors)

    def test_one_failed_activity_does_not_skip_the_other_pending_activities(self):
        self.garmin.get_activity_ids.return_value = [11, 22]
        def import_activity(object_key, checksum, filename, size, **kwargs):
            if filename == "11.zip":
                raise CorosActivityUploadError("test import failure")
            return True

        self.coros.uploadActivity.side_effect = import_activity

        exit_code, output, errors = self.run_sync()

        self.assertEqual(exit_code, 1)
        self.assertEqual(self.sync_status(11), 2)
        self.assertEqual(self.sync_status(22), 1)
        self.assertIn("同步结果：成功 1 条，失败 1 条", output)

    def test_failed_status_write_drains_active_imports_before_retry(self):
        self.garmin.get_activity_ids.return_value = [11, 22, 33]
        second_started = threading.Event()
        allow_second = threading.Event()
        mark_failed = self.database.mark_failed

        def import_activity(object_key, checksum, filename, size, **kwargs):
            if filename == "11.zip":
                self.assertTrue(second_started.wait(2))
            if filename == "22.zip":
                second_started.set()
                self.assertTrue(allow_second.wait(2))
            return True

        def record_failure(activity_id, **kwargs):
            allow_second.set()
            mark_failed(activity_id, **kwargs)

        with closing(sqlite3.connect(self.database.path)) as connection:
            connection.execute("""CREATE TRIGGER reject_first BEFORE UPDATE ON garmin_activity
                WHEN OLD.activity_id=11 BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END""")
            self.coros.uploadActivity.side_effect = import_activity
            with patch.dict(os.environ, {"SYNC_UPLOAD_WORKERS": "2"}), \
                 patch.object(self.database, "mark_failed", side_effect=record_failure):
                code, _, errors = self.run_sync()
            connection.execute("DROP TRIGGER reject_first")

        self.assertEqual(code, 1)
        self.assertIn("记录同步失败", errors)
        self.assertEqual(self.coros.uploadActivity.call_count, 2)
        self.assertEqual(self.database.pending_ids(), [11, 33])
        self.assertTrue((self.database_dir / "fit" / "11.zip").exists())
        self.assertFalse((self.database_dir / "fit" / "22.zip").exists())
        self.coros.uploadActivity.reset_mock(side_effect=True)
        self.assertEqual(self.run_sync()[0], 0)
        self.assertCountEqual([call.args[2] for call in self.coros.uploadActivity.call_args_list],
                              ["11.zip", "33.zip"])

    def test_uploads_overlap_with_bounded_downloads_and_main_thread_database_writes(self):
        self.garmin.get_activity_ids.return_value = [11, 22, 33, 44]
        owner = threading.get_ident()
        barrier = threading.Barrier(2, timeout=1)
        lock = threading.Lock()
        upload_threads = set()
        downloaded = completed = active = peak = 0
        original_update = self.database.mark_synced_many
        update_threads = set()

        def download(activity_id):
            nonlocal downloaded
            self.assertNotEqual(threading.get_ident(), owner)
            with lock:
                downloaded += 1
                self.assertLessEqual(downloaded - completed, 2)
            return archive_bytes()

        def upload(file_path, object_name):
            nonlocal completed, active, peak
            with lock:
                upload_threads.add(threading.get_ident())
                active += 1
                peak = max(peak, active)
            barrier.wait()
            with lock:
                active -= 1
                completed += 1
            return f"fit_zip/{object_name}"

        def update(activity_ids):
            update_threads.add(threading.get_ident())
            original_update(activity_ids)

        self.garmin.downloadFitActivity.side_effect = download
        self.storage.multipart_upload.side_effect = upload
        with patch.dict(os.environ, {"SYNC_UPLOAD_WORKERS": "2"}), \
             patch.object(self.database, "mark_synced_many", side_effect=update):
            code, output, errors = self.run_sync()

        self.assertEqual(code, 0, errors)
        self.assertEqual(peak, 2)
        self.assertEqual(len(upload_threads), 2)
        self.assertNotIn(owner, upload_threads)
        self.assertEqual(update_threads, {owner})
        self.assertEqual([self.sync_status(activity_id) for activity_id in (11, 22, 33, 44)], [1, 1, 1, 1])
        self.ali_factory.assert_called_once()

    def test_downloads_overlap_and_have_their_own_concurrency_limit(self):
        self.garmin.get_activity_ids.return_value = list(range(1, 7))
        lock = threading.Lock()
        barrier = threading.Barrier(2, timeout=2)
        active = peak = 0

        def download(activity_id):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            barrier.wait()
            with lock:
                active -= 1
            return archive_bytes()

        self.garmin.downloadFitActivity.side_effect = download
        with patch.dict(os.environ, {"SYNC_UPLOAD_WORKERS": "4", "SYNC_DOWNLOAD_WORKERS": "2"}):
            code, output, errors = self.run_sync()
        self.assertEqual(code, 0, errors)
        self.assertEqual(peak, 2)
        self.garmin.prepare_downloads.assert_called_once()
        self.garmin.close_downloads.assert_called_once()
        self.assertIn("下载累计", output)
        self.assertIn("上传累计", output)

    def test_one_upload_worker_preserves_serial_processing(self):
        self.garmin.get_activity_ids.return_value = [11, 22]
        events = []
        download_threads = []

        def download(activity_id):
            download_threads.append(threading.get_ident())
            events.append(f"download {activity_id}")
            return archive_bytes()

        self.garmin.downloadFitActivity.side_effect = download
        self.coros.uploadActivity.side_effect = lambda object_key, checksum, filename, size, **kwargs: events.append(f"import {filename}") or True
        with patch.dict(os.environ, {"SYNC_UPLOAD_WORKERS": "1"}):
            self.assertEqual(self.run_sync()[0], 0)
        self.assertEqual(events, ["download 11", "import 11.zip", "download 22", "import 22.zip"])
        self.assertEqual(download_threads, [threading.get_ident()] * 2)

    def test_serial_batch_stops_when_import_cannot_be_recorded(self):
        self.garmin.get_activity_ids.return_value = [11, 22]
        with closing(sqlite3.connect(self.database.path)) as connection:
            connection.execute("""CREATE TRIGGER reject_first BEFORE UPDATE ON garmin_activity
                WHEN OLD.activity_id=11 BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END""")
            with patch.dict(os.environ, {"SYNC_UPLOAD_WORKERS": "1"}):
                code, _, errors = self.run_sync()
        self.assertEqual(code, 1)
        self.assertIn("记录同步失败", errors)
        self.garmin.downloadFitActivity.assert_called_once_with(11)
        self.coros.uploadActivity.assert_called_once()
        self.assertEqual(self.database.pending_ids(), [11, 22])
        self.assertTrue((self.database_dir / "fit" / "11.zip").exists())

    def test_default_upload_pool_has_four_workers(self):
        self.garmin.get_activity_ids.return_value = [11, 22]
        with patch.dict(os.environ, {"SYNC_UPLOAD_WORKERS": "4"}), \
             patch("sync.service.ThreadPoolExecutor", wraps=ThreadPoolExecutor) as pool:
            self.assertEqual(self.run_sync()[0], 0)
        pool.assert_called_once_with(max_workers=4)

    def test_completed_progress_includes_failed_import_and_committed_success(self):
        self.garmin.get_activity_ids.return_value = [11, 22]

        def upload(file_path, object_key):
            if Path(file_path).stem == "11":
                raise RuntimeError("synthetic-private-password")
            return object_key

        self.storage.multipart_upload.side_effect = upload
        code, output, errors = self.run_sync()
        self.assertEqual(code, 1)
        self.assertEqual([self.sync_status(activity_id) for activity_id in (11, 22)], [2, 1])
        self.assertIn("2/2 (100%) 成功 1 失败 1", output)
        self.assertNotRegex(output + errors, r"运动 \d+")
        self.assertIn("失败摘要：上传失败：RuntimeError（1 条）", errors)
        self.assertNotIn("synthetic-private-password", output + errors)

    def test_many_upload_failures_are_summarized_without_per_activity_log_spam(self):
        self.garmin.get_activity_ids.return_value = list(range(1, 61))
        self.storage.multipart_upload.side_effect = RuntimeError("synthetic-private-password")
        code, output, errors = self.run_sync()
        self.assertEqual(code, 1)
        self.assertIn("60/60 (100%) 成功 0 失败 60", output)
        self.assertLessEqual(len(output.splitlines()), 28)
        self.assertEqual(errors.count("失败摘要："), 1)
        self.assertNotIn("synthetic-private-password", output + errors)

    def test_empty_batch_reports_complete_progress_without_starting_upload_pool(self):
        self.garmin.get_activity_ids.return_value = []
        with patch("sync.service.ThreadPoolExecutor") as pool:
            code, output, errors = self.run_sync()
        self.assertEqual(code, 0)
        self.assertIn("0/0 (100%)", output)
        pool.assert_not_called()

    def test_duplicate_pending_rows_are_uploaded_once_and_count_as_one_activity(self):
        with closing(sqlite3.connect(self.database_dir / "garmin.db")) as database:
            with database:
                database.execute("DROP INDEX garmin_activity_unique_id")
                database.executemany("INSERT INTO garmin_activity (activity_id) VALUES (?)", [(11,), (11,)])
        self.garmin.get_activity_ids.return_value = []
        code, output, errors = self.run_sync()
        self.assertEqual(code, 0, errors)
        self.garmin.downloadFitActivity.assert_called_once_with(11)
        self.storage.multipart_upload.assert_called_once()
        self.coros.uploadActivity.assert_called_once()
        self.assertFalse(self.database.getUnSyncActivity())
        self.assertIn("1/1 (100%) 成功 1 失败 0", output)

    def test_no_pending_records_reports_zero_and_skips_coros_login(self):
        self.database.saveActivity(11)
        self.database.updateSyncStatus(11)

        exit_code, output, errors = self.run_sync()

        self.assertEqual(exit_code, 0)
        self.assertIn("待同步：0 条", output)
        self.coros.login.assert_not_called()
        self.ali_factory.assert_not_called()
        self.aws_factory.assert_not_called()
        self.assertIn("模块加载耗时：", output)

    def test_full_scan_checkpoint_enables_incremental_runs_and_manual_override(self):
        self.database.saveActivity(11)
        self.database.updateSyncStatus(11)
        with patch.dict(os.environ, {"GARMIN_NEWEST_NUM": "0"}):
            code, output, errors = self.run_sync()
            self.assertEqual(code, 0, errors)
            self.assertIn("扫描模式：完整扫描", output)
            self.assertTrue(self.garmin.get_activity_ids.call_args.kwargs["full_scan"])
            self.assertTrue((self.database_dir / "garmin-scan.json").exists())
            code, output, errors = self.run_sync()
            self.assertEqual(code, 0, errors)
            self.assertIn("扫描模式：增量扫描", output)
            self.assertFalse(self.garmin.get_activity_ids.call_args.kwargs["full_scan"])
            with patch.dict(os.environ, {"SYNC_FULL_SCAN": "1", "GARMIN_NEWEST_NUM": "6"}):
                code, output, errors = self.run_sync()
                self.assertEqual(code, 0, errors)
                self.assertIn("扫描模式：完整扫描", output)
                self.assertTrue(self.garmin.get_activity_ids.call_args.kwargs["full_scan"])

    def test_limited_scan_logs_the_configured_window(self):
        with patch.dict(os.environ, {"GARMIN_NEWEST_NUM": "6"}):
            code, output, errors = self.run_sync()
        self.assertEqual(code, 0, errors)
        self.assertIn("扫描模式：限量增量扫描（最多 6 条）", output)

    def test_incremental_scan_inserts_only_new_ids_and_keeps_known_retries(self):
        from scripts.garmin.garmin_client import GarminClient
        from utils.activity_scan import ScanState

        self.database.save_activities(range(1, 299))
        self.database.mark_synced_many(range(1, 299))
        self.database.mark_failed(42)
        ScanState(self.database_dir / "garmin-scan.json").mark_complete()
        backend = Mock()
        ids = [301, 301, *range(1, 299)]
        backend.list_activities.side_effect = [
            [{"activityId": value} for value in ids[start:start + 100]]
            for start in (0, 100, 200)
        ]
        backend.download_activity.return_value = archive_bytes()
        self.garmin_factory.return_value = GarminClient(backend=backend)
        code, output, errors = self.run_sync()
        self.assertEqual(code, 0, errors)
        self.assertIn("获取 Garmin 运动：300 条", output)
        self.assertCountEqual([call.args[2] for call in self.coros.uploadActivity.call_args_list],
                              ["42.zip", "301.zip"])
        with closing(sqlite3.connect(self.database.path)) as observer:
            self.assertEqual(observer.execute(
                "SELECT seq FROM sqlite_sequence WHERE name='garmin_activity'"
            ).fetchone(), (299,))

    def test_full_scan_releases_earlier_pages_and_discards_partial_results(self):
        from scripts.garmin.garmin_client import GarminClient

        class Summary(dict):
            pass

        first_page = None
        released = []

        def list_activities(start, limit):
            nonlocal first_page
            if start == 200:
                released.append(first_page() is None)
                raise RuntimeError("synthetic page failure")
            page = [Summary(activityId=i + 1) for i in range(start, start + limit)]
            if start == 0:
                first_page = weakref.ref(page[0])
            return page

        backend = Mock()
        backend.list_activities.side_effect = list_activities
        self.garmin_factory.return_value = GarminClient(backend=backend)
        with patch.dict(os.environ, {"SYNC_FULL_SCAN": "1"}):
            code, _, errors = self.run_sync()
        self.assertEqual(code, 1)
        self.assertIn("获取 Garmin", errors)
        self.assertEqual(released, [True])
        self.assertEqual(self.database.known_ids(), set())
        self.assertFalse((self.database_dir / "garmin-scan.json").exists())

    def test_failed_scan_does_not_advance_full_scan_checkpoint(self):
        self.garmin.get_activity_ids.return_value = None
        self.assertEqual(self.run_sync()[0], 1)
        self.assertFalse((self.database_dir / "garmin-scan.json").exists())

    def test_invalid_garmin_activity_response_is_not_reported_as_success(self):
        self.garmin.get_activity_ids.return_value = None

        exit_code, output, errors = self.run_sync()

        self.assertEqual(exit_code, 1)
        self.assertIn("获取 Garmin", errors)

    def test_login_failure_returns_nonzero_without_logging_credentials(self):
        self.coros.login.side_effect = CorosLoginError("test-password")

        exit_code, output, errors = self.run_sync()

        self.assertEqual(exit_code, 1)
        self.assertIn("登录 COROS", errors)
        self.assertNotIn("test-password", output + errors)
        self.assertEqual(self.sync_status(11), 0)

    def test_aws_bucket_matches_the_coros_account_region(self):
        self.coros.regionId = 1

        exit_code, output, errors = self.run_sync()

        self.assertEqual(exit_code, 0)
        self.aws_factory.assert_called_once_with(
            bucket="coros-s3", service="aws",
            access_token="test-login-token", region_id=1,
        )
        self.ali_factory.assert_not_called()

    def test_sts_failure_reports_the_safe_http_error_and_remains_retryable(self):
        self.ali_factory.side_effect = StsTokenError("COROS STS request failed: HTTP 401.")

        exit_code, output, errors = self.run_sync()

        self.assertEqual(exit_code, 1)
        self.assertIn("HTTP 401", errors)
        self.assertEqual(self.sync_status(11), 2)
        self.coros.uploadActivity.assert_not_called()

    def test_prepare_failure_commits_all_retries_before_reporting_progress(self):
        self.garmin.get_activity_ids.return_value = [11, 22, 33]
        self.ali_factory.side_effect = StsTokenError("COROS STS request failed: HTTP 401.")
        with closing(sqlite3.connect(self.database_dir / "garmin.db")) as connection:
            connection.execute("""CREATE TRIGGER reject_update BEFORE UPDATE ON garmin_activity
                WHEN OLD.activity_id=22 BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END""")
            code, output, errors = self.run_sync()
            self.assertEqual(code, 1)
            self.assertIn("记录同步失败", errors)
            self.assertNotIn("1/3", output)
            self.assertEqual([self.sync_status(i) for i in (11, 22, 33)], [0, 0, 0])
            connection.execute("DROP TRIGGER reject_update")
        code, output, errors = self.run_sync()
        self.assertEqual(code, 1)
        self.assertIn("3/3 (100%) 成功 0 失败 3", output)
        self.assertIn("HTTP 401.（3 条）", errors)
        self.assertEqual([self.sync_status(i) for i in (11, 22, 33)], [2, 2, 2])
        self.garmin.downloadFitActivity.assert_not_called()
        self.coros.uploadActivity.assert_not_called()

    def test_oauth_consumer_failure_reports_actionable_error_without_syncing(self):
        self.garmin.get_activity_ids.side_effect = garth_auth.GarthOAuthConsumerError(
            "TLS/网络连接异常",
        )

        exit_code, output, errors = self.run_sync()

        self.assertEqual(exit_code, 1)
        self.assertIn("获取 Garmin 运动", errors)
        self.assertIn("OAuth 参数", errors)
        self.assertIn("HTTPS_PROXY", errors)
        self.assertNotIn("test-password", output + errors)
        self.assertFalse(self.database.getUnSyncActivity())
        self.coros.login.assert_not_called()


if __name__ == "__main__":
    unittest.main()
