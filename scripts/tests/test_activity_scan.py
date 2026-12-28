from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from scripts.garmin.client import GarminClient
from scripts.sync.service import ScanState


class ActivityScanTest(unittest.TestCase):
    def garmin(self, pages, newest=0):
        client = GarminClient.__new__(GarminClient)
        client.newestNum = newest
        client.getActivities = Mock(side_effect=pages)
        return client

    def test_incremental_scan_stops_after_two_known_pages(self):
        known = set(range(1, 201))
        pages = [[{"activityId": i + 1} for i in range(100)], [{"activityId": i + 1} for i in range(100, 200)]]
        client = self.garmin(pages)
        self.assertEqual(len(client.get_activity_ids(full_scan=False, is_known_page=known.issuperset)), 200)
        self.assertEqual(client.getActivities.call_count, 2)

    def test_incremental_lookup_checks_whole_pages_and_resets_on_new_ids(self):
        pages = [[{"activityId": value}] * 100 for value in (1, 2, 3, 4)]
        client = self.garmin(pages)
        lookup = Mock(side_effect=[True, False, True, True])
        activities = client.get_activity_ids(full_scan=False, is_known_page=lookup)
        self.assertEqual(len(activities), 400)
        self.assertEqual([call.args[0] for call in lookup.call_args_list],
                         [[value] * 100 for value in (1, 2, 3, 4)])

    def test_full_scan_reads_past_known_pages_without_lookup(self):
        pages = [[{"activityId": value}] * 100 for value in (1, 2)]
        client = self.garmin(pages + [[{"activityId": 3}]])
        lookup = Mock(return_value=True)
        activities = client.get_activity_ids(full_scan=True, is_known_page=lookup)
        self.assertEqual(activities[-1], 3)
        lookup.assert_not_called()

    def test_new_activity_resets_known_page_boundary(self):
        known = set(range(1, 401))
        pages = [[{"activityId": i + 1} for i in range(100)],
                 [{"activityId": 999}] + [{"activityId": i + 1} for i in range(101, 200)],
                 [{"activityId": i + 1} for i in range(200, 300)],
                 [{"activityId": i + 1} for i in range(300, 400)]]
        client = self.garmin(pages)
        result = client.get_activity_ids(full_scan=False, is_known_page=known.issuperset)
        self.assertIn(999, result)
        self.assertEqual(client.getActivities.call_count, 4)

    def test_full_scan_finds_older_imports_beyond_incremental_window(self):
        pages = [[{"activityId": i + 1} for i in range(100)],
                 [{"activityId": i + 1} for i in range(100, 200)], [{"activityId": 999}]]
        client = self.garmin(pages, newest=6)
        result = client.get_activity_ids(full_scan=True, is_known_page=set(range(200)).issuperset)
        self.assertEqual(result[-1], 999)
        self.assertEqual(client.getActivities.call_count, 3)

    def test_newest_limit_is_honored_without_overfetching(self):
        client = self.garmin([[{"activityId": i + 1} for i in range(6)]], newest=6)
        self.assertEqual(len(client.get_activity_ids(full_scan=False, is_known_page=set().issuperset)), 6)
        client.getActivities.assert_called_once_with(start=0, limit=6)

    def test_full_scan_runs_initially_then_every_seven_days_and_on_request(self):
        with tempfile.TemporaryDirectory() as directory:
            state = ScanState(Path(directory) / "scan.json", clock=Mock(return_value=1000))
            self.assertTrue(state.should_full_scan({11}))
            state.mark_complete()
            self.assertFalse(state.should_full_scan({11}))
            self.assertTrue(state.should_full_scan(set()))
            self.assertTrue(state.should_full_scan({11}, requested=True))
            state.clock.return_value = 1000 + 7 * 86400
            self.assertTrue(state.should_full_scan({11}))
            self.assertEqual(state.path.stat().st_mode & 0o777, 0o600)

    def test_corrupt_scan_marker_requests_safe_full_scan(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "scan.json"
            path.write_text("invalid")
            self.assertTrue(ScanState(path).should_full_scan({11}))
