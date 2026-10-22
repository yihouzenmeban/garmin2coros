from concurrent.futures import ThreadPoolExecutor
import threading
import unittest
from unittest.mock import Mock

from scripts.oss.credentials import CredentialManager


class ExpiredCredentialsError(RuntimeError):
    code = "SecurityTokenExpired"


class UploadCredentialsTest(unittest.TestCase):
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

    def test_failed_refresh_or_second_expiration_propagates_without_looping(self):
        loader = Mock(side_effect=["old-session", "new-session"])
        manager = CredentialManager(loader)
        with self.assertRaises(ExpiredCredentialsError):
            manager.run(Mock(side_effect=ExpiredCredentialsError()))
        self.assertEqual(loader.call_count, 2)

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
