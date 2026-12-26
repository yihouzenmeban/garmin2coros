from concurrent.futures import ThreadPoolExecutor
import threading
import unittest
from unittest.mock import Mock

from scripts.oss.credentials import CredentialManager


class ExpiredCredentialsError(RuntimeError):
    code = "SecurityTokenExpired"


class UploadCredentialsTest(unittest.TestCase):
    def test_completed_upload_can_return_while_another_worker_refreshes(self):
        started = threading.Event()
        refreshing = threading.Event()
        resume = threading.Event()

        def load():
            if not started.is_set():
                return "old"
            refreshing.set()
            self.assertTrue(resume.wait(5))
            return "new"

        def finish(session):
            started.set()
            self.assertTrue(refreshing.wait(5))
            return session

        manager = CredentialManager(load)
        with ThreadPoolExecutor(max_workers=2) as pool:
            completed = pool.submit(manager.run, finish)
            try:
                self.assertTrue(started.wait(5))
                retry = pool.submit(manager.run, Mock(side_effect=[ExpiredCredentialsError(), "uploaded"]))
                self.assertTrue(refreshing.wait(5))
                self.assertEqual(completed.result(timeout=2), "old")
            finally:
                resume.set()
            self.assertEqual(retry.result(timeout=5), "uploaded")

    def test_concurrent_expiration_refreshes_once_and_replays_each_upload(self):
        loader = Mock(side_effect=["old-session", "new-session"])
        manager = CredentialManager(loader)
        barrier = threading.Barrier(4, timeout=2)

        def upload(session):
            if session == "old-session":
                barrier.wait()
                raise ExpiredCredentialsError()
            return session

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: manager.run(upload), range(4)))
        self.assertEqual(results, ["new-session"] * 4)
        self.assertEqual(loader.call_count, 2)

    def test_failed_refresh_leaves_next_upload_free_to_recover(self):
        loader = Mock(side_effect=["old", TimeoutError(), "fresh"])
        manager = CredentialManager(loader)
        with self.assertRaises(TimeoutError):
            manager.run(Mock(side_effect=ExpiredCredentialsError()))
        self.assertEqual(loader.call_count, 2)
        self.assertEqual(manager.run(lambda session: session), "fresh")

    def test_second_expiration_propagates_and_invalidates_rejected_session(self):
        loader = Mock(side_effect=["old", "expired-again", "fresh"])
        manager = CredentialManager(loader)
        with self.assertRaises(ExpiredCredentialsError):
            manager.run(Mock(side_effect=ExpiredCredentialsError()))
        self.assertEqual(loader.call_count, 2)
        self.assertEqual(manager.run(lambda session: session), "fresh")

    def test_late_expiration_on_replay_preserves_newer_session(self):
        loader = Mock(side_effect=["old", "second", "fresh"])
        manager = CredentialManager(loader)

        def upload(session):
            if session == "second":
                # Another upload finishes refreshing before this replay fails.
                self.assertEqual(manager.get(rejected=session), "fresh")
            raise ExpiredCredentialsError()

        with self.assertRaises(ExpiredCredentialsError):
            manager.run(upload)
        self.assertEqual(manager.get(), "fresh")
        self.assertEqual(loader.call_count, 3)

    def test_other_errors_do_not_fetch_credentials_again(self):
        loader = Mock(return_value="session")
        manager = CredentialManager(loader)
        with self.assertRaises(ValueError):
            manager.run(Mock(side_effect=ValueError("synthetic")))
        loader.assert_called_once()

    def test_aws_wrapped_expiration_is_recognized_from_the_error_chain(self):
        error = RuntimeError("safe wrapper")
        cause = RuntimeError()
        cause.response = {"Error": {"Code": "ExpiredToken"}}
        error.__cause__ = cause
        loader = Mock(side_effect=["old", "new"])
        operation = Mock(side_effect=[error, "uploaded"])
        self.assertEqual(CredentialManager(loader).run(operation), "uploaded")
        self.assertEqual(loader.call_count, 2)
