"""Test evidence verification with independent saved files, without Linux lanes or clients."""

import unittest
from copy import deepcopy

from evidence_fixture import EvidenceFixture
from history_evidence_fixture import write_history
from kuna_tooling.evidence_files import EvidenceFiles
from kuna_tooling.evidence_identity import measurement
from kuna_tooling.evidence_json import (
    object_record,
)
from kuna_tooling.history_evidence import verify_history


class HistoryEvidenceTests(EvidenceFixture):
    def fixture(self, suite: str = "history") -> None:
        self.assertEqual(suite, "history")
        write_history(self)

    def verify(self, suite: str = "history") -> dict[str, str]:
        self.assertEqual(suite, "history")
        files = EvidenceFiles(self.artifacts)
        verify_history(
            files,
            measurement(
                files, "history/history-identity.json", self.binary_sha256, self.source_sha256
            ),
        )
        return {"evidence": "consistent"}

    def test_history_reference_cannot_report_write_errors(self) -> None:
        self.fixture("history")
        name = "history/reference/results.json"
        results = self.read_records(name)
        statistics = object_record(object_record(results[0]["stats"])["stats"])

        statistics["cache_write_errors"] = 1
        self.json(name, results)

        with self.assertRaisesRegex(ValueError, "reference has write errors"):
            self.verify("history")

    def test_history_checks_canonical_build_statistics_at_each_step(self) -> None:
        self.fixture("history")
        for run in ["reference", "repeat-0-quota-1073741824", "repeat-0-quota-16777216"]:
            name = f"history/{run}/results.json"
            original_results = self.read_records(name)

            for index in (0, len(original_results) - 1):
                for counter in ("cache_hits", "cache_misses", "cache_write_errors"):
                    for invalid in (True, -1, "33"):
                        results = deepcopy(original_results)
                        counters = object_record(object_record(results[index]["stats"])["stats"])
                        field = counter
                        if counter != "cache_write_errors":
                            counters = object_record(object_record(counters[counter])["counts"])
                            field = "Rust"
                        counters[field] = invalid
                        self.json(name, results)

                        with (
                            self.subTest(run=run, index=index, counter=counter, invalid=invalid),
                            self.assertRaisesRegex(ValueError, "invalid observation count"),
                        ):
                            self.verify("history")

            self.json(name, original_results)
        self.assertEqual(self.verify("history")["evidence"], "consistent")

    def test_history_rejects_old_formats_and_mismatched_build_references(self) -> None:
        self.fixture("history")
        marker_path = "history/history-completed.json"
        marker = self.read_record(marker_path)
        for version in (None, 0, 2, True):
            self.json(marker_path, {**marker, "schema_version": version})
            with (
                self.subTest(version=version),
                self.assertRaisesRegex(ValueError, "unsupported history schema"),
            ):
                self.verify("history")
        self.json(marker_path, marker)

        name = "history/reference/results.json"
        original_results = self.read_records(name)
        for results in (
            [],
            original_results[:-1],
            list(reversed(original_results)),
            [original_results[0]] * 15,
        ):
            self.json(name, results)
            with (
                self.subTest(results=results),
                self.assertRaisesRegex(ValueError, "history (steps|build inventory)"),
            ):
                self.verify("history")
        self.json(name, original_results)

        steps_path = "history/reference/history.json"
        steps = self.read_records(steps_path)
        steps[0]["build"] = "another-build"
        self.json(steps_path, steps)
        with self.assertRaisesRegex(ValueError, "history build inventory"):
            self.verify("history")

    def test_history_warm_acceptance_requires_raw_hits_without_misses(self) -> None:
        self.fixture("history")
        for run in ["reference", "repeat-0-quota-1073741824"]:
            name = f"history/{run}/results.json"
            original_results = self.read_records(name)

            for counter, value in [("cache_misses", 33), ("cache_hits", 0)]:
                results = deepcopy(original_results)
                statistics = object_record(object_record(results[-1]["stats"])["stats"])
                counts = object_record(object_record(statistics[counter])["counts"])
                counts["Rust"] = value
                self.json(name, results)

                with (
                    self.subTest(run=run, counter=counter),
                    self.assertRaisesRegex(ValueError, "history did not regain warm hits"),
                ):
                    self.verify("history")

            self.json(name, original_results)

        name = "history/repeat-0-quota-16777216/results.json"
        results = self.read_records(name)
        statistics = object_record(object_record(results[-1]["stats"])["stats"])
        miss_counts = object_record(object_record(statistics["cache_misses"])["counts"])
        miss_counts["Rust"] = 33
        statistics["cache_write_errors"] = 1
        self.json(name, results)

        self.assertEqual(self.verify("history")["evidence"], "consistent")

    def test_history_store_rejects_invalid_object_identities_and_accounting(self) -> None:
        self.fixture("history")
        self.assertEqual(self.verify("history")["evidence"], "consistent")
        name = "history/reference/history.json"
        steps = self.read_records(name)
        original = object_record(steps[0]["store"])
        key = "0" * 64
        value = object_record(object_record(original["objects"])[key])
        corruptions: list[tuple[str, object, str]] = [
            ("objects", {"invalid": value}, "invalid SHA-256 identity"),
            (
                "objects",
                {key: {**value, "sha256": "invalid"}},
                "invalid SHA-256 identity",
            ),
            ("objects", {"f" * 64: value}, "history store has unobserved keys"),
            ("objects", {key: {**value, "body_bytes": -1}}, "invalid observation count"),
            ("charged_bytes", 54, "history independent storage bounds differ"),
            ("metadata_records", 0, "history independent storage bounds differ"),
        ]
        for field, corrupted, message in corruptions:
            with self.subTest(field=field, corrupted=corrupted):
                steps[0]["store"] = {**original, field: corrupted}
                self.json(name, steps)
                with self.assertRaisesRegex(ValueError, message):
                    self.verify("history")

        steps[0]["store"] = original
        self.json(name, steps)
        self.assertEqual(self.verify("history")["evidence"], "consistent")

    def test_history_marker_cannot_replace_matched_uncached_controls(self) -> None:
        self.fixture("history")
        corruptions: list[tuple[str, object]] = [
            ("history/controls/results.json", []),
            ("history/reference/history.json", []),
            ("history/repeat-0-quota-16777216/history-completed.json", {"completed": False}),
        ]
        for name, value in corruptions:
            original = self.read_json(name)
            self.json(name, value)

            with self.subTest(name=name), self.assertRaises(ValueError):
                self.verify("history")

            self.json(name, original)

        name = "history/repeat-0-quota-16777216/results.json"
        results = self.read_records(name)
        results[2]["binary_sha256"] = "f" * 64
        self.json(name, results)

        with self.assertRaisesRegex(ValueError, "uncached control"):
            self.verify("history")

    def test_history_uncached_controls_require_unique_successful_outputs(self) -> None:
        self.fixture("history")
        name = "history/controls/results.json"
        original = self.read_records(name)
        for replacement, message in [
            ({**original[0], "name": original[1]["name"]}, "incomplete uncached history outputs"),
            ({**original[0], "exit_code": 1}, "uncached history output failed"),
            ({**original[0], "binary_sha256": "invalid"}, "invalid SHA-256 identity"),
        ]:
            self.json(name, [replacement, *original[1:]])
            with self.subTest(replacement=replacement), self.assertRaisesRegex(ValueError, message):
                self.verify("history")
        self.json(name, original)
        self.assertEqual(self.verify("history")["evidence"], "consistent")

    def test_history_output_must_match_its_own_input_control(self) -> None:
        self.fixture("history")
        controls = self.read_records("history/controls/results.json")
        control_digests = {result["binary_sha256"] for result in controls}
        self.assertEqual(len(control_digests), 11)
        name = "history/repeat-0-quota-16777216/results.json"
        results = self.read_records(name)
        expected_binary_sha256 = results[0]["binary_sha256"]
        wrong_binary_sha256 = next(
            checksum for checksum in control_digests if checksum != expected_binary_sha256
        )
        results[0]["binary_sha256"] = wrong_binary_sha256
        self.json(name, results)

        with self.assertRaisesRegex(ValueError, "uncached control"):
            self.verify("history")

    def test_history_storage_and_workload_controls(self) -> None:
        self.fixture("history")
        name = "history/repeat-0-quota-16777216/history.json"
        steps = self.read_records(name)

        steps[0]["workload"] = {"offered_keys": []}
        self.json(name, steps)

        with self.assertRaisesRegex(ValueError, "history observation fields differ"):
            self.verify("history")

        write_history(self)
        name = "history/reference/history.json"
        steps = self.read_records(name)
        steps[0]["store"] = {
            "objects": dict[str, object](),
            "probe": None,
            "metadata_records": 1,
            "body_bytes": 0,
            "charged_bytes": 0,
        }
        self.json(name, steps)

        with self.assertRaisesRegex(ValueError, "storage bounds differ"):
            self.verify("history")


if __name__ == "__main__":
    unittest.main()
