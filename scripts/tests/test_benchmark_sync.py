from collections import Counter
from contextlib import redirect_stdout
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import benchmark_sync
from scripts.config import StatePaths


class NetworkBenchmarkTest(unittest.TestCase):
    def test_network_report_includes_serial_and_default_worker_limits(self):
        output = io.StringIO()
        with patch.object(benchmark_sync, "sleep"), redirect_stdout(output):
            benchmark_sync.benchmark_network(1)
        rows = output.getvalue().splitlines()
        for workers, floor in (("1/4", 990), ("4/4", 270)):
            self.assertTrue(any(row.startswith("delay") and f"workers={workers} " in row
                                and f"floor={floor:.2f} ms" in row for row in rows))

    def test_throttling_replays_only_the_rejected_downloads(self):
        batch = benchmark_sync.NetworkBatch(4, 4, throttle=True)
        with tempfile.TemporaryDirectory() as directory, patch.object(benchmark_sync, "sleep") as delay:
            root = Path(directory)
            batch.measure(StatePaths(root, root / "fit"))

        expected = Counter(range(1, 33))
        expected.update([32, 24, 16, 8])
        self.assertEqual(batch.attempts, expected)
        self.assertEqual(Counter(call.args[0] for call in delay.call_args_list), {0.01: 103, 1: 4})
        self.assertEqual(batch.minimum_ms(), 1280)

    def test_download_gate_spaces_admissions_without_charging_idle_time(self):
        batch = benchmark_sync.NetworkBatch(8, 4, gap_ms=20)
        now = 0.0

        def advance(seconds):
            nonlocal now
            now += seconds

        with patch.object(benchmark_sync, "perf_counter", side_effect=lambda: now), \
             patch.object(benchmark_sync, "sleep", side_effect=advance):
            batch.admit_download()
            self.assertEqual(now, 0)
            advance(0.005)
            batch.admit_download()
            self.assertAlmostEqual(now, 0.020)
            advance(0.050)
            batch.admit_download()
            self.assertAlmostEqual(now, 0.070)
        self.assertEqual(batch.minimum_ms(), 680)
