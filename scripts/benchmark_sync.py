"""Offline wall-clock benchmark for sync.service.main, using temporary account state."""
import argparse
from collections import Counter
from contextlib import closing, redirect_stderr, redirect_stdout
import io
from pathlib import Path
import sqlite3
from statistics import median
import tempfile
from time import perf_counter
from unittest.mock import patch
import zipfile

from garmin.garmin_client import GarminClient
from sync import service
from sync.repository import SyncRepository
from utils.activity_scan import ScanState
from worker_config import CorosConfig, GarminConfig, StatePaths, SyncOptions, WorkerSettings


class OfflineBackend:
    def __init__(self, total: int):
        self.total = total
        self.pages = 0
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("activity.fit", bytes(range(256)) * 256)
        self.archive = buffer.getvalue()

    def authenticate(self):
        pass

    def list_activities(self, start, limit):
        self.pages += 1
        newest = self.total - start
        return [{"activityId": value} for value in range(newest, max(0, newest - limit), -1)]

    def prepare_downloads(self):
        pass

    def download_activity(self, activity_id):
        return self.archive

    def close(self):
        pass


class OfflineDestination:
    userId = "benchmark"
    bucket = "benchmark"

    def __init__(self):
        self.imports = []

    def login(self):
        pass

    def multipart_upload(self, file_path, object_name):
        return object_name

    def uploadActivity(self, object_key, checksum, filename, size, *, bucket):
        self.imports.append(filename)
        return True

    def close(self):
        pass


def measure(paths: StatePaths, history: int, new: int, *, full=False, fail=False, warm=False) -> float:
    settings = WorkerSettings(
        "benchmark", GarminConfig("personal_api", "COM"), CorosConfig("", ""),
        SyncOptions(full_scan=full), paths,
    )
    SyncRepository(paths.database).initialize()
    with closing(sqlite3.connect(paths.database)) as database, database:
        database.executemany(
            "INSERT INTO garmin_activity(activity_id,is_sync_coros) VALUES (?,1)",
            ((value,) for value in range(1, history + 1)),
        )
    ScanState(paths.state_dir / "garmin-scan.json").mark_complete()
    backend = OfflineBackend(history)
    client = GarminClient(backend=backend)
    destination = OfflineDestination()
    log = io.StringIO()
    with (
        patch.object(service, "create_garmin_client", return_value=client),
        patch.object(service, "CorosClient", return_value=destination),
        patch.object(service, "create_storage_client", return_value=destination,
                     side_effect=RuntimeError("offline") if fail else None),
        redirect_stdout(log), redirect_stderr(log),
    ):
        if warm:
            if service.main(settings=settings) != 0 or destination.imports:
                raise RuntimeError("Warm-up requires a successful sync without new activities.")
            backend.pages = 0
        backend.total += new
        start = perf_counter()
        code = service.main(settings=settings)
        elapsed = perf_counter() - start

    pages = (history + new) // 100 + 1
    if history and not full:
        pages = min(pages, (new + 99) // 100 + 2)
    with closing(sqlite3.connect(paths.database)) as database:
        states = dict(database.execute(
            "SELECT is_sync_coros, COUNT(*) FROM garmin_activity GROUP BY is_sync_coros"
        ))
    expected = {1: history} if history else {}
    if new:
        expected[2 if fail else 1] = new if fail else history + new
    imports = Counter() if fail else Counter(f"{value}.zip" for value in range(history + 1, history + new + 1))
    if (code != int(fail) or states != expected or backend.pages != pages
            or Counter(destination.imports) != imports or any(paths.fit_dir.iterdir())):
        raise RuntimeError(f"Unexpected result: {code=}, {states=}, {backend.pages=}\n{log.getvalue()}")
    return elapsed * 1000


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument("--history", type=int, default=100_000)
    args = parser.parse_args()
    if args.repeat < 1 or args.history < 1:
        parser.error("repeat and history must be positive")

    for label, options in (
        ("incremental", dict(history=1_000, new=0)),
        ("incremental", dict(history=args.history, new=0)),
        ("repeat-sync", dict(history=1_000, new=0, warm=True)),
        ("repeat-sync", dict(history=args.history, new=0, warm=True)),
        ("incremental", dict(history=args.history, new=1)),
        ("repeat-sync", dict(history=args.history, new=1, warm=True)),
        ("full", dict(history=args.history, new=0, full=True)),
        ("import", dict(history=0, new=100)),
        ("prepare-failure", dict(history=0, new=1_000, fail=True)),
    ):
        samples = []
        for _ in range(args.repeat):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                samples.append(measure(StatePaths(root, root / "fit"), **options))
        print(f"{label:16} history={options['history']:>7} new={options['new']:>4} "
              f"median={median(samples):8.2f} ms  range={min(samples):.2f}–{max(samples):.2f}", flush=True)


if __name__ == "__main__":
    main()
