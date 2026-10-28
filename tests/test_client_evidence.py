"""Test evidence verification with independent saved files, without Linux lanes or clients."""

import unittest
from copy import deepcopy

from client_evidence_fixture import write_client, write_client_identity
from evidence_fixture import EvidenceFixture
from kuna_tooling.client_evidence import verify_direct, verify_trace
from kuna_tooling.evidence_files import EvidenceFiles
from kuna_tooling.evidence_json import (
    object_record,
)


class ClientEvidenceTests(EvidenceFixture):
    def fixture(self, suite: str = "client") -> None:
        self.assertEqual(suite, "client")
        write_client_identity(self, "client-identity.json", {"mode": "trace", "repetitions": 1})
        write_client(self)
        write_client_identity(
            self, "direct/client-identity.json", {"mode": "direct", "repetitions": 3}
        )
        for repetition in range(3):
            write_client(self, f"direct/repeat-{repetition}/", "direct")

    def verify(self, suite: str = "client") -> dict[str, str]:
        self.assertEqual(suite, "client")
        files = EvidenceFiles(self.artifacts)
        verify_trace(files, self.binary_sha256, self.source_sha256)
        verify_direct(files, self.binary_sha256, self.source_sha256, repetitions=3)
        return {"evidence": "consistent"}

    def test_client_baseline_and_invalid_compiler_controls(self) -> None:
        self.fixture("client")
        original_results = self.read_records("results.json")

        for index, fields in [
            (2, {"binary_sha256": "f" * 64}),
            (8, {"exit_code": 0}),
            (8, {"artifact_sha256": "f" * 64}),
        ]:
            records = deepcopy(original_results)
            records[index].update(fields)
            self.json("results.json", records)

            with self.subTest(index=index, fields=fields), self.assertRaises(ValueError):
                self.verify("client")

        self.json("results.json", original_results)
        self.write("invalid-source.log", b"no independent compiler failure")

        with self.assertRaisesRegex(ValueError, "invalid source control"):
            self.verify("client")

    def test_trace_probes_require_their_uncached_reference_not_only_mutual_agreement(self) -> None:
        self.fixture("client")
        original_results = self.read_records("results.json")

        for field, value in [
            ("artifact_sha256", "d" * 64),
            ("artifact_manifest", {"libcache_probe.rlib": "d" * 64}),
        ]:
            records = deepcopy(original_results)
            for record in records:
                if record["name"] in (
                    "interrupted",
                    "repaired",
                    "probe-warm",
                    "unavailable-runtime",
                ):
                    record[field] = value
            self.json("results.json", records)

            with (
                self.subTest(field=field),
                self.assertRaisesRegex(ValueError, "independent output"),
            ):
                self.verify("client")

        self.json("results.json", original_results)
        self.assertEqual(self.verify("client")["evidence"], "consistent")

    def test_population_and_empty_restart_require_zero_hits_and_write_errors(self) -> None:
        self.fixture("client")
        for prefix in ("", "direct/repeat-1/"):
            name = prefix + "results.json"
            original_results = self.read_records(name)

            for index in (1, 4):
                for changed_stats in (
                    {"cache_write_errors": 1},
                    {"cache_hits": {"counts": {"Rust": 1}}},
                ):
                    records = deepcopy(original_results)
                    object_record(object_record(records[index]["stats"])["stats"]).update(
                        changed_stats
                    )
                    self.json(name, records)

                    with (
                        self.subTest(prefix=prefix, index=index, changed_stats=changed_stats),
                        self.assertRaisesRegex(ValueError, "hit/write control"),
                    ):
                        self.verify("client")

            self.json(name, original_results)

    def test_client_statistics_reject_wrong_shapes_and_noninteger_counts(self) -> None:
        self.fixture("client")
        original = self.read_records("results.json")
        corruptions: list[object] = [None, [], {"stats": []}, {"stats": {"cache_hits": []}}]
        corruptions.extend(
            {"stats": {"cache_hits": {"counts": {"Rust": value}}}}
            for value in (True, -1, 1.5, "33", 2**63)
        )
        for statistics in corruptions:
            records = deepcopy(original)
            records[1]["stats"] = statistics
            self.json("results.json", records)

            with self.subTest(statistics=statistics), self.assertRaises(ValueError):
                self.verify("client")

        self.json("results.json", original)
        self.assertEqual(self.verify("client")["evidence"], "consistent")


if __name__ == "__main__":
    unittest.main()
