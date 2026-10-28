"""Test evidence verification with independent saved files, without Linux lanes or clients."""

import unittest
from copy import deepcopy

from benchmark_evidence_fixture import write_benchmark
from evidence_fixture import EvidenceFixture
from kuna_tooling.benchmark_evidence import verify_benchmark
from kuna_tooling.evidence_files import EvidenceFiles
from kuna_tooling.evidence_identity import measurement
from kuna_tooling.evidence_json import (
    object_record,
)


class BenchmarkEvidenceTests(EvidenceFixture):
    def fixture(self, suite: str = "bench") -> None:
        self.assertEqual(suite, "bench")
        write_benchmark(self)

    def verify(self, suite: str = "bench") -> dict[str, str]:
        self.assertEqual(suite, "bench")
        files = EvidenceFiles(self.artifacts)
        verify_benchmark(
            files,
            measurement(files, "benchmark-identity.json", self.binary_sha256, self.source_sha256),
        )
        return {"evidence": "consistent"}

    def test_benchmark_hot_set_cannot_become_unique_key_work(self) -> None:
        self.fixture("bench")
        name = "bench-repeat-0/benchmark.json"
        original_windows = self.read_records(name)

        for index in (12, 13):
            windows = deepcopy(original_windows)
            object_record(windows[index]["workload"]).update(
                unique_keys=128,
                size_distribution=[{"body_bytes": 65536, "objects": 128}],
                unique_body_bytes=65536 * 128,
                retained_payload_bytes=65536 * 128,
                expected_digest_bytes=128 * 32,
                reused_operations=0,
                first_offered_put_keys=128 if index == 12 else 0,
                repeated_put_attempts=0,
            )
            self.json(name, windows)

            with (
                self.subTest(index=index),
                self.assertRaisesRegex(ValueError, "cardinality/size/reuse"),
            ):
                self.verify("bench")

    def test_benchmark_accounting_must_agree_across_saved_observers(self) -> None:
        self.fixture("bench")
        name = "bench-repeat-0/benchmark.json"
        original_windows = self.read_records(name)

        for fields in (
            {"rejected": 64},
            {"admitted": {"confirmed": 0, "unknown": 0}},
            {"admitted": {"confirmed": 64, "unknown": 1}},
            {"statuses": {"201": 0}},
        ):
            windows = deepcopy(original_windows)
            windows[0].update(fields)
            self.json(name, windows)

            with (
                self.subTest(fields=fields),
                self.assertRaisesRegex(ValueError, "outcome accounting"),
            ):
                self.verify("bench")

    def test_pressure_statuses_preserve_error_and_507_ambiguity(self) -> None:
        self.fixture("bench")
        name = "bench-repeat-0/benchmark.json"
        original_windows = self.read_records(name)

        # Some requests must succeed under pressure, but errors are allowed. Saved 507s omit bodies.
        for status, outcome, accepted in [
            ("500", "rejection", False),
            ("500", "error", True),
            ("503", "rejection", True),
            ("503", "error", False),
            ("507", "rejection", True),
            ("507", "error", True),
            ("None", "timeout", True),
            ("None", "error", True),
        ]:
            windows = deepcopy(original_windows)
            pressure_window = windows[15]
            pressure_window.update(
                successful=1,
                rejected=383 if outcome == "rejection" else 0,
                admitted={"confirmed": 1, "unknown": 0 if outcome == "rejection" else 383},
                statuses={"201": 1, status: 383},
                latency_ms={
                    group: {"count": 1 if group == "success" else (383 if group == outcome else 0)}
                    for group in ["success", "rejection", "miss", "error", "timeout"]
                },
            )
            self.json(name, windows)

            with self.subTest(status=status, outcome=outcome):
                if accepted:
                    self.verify("bench")
                else:
                    with self.assertRaisesRegex(ValueError, "status/outcome classifications"):
                        self.verify("bench")

    def test_benchmark_marker_cannot_hide_empty_or_corrupt_windows(self) -> None:
        self.fixture("bench")
        original_windows = self.read_records("bench-repeat-0/benchmark.json")

        for windows in [
            [],
            original_windows[:-1],
            [dict(original_windows[0], successful=0), *original_windows[1:]],
            [dict(original_windows[0], operations=0), *original_windows[1:]],
        ]:
            self.json("bench-repeat-0/benchmark.json", windows)

            with self.assertRaises(ValueError):
                self.verify("bench")


if __name__ == "__main__":
    unittest.main()
