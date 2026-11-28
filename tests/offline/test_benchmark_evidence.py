"""Challenge live benchmark accounting without constructing a serialized campaign."""

import os
import subprocess
import sys
import unittest
from pathlib import Path

from kuna_tooling.benchmark.evidence import verify_benchmark, verify_benchmark_outcomes


def healthy_window() -> dict[str, object]:
    return {
        "method": "PUT",
        "pressure": False,
        "operations": 2,
        "offered": 2,
        "successful": 2,
        "rejected": 0,
        "admitted": {"confirmed": 2, "unknown": 0},
        "statuses": {"201": 2},
        "latency_ms": {
            name: {"count": 2 if name == "success" else 0}
            for name in ("success", "rejection", "miss", "error", "timeout")
        },
    }


class BenchmarkOutcomeTests(unittest.TestCase):
    def test_benchmark_evidence_import_does_not_load_producers(self) -> None:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; import kuna_tooling.benchmark.evidence; "
                "unexpected = {'kuna_tooling.benchmark.campaign', 'kuna_tooling.benchmark.workload', "
                "'kuna_tooling.server'} & sys.modules.keys(); "
                "raise SystemExit(str(unexpected) if unexpected else 0)",
            ],
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_healthy_accounting_and_contradictions(self) -> None:
        verify_benchmark_outcomes(healthy_window())
        for fields in (
            {"rejected": 2},
            {"admitted": {"confirmed": 0, "unknown": 0}},
            {"admitted": {"confirmed": 2, "unknown": 1}},
            {"statuses": {"201": 0}},
            {"offered": True},
            {"latency_ms": {"success": {"count": 2}}},
            {"statuses": {"204": 2}},
        ):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                verify_benchmark_outcomes({**healthy_window(), **fields})

    def test_pressure_allows_partial_but_not_zero_progress(self) -> None:
        for successful, pressure, accepted in (
            (1, True, True),
            (1, False, False),
            (0, True, False),
        ):
            rejected = 2 - successful
            window = {
                **healthy_window(),
                "pressure": pressure,
                "successful": successful,
                "rejected": rejected,
                "admitted": {"confirmed": successful, "unknown": 0},
                "statuses": {"201": successful, "503": rejected},
                "latency_ms": {
                    "success": {"count": successful},
                    "rejection": {"count": rejected},
                    **{group: {"count": 0} for group in ("miss", "error", "timeout")},
                },
            }
            with self.subTest(successful=successful, pressure=pressure):
                if accepted:
                    verify_benchmark_outcomes(window)
                else:
                    with self.assertRaisesRegex(ValueError, "lacks required healthy progress"):
                        verify_benchmark_outcomes(window)

    def test_pressure_statuses_preserve_errors_and_507_ambiguity(self) -> None:
        # The live response observer owns the body-dependent 507 decision. This
        # independent aggregate check must not reinterpret either split as proof.
        for status, outcome, accepted in (
            ("500", "rejection", False),
            ("500", "error", True),
            ("503", "rejection", True),
            ("503", "error", False),
            ("507", "rejection", True),
            ("507", "error", True),
            ("None", "timeout", True),
            ("None", "error", True),
        ):
            window = {
                **healthy_window(),
                "pressure": True,
                "successful": 1,
                "rejected": 1 if outcome == "rejection" else 0,
                "admitted": {"confirmed": 1, "unknown": 0 if outcome == "rejection" else 1},
                "statuses": {"201": 1, status: 1},
                "latency_ms": {
                    group: {"count": 1 if group in ("success", outcome) else 0}
                    for group in ("success", "rejection", "miss", "error", "timeout")
                },
            }
            with self.subTest(status=status, outcome=outcome):
                if accepted:
                    verify_benchmark_outcomes(window)
                else:
                    with self.assertRaisesRegex(ValueError, "status/outcome classifications"):
                        verify_benchmark_outcomes(window)

    def test_controls_do_not_accept_empty_campaigns(self) -> None:
        configuration = {
            "repetitions": 1,
            "response_hashing": True,
            "transfer_quota_bytes": 1073741824,
            "pressure_quota_bytes": 16777216,
        }
        empty_campaigns: tuple[list[list[dict[str, object]]], ...] = ([], [[]])
        for repetitions in empty_campaigns:
            with self.subTest(repetitions=repetitions), self.assertRaises(ValueError):
                verify_benchmark(repetitions, configuration)
        for fields in (
            {"repetitions": 0},
            {"repetitions": 6},
            {"repetitions": True},
            {"response_hashing": False},
            {"transfer_quota_bytes": 16777216},
            {"pressure_quota_bytes": 1073741824},
        ):
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, "count|controls"):
                verify_benchmark([], {**configuration, **fields})


if __name__ == "__main__":
    unittest.main()
