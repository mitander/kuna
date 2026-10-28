"""Test evidence verification with independent saved files, without Linux lanes or clients."""

import unittest

from evidence_fixture import EvidenceFixture
from kuna_tooling.evidence_files import EvidenceFiles
from kuna_tooling.evidence_identity import measurement
from kuna_tooling.evidence_json import (
    object_record,
)
from kuna_tooling.reuse_evidence import verify_reuse
from reuse_evidence_fixture import write_reuse


class ReuseEvidenceTests(EvidenceFixture):
    def fixture(self, suite: str = "reuse") -> None:
        self.assertEqual(suite, "reuse")
        write_reuse(self)

    def verify(self, suite: str = "reuse") -> dict[str, str]:
        self.assertEqual(suite, "reuse")
        files = EvidenceFiles(self.artifacts)
        verify_reuse(
            files, measurement(files, "reuse/identity.json", self.binary_sha256, self.source_sha256)
        )
        return {"evidence": "consistent"}

    def test_reuse_requires_warm_hits_and_each_workers_own_artifacts(self) -> None:
        self.fixture("reuse")
        records = self.read_records("reuse/b/results.json")

        warm_probe_result = next(record for record in records if record["name"] == "warm-probe")
        statistics = object_record(object_record(warm_probe_result["stats"])["stats"])
        hit_counts = object_record(object_record(statistics["cache_hits"])["counts"])
        hit_counts["Rust"] = 0
        self.json("reuse/b/results.json", records)

        with self.assertRaisesRegex(ValueError, "probe.*warm"):
            self.verify("reuse")

        write_reuse(self)
        records = self.read_records("reuse/b/results.json")

        cross_root_result = next(record for record in records if record["name"] == "cross-root")
        object_record(cross_root_result["artifact_manifest"])["debug/deps/libcrate0.rlib"] = (
            "a" * 64
        )
        self.json("reuse/b/results.json", records)

        with self.assertRaisesRegex(ValueError, "this worker"):
            self.verify("reuse")

    def test_reuse_requires_output_observations_for_every_build(self) -> None:
        self.fixture("reuse")
        for worker, name in (("a", "populate"), ("b", "cross-root"), ("b", "same-root-warm")):
            with self.subTest(worker=worker, name=name):
                write_reuse(self)
                results_path = f"reuse/{worker}/results.json"
                records = self.read_records(results_path)
                result = next(record for record in records if record["name"] == name)

                del result["binary_sha256"]
                result["artifact_manifest"] = {}
                result["exit_code"] = 1
                self.json(results_path, records)

                with self.assertRaisesRegex(ValueError, "missing client build observations"):
                    self.verify("reuse")

    def test_reuse_rejects_a_summary_without_matching_raw_stats(self) -> None:
        self.fixture("reuse")
        summary = self.read_record("reuse/summary.json")

        object_record(summary["cross_root"])["hits"] = 33
        self.json("reuse/summary.json", summary)

        with self.assertRaisesRegex(ValueError, "reuse observations"):
            self.verify("reuse")

    def test_reuse_completion_cannot_hide_missing_probes_or_invalid_source(self) -> None:
        self.fixture("reuse")
        self.write("reuse/b/http.jsonl", b"")

        with self.assertRaisesRegex(ValueError, "simultaneous"):
            self.verify("reuse")

        write_reuse(self)
        records = self.read_records("reuse/b/results.json")

        next(record for record in records if record["name"] == "invalid-source")[
            "artifact_sha256"
        ] = "c" * 64
        self.json("reuse/b/results.json", records)

        with self.assertRaisesRegex(ValueError, "invalid-compilation"):
            self.verify("reuse")

    def test_relay_experiment_cannot_satisfy_reuse_completion(self) -> None:
        self.fixture("reuse")
        self.json(
            "reuse/completed.json",
            {"completed": True, "phase": "all", "workers": 2, "outage_trials": 8},
        )

        with self.assertRaisesRegex(ValueError, "incomplete client reuse"):
            self.verify("reuse")


if __name__ == "__main__":
    unittest.main()
