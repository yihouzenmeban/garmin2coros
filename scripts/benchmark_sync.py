"""Offline wall-clock benchmark for sync.service.main, using temporary account state."""
import argparse
from collections import Counter
from contextlib import closing, redirect_stderr, redirect_stdout
import io
from pathlib import Path
import sqlite3
from statistics import median
import tempfile
import threading
from time import perf_counter, sleep
from types import SimpleNamespace
from unittest.mock import patch
import zipfile

from scripts.config import CorosConfig, GarminConfig, StatePaths, SyncOptions, WorkerSettings
from scripts.garmin.client import GarminBackend, GarminClient
from scripts.garmin.com.personal_api import ACTIVITIES_PATH, DOWNLOAD_PATH, TOKEN_PATH, PersonalApiBackend
from scripts.sync import service
from scripts.sync.repository import SyncRepository
from scripts.sync.service import ScanState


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


class NetworkBatch(OfflineDestination):
    """One empty-database run with a shared simulated server and real Personal API retries."""
    count = 32
    delay_ms = 10
    retry_seconds = 1

    def __init__(self, workers: int, downloads: int, *, gap_ms: int = 0, throttle: bool = False):
        super().__init__()
        self.options = SyncOptions(workers, downloads)
        self.source = OfflineBackend(0)
        self.gap_ms = gap_ms
        self.rejected = {32, 24, 16, 8} if throttle else set()
        self.gate = threading.Lock()
        self.next_start = 0.0
        self.lock = threading.Lock()
        self.attempts: Counter[int] = Counter()
        self.uploads: Counter[str] = Counter()
        self.active_downloads = self.peak_downloads = self.peak_transfers = 0

    def admit_download(self) -> None:
        with self.gate:
            remaining = self.next_start - perf_counter()
            if remaining > 0:
                sleep(remaining)
            self.next_start = perf_counter() + self.gap_ms / 1000

    def request(self, method, url, **kwargs):
        response = SimpleNamespace(status_code=200, close=lambda: None)
        if method == "POST" and url.endswith(TOKEN_PATH):
            response.text = "benchmark"
        elif method == "GET" and url.endswith(ACTIVITIES_PATH):
            response.json = lambda: self.source.list_activities(**kwargs["params"])
        elif method == "GET" and url.rsplit("/", 1)[0].endswith(DOWNLOAD_PATH):
            activity_id = int(url.rsplit("/", 1)[1])
            with self.lock:
                self.attempts[activity_id] += 1
                self.active_downloads += 1
                self.peak_downloads = max(self.peak_downloads, self.active_downloads)
                self.peak_transfers = max(self.peak_transfers, len(self.attempts) - len(self.imports))
                reject = activity_id in self.rejected and self.attempts[activity_id] == 1
            if self.gap_ms:
                self.admit_download()
            sleep(self.delay_ms / 1000)
            with self.lock:
                self.active_downloads -= 1
            if reject:
                response.status_code = 429
                response.headers = {"Retry-After": str(self.retry_seconds)}
            else:
                response.content = self.source.archive
            return response
        else:
            raise ValueError("Unexpected offline request")
        sleep(self.delay_ms / 1000)
        return response

    def login(self):
        sleep(self.delay_ms / 1000)

    def multipart_upload(self, file_path, object_name):
        sleep(self.delay_ms / 1000)
        with self.lock:
            self.uploads[Path(file_path).name] += 1
        return object_name

    def uploadActivity(self, object_key, checksum, filename, size, *, bucket):
        sleep(self.delay_ms / 1000)
        with self.lock:
            return super().uploadActivity(object_key, checksum, filename, size, bucket=bucket)

    def minimum_ms(self) -> float:
        # Authentication, one list page and login are serial. Backoff occupies both slots.
        workers = self.options.upload_workers
        downloads = min(workers, self.options.download_workers)
        attempts = self.count + len(self.rejected)
        delay = self.delay_ms
        download_work = attempts * delay + len(self.rejected) * self.retry_seconds * 1000
        return 3 * delay + max(
            (download_work + 2 * self.count * delay) / workers,
            download_work / downloads + 2 * delay,
            (attempts - 1) * self.gap_ms + 3 * delay,
        )

    def measure(self, paths: StatePaths) -> float:
        backend = PersonalApiBackend(
            "benchmark", session_factory=lambda: SimpleNamespace(request=self.request, close=lambda: None),
            sleep=sleep,
        )
        elapsed = _measure(paths, self.source, self.count, backend, self, self.options)
        expected = Counter(range(1, self.count + 1))
        expected.update(self.rejected)
        if (self.attempts != expected or self.uploads != Counter(self.imports)
                or self.peak_transfers > self.options.upload_workers
                or self.peak_downloads > self.options.download_workers):
            raise RuntimeError("Unexpected network attempts, uploads or concurrency")
        return elapsed


def measure(paths: StatePaths, history: int, new: int, *, full=False, fail=False, warm=False) -> float:
    source = OfflineBackend(history)
    return _measure(paths, source, new, source, OfflineDestination(), SyncOptions(full_scan=full),
                    fail=fail, warm=warm)


def _measure(paths: StatePaths, source: OfflineBackend, new: int, backend: GarminBackend,
             destination: OfflineDestination, options: SyncOptions, *, fail=False, warm=False) -> float:
    history = source.total
    settings = WorkerSettings(
        "benchmark", GarminConfig("personal_api", "COM"), CorosConfig("", ""),
        options, paths,
    )
    SyncRepository(paths.database).initialize()
    with closing(sqlite3.connect(paths.database)) as database, database:
        database.executemany(
            "INSERT INTO garmin_activity(activity_id,is_sync_coros) VALUES (?,1)",
            ((value,) for value in range(1, history + 1)),
        )
    ScanState(paths.state_dir / "garmin-scan.json").mark_complete()
    client = GarminClient(backend=backend)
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
            source.pages = 0
        source.total += new
        start = perf_counter()
        code = service.main(settings=settings)
        elapsed = perf_counter() - start

    pages = (history + new) // 100 + 1
    if history and not options.full_scan:
        pages = min(pages, (new + 99) // 100 + 2)
    with closing(sqlite3.connect(paths.database)) as database:
        states = dict(database.execute(
            "SELECT is_sync_coros, COUNT(*) FROM garmin_activity GROUP BY is_sync_coros"
        ))
    expected = {1: history} if history else {}
    if new:
        expected[2 if fail else 1] = new if fail else history + new
    imports = Counter() if fail else Counter(f"{value}.zip" for value in range(history + 1, history + new + 1))
    if (code != int(fail) or states != expected or source.pages != pages
            or Counter(destination.imports) != imports or any(paths.fit_dir.iterdir())):
        raise RuntimeError(f"Unexpected result: {code=}, {states=}, {source.pages=}\n{log.getvalue()}")
    return elapsed * 1000


def benchmark_network(repeat: int) -> None:
    for label, workers, downloads, gap in (
        ("delay", 1, 4, 0), ("delay", 4, 1, 0), ("delay", 4, 4, 0), ("delay", 8, 4, 0),
        ("paced", 4, 4, 20), ("paced", 8, 4, 20),
        ("429", 4, 4, 0), ("429", 8, 4, 0),
    ):
        samples = []
        peaks = []
        for _ in range(repeat):
            batch = NetworkBatch(workers, downloads, gap_ms=gap, throttle=label == "429")
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                samples.append(batch.measure(StatePaths(root, root / "fit")))
            peaks.append((batch.peak_transfers, batch.peak_downloads))
        elapsed = median(samples)
        transfers, requests = map(max, zip(*peaks))
        print(f"{label:6} workers={workers}/{downloads} peak={transfers}/{requests} "
              f"download_attempts={batch.attempts.total()} median={elapsed:.2f} ms "
              f"rate={batch.count * 1000 / elapsed:.2f}/s floor={batch.minimum_ms():.2f} ms", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument("--history", type=int, default=100_000)
    parser.add_argument("--network", action="store_true", help="simulate latency, download pacing and HTTP 429 offline")
    args = parser.parse_args()
    if args.repeat < 1 or args.history < 1:
        parser.error("repeat and history must be positive")
    if args.network:
        benchmark_network(args.repeat)
        return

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
