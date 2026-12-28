from concurrent.futures import ThreadPoolExecutor
import io
import threading
import unittest
import zipfile
from unittest.mock import Mock

import requests

from scripts.garmin.client import GarminApiError
from scripts.garmin.com.personal_api import PersonalApiBackend
from scripts.utils.sync_errors import GarminAuthenticationError


def response(status=200, text="", data=None, content=b""):
    value = Mock(status_code=status, text=text, content=content, headers={})
    value.json.return_value = data
    return value


class PersonalApiTest(unittest.TestCase):
    def backend(self, responses):
        session = Mock()
        session.request.side_effect = responses
        backend = PersonalApiBackend("synthetic-api-key", session_factory=lambda: session,
                                     sleep=Mock(), clock=Mock(return_value=100))
        self.addCleanup(backend.close)
        return backend, session

    def test_plain_text_token_and_paginated_activities_use_explicit_authorization(self):
        backend, session = self.backend([response(text="synthetic-token\n"),
                                         response(data=[{"activityId": 42}])])
        backend.authenticate()
        self.assertEqual(backend.list_activities(10, 1), [{"activityId": 42}])
        token_call, page_call = session.request.call_args_list
        self.assertEqual(token_call.args[0], "POST")
        self.assertEqual(token_call.kwargs["headers"]["Authorization"], "ApiKey synthetic-api-key")
        self.assertEqual(page_call.kwargs["headers"]["Authorization"], "Bearer synthetic-token")
        self.assertEqual(page_call.kwargs["params"], {"start": 10, "limit": 1})
        for request in session.request.call_args_list:
            self.assertEqual(request.kwargs["timeout"], (10, 30))
            self.assertFalse(request.kwargs["allow_redirects"])

    def test_original_download_returns_a_valid_archive(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("activity.fit", b"synthetic-fit")
        content = buffer.getvalue()
        backend, session = self.backend([response(text="synthetic-token"), response(content=content)])
        backend.prepare_downloads()
        self.assertEqual(backend.download_activity(42), content)
        self.assertTrue(session.request.call_args.args[1].endswith("/download-service/files/activity/42"))

    def test_invalid_archive_and_invalid_activity_list_fail(self):
        for result, action in [(response(content=b"not-a-zip"), lambda b: b.download_activity(42)),
                               (response(data={"unexpected": []}), lambda b: b.list_activities(0, 1))]:
            backend, _ = self.backend([response(text="synthetic-token"), result])
            with self.subTest(action=action), self.assertRaises((ValueError, GarminApiError)):
                action(backend)

    def test_expired_token_refreshes_once_and_replays_read(self):
        backend, session = self.backend([response(text="old-token"), response(401),
                                         response(text="new-token"), response(data=[])])
        self.assertEqual(backend.list_activities(0, 1), [])
        self.assertEqual(session.request.call_count, 4)
        self.assertEqual(session.request.call_args.kwargs["headers"]["Authorization"], "Bearer new-token")

    def test_second_401_and_403_do_not_loop(self):
        for responses, count in [([response(text="old"), response(401), response(text="new"), response(401)], 4),
                                 ([response(text="old"), response(403)], 2)]:
            backend, session = self.backend(responses)
            with self.subTest(count=count), self.assertRaises(GarminAuthenticationError):
                backend.list_activities(0, 1)
            self.assertEqual(session.request.call_count, count)

    def test_token_errors_are_distinguished_from_missing_activities_and_hide_bodies(self):
        for status in (400, 401, 403, 404):
            backend, session = self.backend([response(status, text="synthetic-private-body")])
            with self.subTest(status=status), self.assertRaises(GarminAuthenticationError) as raised:
                backend.authenticate()
            self.assertNotIn("synthetic-private-body", str(raised.exception))
            self.assertEqual(session.request.call_count, 1)
        backend, _ = self.backend([response(text="token"), response(404)])
        with self.assertRaises(GarminApiError) as raised:
            backend.download_activity(42)
        self.assertNotIsInstance(raised.exception, GarminAuthenticationError)

    def test_retry_is_bounded_and_retry_after_is_capped(self):
        limited = response(429)
        limited.headers = {"Retry-After": "999999"}
        backend, session = self.backend([limited, response(503), response(text="token")])
        backend.authenticate()
        self.assertEqual(session.request.call_count, 3)
        self.assertLessEqual(max(call.args[0] for call in backend.sleep.call_args_list), 30)
        backend, session = self.backend([response(503)] * 3)
        with self.assertRaises(GarminApiError):
            backend.authenticate()
        self.assertEqual(session.request.call_count, 3)

    def test_network_errors_are_safe_and_certificate_failures_are_not_retried(self):
        for error, count in [(requests.Timeout("synthetic-private-value"), 3),
                             (requests.exceptions.SSLError("CERTIFICATE_VERIFY_FAILED synthetic-private-value"), 1)]:
            backend, session = self.backend(error)
            with self.subTest(count=count), self.assertRaises(GarminApiError) as raised:
                backend.authenticate()
            self.assertNotIn("synthetic-private-value", str(raised.exception))
            self.assertEqual(session.request.call_count, count)

    def test_empty_or_html_token_is_rejected(self):
        for value in ("", "  ", "<html>synthetic-private-value</html>", "a\nb"):
            backend, _ = self.backend([response(text=value)])
            with self.subTest(value=value), self.assertRaises(GarminApiError):
                backend.authenticate()

    def test_concurrent_401_refreshes_once_with_independent_sessions(self):
        barrier = threading.Barrier(2, timeout=3)
        calls = []
        sessions = []
        lock = threading.Lock()

        def send(method, url, **kwargs):
            if method == "POST":
                with lock:
                    calls.append("token")
                    return response(text="old-token" if len(calls) == 1 else "new-token")
            if kwargs["headers"]["Authorization"] == "Bearer old-token":
                barrier.wait()
                return response(401)
            return response(data=[])

        def make_session():
            session = Mock()
            session.request.side_effect = send
            sessions.append(session)
            return session

        backend = PersonalApiBackend("synthetic-key", session_factory=make_session)
        self.addCleanup(backend.close)
        backend.authenticate()
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(lambda _: backend.list_activities(0, 1), range(2))), [[], []])
        self.assertEqual(calls, ["token", "token"])
        self.assertEqual(len(sessions), 3)
        backend.close()
        for session in sessions:
            session.close.assert_called_once_with()

    def test_long_running_sync_renews_token_before_expiry(self):
        backend, session = self.backend([response(text="old"), response(text="new"), response(data=[])])
        backend.authenticate()
        backend.clock.return_value = 100 + 86400
        self.assertEqual(backend.list_activities(0, 1), [])
        self.assertEqual(session.request.call_count, 3)
