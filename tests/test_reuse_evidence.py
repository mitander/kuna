"""Test evidence verification with independent saved files, without Linux lanes or clients."""

import json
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

    def change_startup_probe(self, worker: str, method: str, changes: dict[str, object]) -> None:
        path = f"reuse/{worker}/http.jsonl"
        records = [
            object_record(json.loads(line))
            for line in (self.artifacts / path).read_bytes().splitlines()
        ]
        next(record for record in records if record["method"] == method).update(changes)
        self.write(path, b"".join((json.dumps(record) + "\n").encode() for record in records))

    def test_simultaneous_probe_conflict_requires_a_matching_successful_write(self) -> None:
        for worker, other in (("a", "b"), ("b", "a")):
            with self.subTest(worker=worker):
                self.fixture()
                self.change_startup_probe(worker, "PUT", {"status": 409})
                self.assertEqual(self.verify(), {"evidence": "consistent"})

                self.change_startup_probe(other, "PUT", {"status": 409})
                with self.assertRaisesRegex(ValueError, "missing successful"):
                    self.verify()

                self.change_startup_probe(other, "PUT", {"status": 201})
                self.change_startup_probe(worker, "PUT", {"request_sha256": "f" * 64})
                with self.assertRaisesRegex(ValueError, "no matching successful"):
                    self.verify()

                self.change_startup_probe(
                    other, "PUT", {"request_sha256": "f" * 64, "request_bytes": 6}
                )
                with self.assertRaisesRegex(ValueError, "no matching successful"):
                    self.verify()

    def test_probe_conflict_cannot_use_its_own_success_as_the_other_workers_write(self) -> None:
        self.fixture()
        for worker in ("a", "b"):
            self.change_startup_probe(worker, "PUT", {"status": 409})
        path = "reuse/a/http.jsonl"
        records = [
            object_record(json.loads(line))
            for line in (self.artifacts / path).read_bytes().splitlines()
        ]
        records.append({**records[-1], "status": 201})
        self.write(path, b"".join((json.dumps(record) + "\n").encode() for record in records))
        with self.assertRaisesRegex(ValueError, "no matching successful"):
            self.verify()

    def test_simultaneous_probes_still_require_each_workers_get_and_put(self) -> None:
        self.fixture()
        for worker in ("a", "b"):
            for missing in ("GET", "PUT"):
                with self.subTest(worker=worker, missing=missing):
                    write_reuse(self)
                    path = f"reuse/{worker}/http.jsonl"
                    records = [
                        object_record(json.loads(line))
                        for line in (self.artifacts / path).read_bytes().splitlines()
                    ]
                    self.write(
                        path,
                        b"".join(
                            (json.dumps(record) + "\n").encode()
                            for record in records
                            if record["method"] != missing
                        ),
                    )
                    with self.assertRaisesRegex(ValueError, "missing simultaneous"):
                        self.verify()

    def test_failed_startup_responses_cannot_become_conflict_or_success(self) -> None:
        self.fixture()
        for method, status in (("GET", 503), ("PUT", 403), ("PUT", 500)):
            with self.subTest(method=method, status=status):
                write_reuse(self)
                self.change_startup_probe("b", method, {"status": status})
                with self.assertRaisesRegex(ValueError, "unexpected response"):
                    self.verify()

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
