from contextlib import AbstractContextManager, contextmanager
from enum import IntEnum
from itertools import islice
from pathlib import Path
import sqlite3
import time
from collections.abc import Callable, Iterable, Iterator


class SyncStatus(IntEnum):
    PENDING = 0
    SYNCED = 1
    FAILED = 2


def _id_batches(activity_ids: Iterable[int]) -> Iterator[tuple[int, ...]]:
    # Stay below SQLite's older 999-parameter limit and preserve discovery order.
    values = iter(activity_ids)
    while batch := tuple(dict.fromkeys(islice(values, 500))):
        yield batch


def _batch_known(connection: sqlite3.Connection, batch: tuple[int, ...]) -> bool:
    # Probe the unique index in discovery order and stop at the first missing ID.
    values = ",".join(["(?)"] * len(batch))
    missing = connection.execute(
        f"""WITH batch(activity_id) AS (VALUES {values})
            SELECT 1 FROM batch LEFT JOIN garmin_activity AS a USING (activity_id)
            WHERE a.activity_id IS NULL LIMIT 1""",
        batch,
    ).fetchone()
    return missing is None


def _ensure_activity_index(connection: sqlite3.Connection) -> None:
    # A reused index name alone does not guarantee one row per activity.
    indexes = connection.execute("PRAGMA index_list(garmin_activity)").fetchall()
    for _, name, unique, _, partial in indexes:
        if name.lower() != "garmin_activity_unique_id":
            continue
        columns = [row[2] for row in connection.execute("PRAGMA index_info(garmin_activity_unique_id)")]
        if unique and not partial and columns == ["activity_id"]:
            return
        connection.execute("DROP INDEX garmin_activity_unique_id")
        break

    unique_index = "CREATE UNIQUE INDEX garmin_activity_unique_id ON garmin_activity(activity_id)"
    try:
        connection.execute(unique_index)
    except sqlite3.IntegrityError:
        duplicates = connection.execute('''SELECT activity_id, MIN(id),
            MAX(is_sync_coros = 1), MAX(is_sync_coros = 2)
            FROM garmin_activity GROUP BY activity_id HAVING COUNT(*) > 1''').fetchall()
        if len(duplicates) > 1:
            # Avoid scanning the table for every delete. Initialization drops this legacy index.
            connection.execute("CREATE INDEX IF NOT EXISTS garmin_activity_activity_id ON garmin_activity(activity_id)")
        for activity_id, retained_id, synced, failed in duplicates:
            status = SyncStatus.SYNCED if synced else SyncStatus.FAILED if failed else SyncStatus.PENDING
            connection.execute("UPDATE garmin_activity SET is_sync_coros=? WHERE id=?", (status, retained_id))
            connection.execute("DELETE FROM garmin_activity WHERE activity_id=? AND id<>?", (activity_id, retained_id))
        connection.execute(unique_index)


class SyncRepository:
    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.clock = clock
        self._initialized = False
        self._session: sqlite3.Connection | None = None

    def close(self) -> None:
        if self._session is not None:
            self._session.close()
            self._session = None
            self._initialized = False

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        connection = self._session or sqlite3.connect(self.path)
        try:
            with connection:
                yield connection
        finally:
            if self._session is None:
                connection.close()
            elif connection.in_transaction:
                # A failed rollback can leave the writer lock and uncommitted changes behind.
                self.close()

    def _connection(self) -> AbstractContextManager[sqlite3.Connection]:
        if not self._initialized:
            self.initialize()
        return self._transaction()

    def initialize(self, *, keep_open: bool = False) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialized = False
        if keep_open and self._session is None:
            self._session = sqlite3.connect(self.path)
        with self._transaction() as connection:
            # Include schema changes in the same transaction as any data repairs.
            connection.execute("BEGIN")
            connection.execute('''CREATE TABLE IF NOT EXISTS garmin_activity (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                activity_id INTEGER NOT NULL,
                is_sync_coros INTEGER NOT NULL DEFAULT 0,
                create_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                update_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                retry_count INTEGER NOT NULL DEFAULT 0,
                next_retry_at REAL NOT NULL DEFAULT 0)''')
            columns = {row[1] for row in connection.execute("PRAGMA table_info(garmin_activity)")}
            for name, definition in (("retry_count", "INTEGER NOT NULL DEFAULT 0"),
                                     ("next_retry_at", "REAL NOT NULL DEFAULT 0")):
                if name not in columns:
                    connection.execute(f"ALTER TABLE garmin_activity ADD COLUMN {name} {definition}")
            _ensure_activity_index(connection)
            connection.execute("DROP INDEX IF EXISTS garmin_activity_activity_id")
            connection.execute("CREATE INDEX IF NOT EXISTS garmin_activity_queue ON garmin_activity(is_sync_coros,next_retry_at,id)")
            connection.execute("""CREATE INDEX IF NOT EXISTS garmin_activity_pending_queue
                                  ON garmin_activity(is_sync_coros,id) WHERE is_sync_coros=0""")
        self._initialized = True

    def save_activities(self, activity_ids: Iterable[int]) -> None:
        with self._connection() as connection:
            for batch in _id_batches(activity_ids):
                # Even ignored inserts advance sqlite_sequence and require a disk commit.
                if _batch_known(connection, batch):
                    continue
                values = ",".join("(?)" for _ in batch)
                connection.execute(f"INSERT OR IGNORE INTO garmin_activity(activity_id) VALUES {values}", batch)

    def known_ids(self, activity_ids: Iterable[int] | None = None) -> set[int]:
        with self._connection() as connection:
            if activity_ids is None:
                return {row[0] for row in connection.execute("SELECT activity_id FROM garmin_activity")}
            known: set[int] = set()
            for batch in _id_batches(activity_ids):
                placeholders = ",".join("?" for _ in batch)
                rows = connection.execute(
                    f"SELECT activity_id FROM garmin_activity WHERE activity_id IN ({placeholders})", batch
                )
                known.update(row[0] for row in rows)
            return known

    def has_activities(self) -> bool:
        with self._connection() as connection:
            return connection.execute("SELECT 1 FROM garmin_activity LIMIT 1").fetchone() is not None

    def contains_all(self, activity_ids: list[int]) -> bool:
        with self._connection() as connection:
            return all(_batch_known(connection, batch) for batch in _id_batches(activity_ids))

    def pending_ids(self, limit: int = 1000) -> list[int]:
        if limit < 1:
            raise ValueError("Batch size must be positive.")
        with self._connection() as connection:
            fresh = connection.execute("SELECT id,activity_id FROM garmin_activity WHERE is_sync_coros=0 ORDER BY id LIMIT ?", (limit,)).fetchall()
            retries = connection.execute("SELECT id,activity_id FROM garmin_activity WHERE is_sync_coros=2 AND next_retry_at<=? ORDER BY next_retry_at,id LIMIT ?", (self.clock(), limit)).fetchall()
        # Reserve capacity for both queues; unused quota goes to the other queue.
        retry_count = min(len(retries), max(limit // 2, limit - len(fresh)))
        selected = fresh[:limit - retry_count] + retries[:retry_count]
        return [activity_id for _, activity_id in sorted(selected)]

    def mark_synced(self, activity_id: int) -> None:
        self.mark_synced_many((activity_id,))

    def mark_synced_many(self, activity_ids: Iterable[int]) -> None:
        with self._connection() as connection:
            now = self.clock()
            connection.executemany(
                """UPDATE garmin_activity
                   SET is_sync_coros=1, retry_count=0, next_retry_at=0,
                       update_time=datetime(?, 'unixepoch')
                   WHERE activity_id=?""",
                ((now, activity_id) for activity_id in activity_ids),
            )

    def queue_size(self) -> int:
        with self._connection() as connection:
            return connection.execute("SELECT COUNT(*) FROM garmin_activity WHERE is_sync_coros IN (0,2)").fetchone()[0]

    def mark_failed(self, activity_id: int, *, immediate: bool = False) -> None:
        self.mark_failed_many((activity_id,), immediate=immediate)

    def mark_failed_many(self, activity_ids: Iterable[int], *, immediate: bool = False) -> None:
        with self._connection() as connection:
            now = self.clock()
            # SQLite evaluates the delay using the previous count. Double from 60s up to one day.
            connection.executemany(
                """UPDATE garmin_activity
                   SET is_sync_coros=2, retry_count=retry_count+1,
                       next_retry_at=? + CASE
                           WHEN retry_count=0 OR ? THEN 0
                           ELSE MIN(86400, 60 * (1 << MIN(retry_count-1, 11)))
                       END,
                       update_time=datetime(?, 'unixepoch')
                   WHERE activity_id=?""",
                ((now, immediate, now, activity_id) for activity_id in activity_ids),
            )
