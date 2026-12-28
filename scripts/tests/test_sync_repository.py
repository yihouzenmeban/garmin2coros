from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from scripts.sync.repository import SyncRepository


class SyncRepositoryTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "sync.db"
        self.now = 1000.0
        self.repository = SyncRepository(self.path, clock=lambda: self.now)
        self.repository.initialize()

    def limit_database_work(self, steps=5000):
        connect = sqlite3.connect

        def limited_connection(path):
            connection = connect(path)
            # Schema checks and a few indexed lookups fit comfortably within this budget.
            connection.set_progress_handler(lambda: 1, steps)
            return connection

        return patch.object(sqlite3, "connect", limited_connection)

    def test_initialized_database_reopens_with_bounded_work(self):
        self.repository.save_activities(range(1, 2001))
        with self.limit_database_work():
            repository = SyncRepository(self.path)
            repository.initialize()
            self.assertTrue(repository.has_activities())
            self.assertEqual(repository.known_ids([1, 2000, 1]), {1, 2000})
            self.assertEqual(repository.known_ids([1, 2001, 1]), {1})

    def test_known_page_includes_pending_failed_and_synced_records(self):
        self.assertFalse(self.repository.has_activities())
        self.repository.save_activities([11, 22, 33])
        self.repository.mark_failed(22)
        self.repository.mark_synced(33)
        self.assertEqual(self.repository.known_ids([11, 22, 33, 44]), {11, 22, 33})

    def test_batch_check_stops_at_the_first_missing_id(self):
        known = list(range(1, 500))
        self.repository.save_activities(known)
        with closing(sqlite3.connect(self.path)) as connection:
            # Limit just the lookup. The following INSERT processes the whole batch.
            def before_statement(sql):
                if sql.startswith("INSERT"):
                    connection.set_progress_handler(None, 0)

            connection.set_trace_callback(before_statement)
            connection.set_progress_handler(lambda: 1, 2500)
            with patch.object(sqlite3, "connect", return_value=connection):
                self.repository.save_activities([500, *known])
        self.repository.save_activities([*known, 501])
        self.assertEqual(self.repository.known_ids(), set(range(1, 502)))

    def test_replaying_known_history_does_not_write_or_advance_sequence(self):
        self.repository.save_activities(range(1, 1251))
        with closing(sqlite3.connect(self.path)) as connection:
            before = connection.execute("PRAGMA data_version").fetchone()
            self.repository.save_activities([*range(1250, 0, -1), 1, 1])
            self.assertEqual(connection.execute("PRAGMA data_version").fetchone(), before)
            self.assertEqual(connection.execute(
                "SELECT seq FROM sqlite_sequence WHERE name='garmin_activity'"
            ).fetchone(), (1250,))

    def test_large_iterable_preserves_insertion_order_and_rolls_back_on_error(self):
        def broken_scan():
            yield from range(1, 1201)
            raise ValueError("partial scan")

        with self.assertRaisesRegex(ValueError, "partial scan"):
            self.repository.save_activities(broken_scan())
        self.assertFalse(self.repository.has_activities())
        ids = [*range(1200, 0, -1), 1200, 1300, 1]
        self.repository.save_activities(iter(ids))
        self.assertEqual(self.repository.pending_ids(1500), list(dict.fromkeys(ids)))
        self.assertTrue(set(ids).issubset(self.repository.known_ids(ids)))

    def test_new_tasks_and_failed_tasks_share_the_batch(self):
        self.repository.save_activities(range(1, 2002))
        for activity_id in range(1, 1001):
            self.repository.mark_failed(activity_id)
        pending = self.repository.pending_ids()
        self.assertEqual(len(pending), 1000)
        self.assertEqual(sum(value <= 1000 for value in pending), 500)
        self.assertEqual(sum(value > 1000 for value in pending), 500)

    def test_small_pending_batch_reads_only_the_front_of_a_large_queue(self):
        self.repository.save_activities(range(5000, 0, -1))
        with self.limit_database_work():
            self.assertEqual(self.repository.pending_ids(10), list(range(5000, 4990, -1)))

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

    def test_batch_failure_applies_each_records_backoff_including_cap(self):
        self.repository.save_activities([1, 2, 3, 4])
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.executemany("UPDATE garmin_activity SET retry_count=? WHERE activity_id=?",
                                   [(1, 2), (2, 3), (40, 4)])
        self.repository.mark_failed_many([1, 2, 3, 4, 999])
        with closing(sqlite3.connect(self.path)) as connection:
            rows = connection.execute(
                "SELECT retry_count,next_retry_at FROM garmin_activity WHERE is_sync_coros=2 ORDER BY id"
            ).fetchall()
        self.assertEqual(rows, [(1, 1000), (2, 1060), (3, 1120), (41, 87400)])

    def test_failed_commit_and_rollback_release_writer_lock_before_next_update(self):
        def reject_transaction_end(action, argument, *_):
            if action == sqlite3.SQLITE_TRANSACTION and argument in ("COMMIT", "ROLLBACK"):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.repository.save_activities([11, 22])
        self.addCleanup(self.repository.close)
        with closing(sqlite3.connect(self.path)) as session:
            with patch.object(sqlite3, "connect", return_value=session):
                self.repository.initialize(keep_open=True)
            session.set_authorizer(reject_transaction_end)
            with self.assertRaises(sqlite3.DatabaseError):
                self.repository.mark_synced(11)
            with closing(sqlite3.connect(self.path, timeout=0)) as observer, observer:
                observer.execute("BEGIN IMMEDIATE")
                self.assertEqual(observer.execute(
                    "SELECT is_sync_coros FROM garmin_activity WHERE activity_id=11"
                ).fetchone(), (0,))
            self.repository.mark_failed(11)
            self.repository.mark_synced(22)
            self.assertEqual(self.repository.pending_ids(), [11])

    def test_failed_batch_rolls_back_retry_counts(self):
        self.repository.save_activities([1, 2, 3])
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("""CREATE TRIGGER reject_update BEFORE UPDATE ON garmin_activity
                WHEN OLD.activity_id=2 BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END""")
            with self.assertRaises(sqlite3.IntegrityError):
                self.repository.mark_failed_many([1, 2, 3])
            self.assertEqual(connection.execute(
                "SELECT is_sync_coros,retry_count FROM garmin_activity ORDER BY id"
            ).fetchall(), [(0, 0)] * 3)

    def test_migration_repairs_misdefined_activity_index_before_counting_known_ids(self):
        for kind, definition in (
            ("INDEX", "(activity_id)"),
            ("UNIQUE INDEX", "(activity_id) WHERE is_sync_coros=1"),
            ("UNIQUE INDEX", "(activity_id, is_sync_coros)"),
        ):
            with self.subTest(definition=definition):
                with closing(sqlite3.connect(self.path)) as connection, connection:
                    connection.execute("DELETE FROM garmin_activity")
                    connection.execute("DROP INDEX garmin_activity_unique_id")
                    connection.execute(f"CREATE {kind} garmin_activity_unique_id ON garmin_activity{definition}")
                    connection.executemany(
                        "INSERT INTO garmin_activity(activity_id,is_sync_coros) VALUES (?,?)",
                        [(11, 0), (11, 1)],
                    )
                self.repository.initialize()
                self.assertEqual(self.repository.known_ids([11, 22]), {11})
                self.repository.save_activities([11, 22])
                self.assertEqual(self.repository.pending_ids(), [22])
                with closing(sqlite3.connect(self.path)) as connection:
                    with self.assertRaises(sqlite3.IntegrityError):
                        connection.execute("INSERT INTO garmin_activity(activity_id) VALUES (11)")

    def test_failed_migration_preserves_existing_index_and_rows(self):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("DROP INDEX garmin_activity_unique_id")
            connection.execute("CREATE INDEX garmin_activity_unique_id ON garmin_activity(activity_id)")
            connection.executemany("INSERT INTO garmin_activity(activity_id) VALUES (?)", [(11,), (11,)])
            connection.execute("""CREATE TRIGGER reject_delete BEFORE DELETE ON garmin_activity
                BEGIN SELECT RAISE(ABORT, 'interrupted migration'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "interrupted migration"):
            self.repository.initialize()
        with closing(sqlite3.connect(self.path)) as connection:
            indexes = {row[1]: row[2] for row in connection.execute("PRAGMA index_list(garmin_activity)")}
            self.assertEqual(indexes["garmin_activity_unique_id"], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM garmin_activity").fetchone(), (2,))

    def test_large_unindexed_migration_avoids_repeated_table_scans(self):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("DROP INDEX garmin_activity_unique_id")
            connection.executemany(
                "INSERT INTO garmin_activity(activity_id,is_sync_coros) VALUES (?,?)",
                ((i, status) for i in range(1, 1001) for status in (0, 1)),
            )

        steps = 0

        def over_budget():
            nonlocal steps
            steps += 1000
            return steps > 500_000

        with closing(sqlite3.connect(self.path)) as connection, \
             patch.object(sqlite3, "connect", return_value=connection):
            connection.set_progress_handler(over_budget, 1000)
            self.repository.initialize()

        self.assertEqual(self.repository.known_ids(), set(range(1, 1001)))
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
