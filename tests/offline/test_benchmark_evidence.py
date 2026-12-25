"""Challenge live benchmark accounting without constructing a serialized campaign."""

import unittest
from collections import Counter

from kuna_tooling.benchmark.evidence import verify_benchmark, verify_benchmark_outcomes

from offline.import_isolation import assert_import_isolated


def _put_window(*attempts: tuple[str, str], pressure: bool = False) -> dict[str, object]:
    outcomes = Counter(outcome for _, outcome in attempts)
    return {
        "method": "PUT",
        "pressure": pressure,
        "operations": len(attempts),
        "offered": len(attempts),
        "successful": outcomes["success"],
        "rejected": outcomes["rejection"],
        "admitted": {
            "confirmed": outcomes["success"],
            "unknown": outcomes["miss"] + outcomes["error"] + outcomes["timeout"],
        },
        "statuses": dict(Counter(status for status, _ in attempts)),
        "latency_ms": {
            name: {"count": outcomes[name]}
            for name in ("success", "rejection", "miss", "error", "timeout")
        },
    }


class BenchmarkOutcomeTests(unittest.TestCase):
    def test_benchmark_evidence_import_does_not_load_producers(self) -> None:
        assert_import_isolated(
            "import kuna_tooling.benchmark.evidence",
            forbidden={
                "kuna_tooling.benchmark.campaign",
                "kuna_tooling.benchmark.workload",
                "kuna_tooling.server",
            },
        )

    def test_healthy_accounting_and_contradictions(self) -> None:
        healthy = _put_window(("201", "success"), ("201", "success"))
        verify_benchmark_outcomes(healthy)
        for fields, error in (
            ({"rejected": 2}, "outcome accounting"),
            ({"admitted": {"confirmed": 0, "unknown": 0}}, "outcome accounting"),
            ({"admitted": {"confirmed": 2, "unknown": 1}}, "outcome accounting"),
            ({"statuses": {"201": 0}}, "outcome accounting"),
            ({"offered": True}, "invalid observation count"),
            ({"latency_ms": {"success": {"count": 2}}}, "outcome inventory"),
            ({"statuses": {"204": 2}}, "status inventory"),
        ):
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, error):
                verify_benchmark_outcomes({**healthy, **fields})

    def test_pressure_allows_partial_but_not_zero_progress(self) -> None:
        success = ("201", "success")
        rejection = ("503", "rejection")
        verify_benchmark_outcomes(_put_window(success, rejection, pressure=True))
        for window in (
            _put_window(success, rejection),
            _put_window(rejection, rejection, pressure=True),
        ):
            with (
                self.subTest(window=window),
                self.assertRaisesRegex(ValueError, "lacks required healthy progress"),
            ):
                verify_benchmark_outcomes(window)

    def test_pressure_statuses_preserve_errors_and_507_ambiguity(self) -> None:
        # The live response observer owns the body-dependent 507 decision. This
        # independent aggregate check must not reinterpret either split as proof.
        for status, outcome, accepted in (
            ("500", "rejection", False),
            ("500", "error", True),
            ("500", "miss", False),
            ("503", "rejection", True),
            ("503", "error", False),
            ("507", "rejection", True),
            ("507", "error", True),
            ("None", "timeout", True),
            ("None", "error", True),
        ):
            window = _put_window(("201", "success"), (status, outcome), pressure=True)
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
            with (
                self.subTest(fields=fields),
                self.assertRaisesRegex(
                    ValueError, "invalid observation count|invalid benchmark controls"
                ),
            ):
                verify_benchmark([], {**configuration, **fields})


if __name__ == "__main__":
    unittest.main()
