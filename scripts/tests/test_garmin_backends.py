import unittest
from unittest.mock import Mock

from scripts.config import GarminConfig
from scripts.garmin.client import GarminClient, create_garmin_client


class GarminBackendTest(unittest.TestCase):
    def test_garth_requires_an_account_token_path_before_login(self):
        for path in (None, ""):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "token"):
                create_garmin_client(GarminConfig("garth", "CN"), token_path=path)

    def test_client_delegates_authentication_page_download_and_cleanup(self):
        backend = Mock()
        backend.list_activities.return_value = [{"activityId": 42}]
        backend.download_activity.return_value = b"synthetic-archive"
        client = GarminClient(backend=backend)
        client.ensure_login()
        self.assertEqual(client.get_activity_ids(full_scan=True, is_known_page=lambda _: False), [42])
        client.prepare_downloads()
        self.assertEqual(client.downloadFitActivity(42), b"synthetic-archive")
        client.close_downloads()
        backend.authenticate.assert_called_once_with()
        backend.list_activities.assert_called_once_with(0, 100)
        backend.prepare_downloads.assert_called_once_with()
        backend.download_activity.assert_called_once_with(42)
        backend.close.assert_called_once_with()

    def test_malformed_activity_ids_are_rejected_before_saving_progress(self):
        for value in (True, "42", 0, -1, None):
            backend = Mock()
            backend.list_activities.return_value = [{"activityId": value}]
            with self.subTest(value=value), self.assertRaises(ValueError):
                GarminClient(backend=backend).get_activity_ids(full_scan=True, is_known_page=lambda _: False)
