from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from scripts.sync.repository import SyncRepository


class SyncRepositoryTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "sync.db"
        self.now = 1000.0
        self.repository = SyncRepository(self.path, clock=lambda: self.now)
        self.repository.initialize()

    def test_new_tasks_and_failed_tasks_share_the_batch(self):
        self.repository.save_activities(range(1, 2002))
        for activity_id in range(1, 1001):
            self.repository.mark_failed(activity_id)
        pending = self.repository.pending_ids()
        self.assertEqual(len(pending), 1000)
        self.assertEqual(sum(value <= 1000 for value in pending), 500)
        self.assertEqual(sum(value > 1000 for value in pending), 500)

    def test_repeated_failures_back_off_and_other_tasks_continue(self):
        self.repository.save_activities([1, 2])
        self.repository.mark_failed(1)
        self.assertIn(1, self.repository.pending_ids())
        self.repository.mark_failed(1)
        self.assertEqual(self.repository.pending_ids(), [2])
        self.now += 60
        self.assertEqual(self.repository.pending_ids(), [1, 2])
        self.repository.mark_synced(1)
        self.assertEqual(self.repository.pending_ids(), [2])

    def test_authentication_recovery_can_retry_without_waiting_for_backoff(self):
        self.repository.save_activities([11])
        self.repository.mark_failed(11)
        self.repository.mark_failed(11)
        self.assertEqual(self.repository.pending_ids(), [])
        self.repository.mark_failed(11, immediate=True)
        self.assertEqual(self.repository.pending_ids(), [11])
        self.assertEqual(self.repository.queue_size(), 1)
        self.repository.mark_synced(11)
        self.assertEqual(self.repository.queue_size(), 0)

    def test_migration_deduplicates_preserves_success_and_is_idempotent(self):
        old_path = self.path.with_name("legacy.db")
        with closing(sqlite3.connect(old_path)) as connection, connection:
            connection.execute("CREATE TABLE garmin_activity (id INTEGER PRIMARY KEY, activity_id INTEGER NOT NULL, is_sync_coros INTEGER DEFAULT 0, create_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP, update_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
            connection.executemany("INSERT INTO garmin_activity(activity_id,is_sync_coros) VALUES (?,?)", [(11, 2), (11, 1), (22, 0), (22, 2)])
        repository = SyncRepository(old_path)
        repository.initialize()
        repository.initialize()
        repository.save_activities([11, 22, 33, 33])
        self.assertEqual(repository.pending_ids(), [22, 33])
        with closing(sqlite3.connect(old_path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM garmin_activity").fetchone()[0], 3)
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("INSERT INTO garmin_activity(activity_id) VALUES (11)")

    def test_status_updates_record_time_and_retry_metadata(self):
        self.repository.save_activities([11])
        self.repository.mark_failed(11)
        with closing(sqlite3.connect(self.path)) as connection:
            status, count, updated = connection.execute("SELECT is_sync_coros,retry_count,update_time FROM garmin_activity").fetchone()
        self.assertEqual((status, count), (2, 1))
        self.assertEqual(updated, "1970-01-01 00:16:40")
