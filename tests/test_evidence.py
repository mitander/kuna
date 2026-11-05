"""Test evidence verification with independent saved files, without Linux lanes or clients."""

import io
import os
import shutil
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from benchmark_evidence_fixture import write_benchmark
from client_evidence_fixture import write_client, write_client_identity
from evidence_fixture import EvidenceFixture, sha256
from kuna_tooling.evidence_json import (
    array,
    object_record,
)
from kuna_tooling.verify_evidence import AssembledReport, main, verify_assembled
from reuse_evidence_fixture import write_reuse


class AssembledEvidenceTests(EvidenceFixture):
    def assembled(self, suites: list[str]) -> None:
        self.artifacts = self.run_root
        for suite in ("client", "reuse", "bench"):
            if (self.run_root / suite).exists():
                shutil.rmtree(self.run_root / suite)
        # Specify current phases and records independently of producer dispatch.
        phase_names = ["bootstrap", "setup", "ci", "native", "replay", "replay-again", "versions"]
        if any(suite != "bench" for suite in suites):
            phase_names += ["client-clone", "client-identity", "client-prepare"]

        for suite in suites:
            self.artifacts = self.run_root / suite
            self.artifacts.mkdir(exist_ok=True)
            try:
                if suite == "client":
                    write_client_identity(
                        self, "client-identity.json", {"mode": "trace", "repetitions": 1}
                    )
                    write_client(self)
                if suite == "client":
                    write_client_identity(
                        self, "direct/client-identity.json", {"mode": "direct", "repetitions": 3}
                    )
                    for repetition in range(3):
                        write_client(self, f"direct/repeat-{repetition}/", "direct")
                    phase_names += ["client-trace", "client-direct"]
                elif suite == "reuse":
                    write_reuse(self)
                    phase_names += ["reuse-workers"]
                    if "client" not in suites:
                        write_client_identity(
                            self,
                            "direct/client-identity.json",
                            {"mode": "direct", "repetitions": 1},
                        )
                        write_client(self, "direct/", "direct")
                        phase_names += ["reuse-direct"]
                elif suite == "bench":
                    write_benchmark(self)
                    phase_names += ["benchmark"]
                else:
                    self.fail(f"unknown fixture suite: {suite}")
            finally:
                self.artifacts = self.run_root

        phases: list[dict[str, object]] = []
        for name in phase_names:
            phase: dict[str, object] = {"name": name, "status": "passed", "log": name + ".log"}
            if name in ("replay", "replay-again"):
                phase["output"] = name + ".json"
            phases.append(phase)
            self.write(name + ".log", b"phase output\n")
        self.json(
            "summary.json",
            {
                "schema_version": 3,
                "suites": suites,
                "status": "passed",
                "verification": {"status": "passed"},
                "run_id": "run-label",
                "source_id": "source-label",
                "source_manifest_sha256": self.source_sha256,
                "binary_sha256": self.binary_sha256,
                "phases": phases,
            },
        )

    def fixture(self, suite: str | None = None) -> None:
        self.assembled([suite] if suite is not None else [])
        # Corrupt suite observations locally. Shared identities and summaries stay at run_root.
        self.artifacts = self.run_root / suite if suite is not None else self.run_root

    def verify(self, suite: str | None = None) -> AssembledReport:
        return verify_assembled(self.run_root, self.source, [suite] if suite is not None else [])

    def test_acceptance_imports_do_not_load_producer_or_workload_modules(self) -> None:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from kuna_tooling import verify_evidence; "
                "unexpected = {'kuna_tooling.client', "
                "'kuna_tooling.client_reuse', 'kuna_tooling.benchmark', 'kuna_tooling.ripgrep', "
                "'kuna_tooling.compiler_probe', 'kuna_tooling.client_fixture', "
                "'kuna_tooling.run'} & sys.modules.keys(); assert not unexpected, unexpected",
            ],
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent)},
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_assembled_suites_preserve_each_evidence_contract(self) -> None:
        for suites in (
            [],
            ["client"],
            ["reuse"],
            ["client", "reuse"],
            ["reuse", "client"],
            ["bench"],
        ):
            with self.subTest(suites=suites):
                self.assembled(suites)

                result = verify_assembled(self.artifacts, self.source, suites)

                self.assertEqual(result["evidence"], "consistent")
                self.assertEqual(list(result["suites"]), suites)
                self.assertEqual(result["queue_outcome"], "not_verified")
                self.assertEqual(result["source_files"], 15)
                self.assertEqual(result["binary_sha256"], self.binary_sha256)
                self.assertEqual(
                    result["suites"],
                    {
                        suite: {
                            "evidence": "consistent",
                            "lane": suite,
                            "benchmark_windows": 18 if suite == "bench" else 0,
                            "reuse_workers": 2 if suite == "reuse" else 0,
                            "queue_outcome": "not_verified",
                        }
                        for suite in suites
                    },
                )
                if "reuse" in suites:
                    reuse_report = result["suites"]["reuse"]
                    assert reuse_report["evidence"] == "consistent"
                    self.assertEqual(reuse_report["reuse_workers"], 2)
                    self.assertEqual(
                        (self.artifacts / "reuse/direct").exists(), "client" not in suites
                    )

    def test_selected_direct_work_cannot_be_omitted_or_borrowed_from_reuse(self) -> None:
        for suites in (["client"], ["reuse"], ["client", "reuse"], ["reuse", "client"]):
            direct_root = "client/direct" if "client" in suites else "reuse/direct"
            required_files = [direct_root + "/client-identity.json"]
            if "client" in suites:
                required_files += [
                    direct_root + f"/repeat-{index}/client-completed.json" for index in range(3)
                ]
            else:
                required_files += [direct_root + "/client-completed.json"]
            for missing in required_files:
                with self.subTest(suites=suites, missing=missing):
                    self.assembled(suites)
                    if len(suites) == 2:
                        # An unrelated direct journey cannot replace selected client work.
                        self.artifacts = self.run_root / "reuse"
                        write_client_identity(
                            self,
                            "direct/client-identity.json",
                            {"mode": "direct", "repetitions": 1},
                        )
                        write_client(self, "direct/", "direct")
                        self.artifacts = self.run_root
                    (self.run_root / missing).unlink()
                    with self.assertRaises(OSError):
                        verify_assembled(self.run_root, self.source, suites)

            self.assembled(suites)
            summary = self.read_record("summary.json")
            direct_phase = "client-direct" if "client" in suites else "reuse-direct"
            summary["phases"] = [
                phase
                for phase in array(summary["phases"])
                if object_record(phase)["name"] != direct_phase
            ]
            self.json("summary.json", summary)
            with self.subTest(suites=suites, missing=direct_phase):
                with self.assertRaisesRegex(ValueError, "phase inventory"):
                    verify_assembled(self.run_root, self.source, suites)

    def test_worker_observations_remain_required_with_or_without_client(self) -> None:
        required_files = ["reuse/reuse/identity.json", "reuse/reuse/completed.json"]
        required_files += [
            f"reuse/reuse/{worker}/{name}"
            for worker in ("a", "b")
            for name in ("results.json", "probe-reference.json", "invalid-source.log", "http.jsonl")
        ]
        for suites in (["reuse"], ["client", "reuse"], ["reuse", "client"]):
            for missing in required_files:
                with self.subTest(suites=suites, missing=missing):
                    self.assembled(suites)
                    (self.run_root / missing).unlink()
                    with self.assertRaises(OSError):
                        verify_assembled(self.run_root, self.source, suites)

    def test_assembled_success_requires_selection_phases_and_verification(self) -> None:
        self.assembled(["client", "reuse"])
        original_summary = self.read_record("summary.json")
        changes_to_check: list[dict[str, object]] = [
            {"suites": ["client"]},
            {"status": "running"},
            {"verification": {"status": "running"}},
            {"verification": {"status": "failed"}},
            {"schema_version": 2},
            {"schema_version": 4},
            {"phases": array(original_summary["phases"])[:-1]},
            {"phases": [*array(original_summary["phases"]), array(original_summary["phases"])[0]]},
        ]
        for changes in changes_to_check:
            with self.subTest(changes=changes):
                self.json("summary.json", {**original_summary, **changes})

                with self.assertRaises(ValueError):
                    verify_assembled(self.artifacts, self.source, ["client", "reuse"])

        self.json("summary.json", original_summary)
        (self.artifacts / "reuse/reuse/completed.json").unlink()

        with self.assertRaises(OSError):
            verify_assembled(self.artifacts, self.source, ["client", "reuse"])
        # A complete neighboring suite cannot satisfy the missing reuse observations.
        self.assertTrue((self.artifacts / "client/client-completed.json").exists())

    def test_assembled_paths_and_source_remain_bounded(self) -> None:
        self.assembled(["client"])
        client_directory = self.artifacts / "client"
        client_directory.rename(self.artifacts / "elsewhere")
        client_directory.symlink_to(self.artifacts / "elsewhere", target_is_directory=True)

        with self.assertRaises(OSError):
            verify_assembled(self.artifacts, self.source, ["client"])

        for suites in (
            ["../elsewhere"],
            ["client", "client"],
            ["unknown"],
            ["comparison-baseline"],
            ["comparison-all"],
            ["history"],
            ["history", "reuse"],
            ["client", "bench"],
        ):
            summary = self.read_record("summary.json")
            summary["suites"] = suites
            self.json("summary.json", summary)

            with self.assertRaises(ValueError):
                verify_assembled(self.artifacts, self.source, suites)

    def test_retired_history_evidence_is_rejected_without_interpreting_its_records(self) -> None:
        self.assembled([])
        summary = self.read_record("summary.json")
        summary["suites"] = ["history"]
        self.json("summary.json", summary)

        with self.assertRaisesRegex(ValueError, "unknown suite"):
            verify_assembled(self.run_root, self.source, ["history"])
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(
                main(
                    [str(self.run_root), "--expect", "history", "--source-root", str(self.source)]
                ),
                1,
            )
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("unknown suite", stderr.getvalue())

    def test_historical_summaries_require_their_matching_verifier(self) -> None:
        self.fixture()
        summary = self.read_record("summary.json")
        del summary["schema_version"]
        del summary["suites"]
        summary["lane"] = "fast"
        self.json("summary.json", summary)

        with self.assertRaisesRegex(ValueError, "unsupported run schema.*matching source revision"):
            self.verify()
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(
                main([str(self.run_root), "--expect", "--source-root", str(self.source)]), 1
            )
        self.assertIn("matching source revision", stderr.getvalue())

    def test_missing_failed_or_wrong_selection_cannot_complete(self) -> None:
        self.fixture()
        original_summary = self.read_record("summary.json")
        fields_to_check: list[dict[str, object]] = [
            {"status": "running"},
            {"status": "failed"},
            {"suites": ["client"]},
            {"schema_version": 2},
            {"schema_version": 4},
            {"phases": []},
            {"phases": array(original_summary["phases"])[:-1]},
        ]
        for fields in fields_to_check:
            with self.subTest(fields=fields):
                self.json("summary.json", dict(original_summary, **fields))

                with self.assertRaises(ValueError):
                    self.verify()

        self.json("summary.json", original_summary)
        (self.artifacts / "ci.log").unlink()

        with self.assertRaises(OSError):
            self.verify()

    def test_source_bytes_inventory_and_binary_are_independent_of_labels(self) -> None:
        self.fixture()
        fixture_path = self.source / "tests/fixture.py"
        original_source_bytes = fixture_path.read_bytes()

        fixture_path.write_bytes(b"changed source")

        with self.assertRaisesRegex(ValueError, "source contents differ"):
            self.verify()

        fixture_path.write_bytes(original_source_bytes)
        (self.source / "tests/new.py").write_text("not in tested snapshot")

        with self.assertRaisesRegex(ValueError, "inventory differs"):
            self.verify()

        (self.source / "tests/new.py").unlink()
        fixture_path.unlink()

        with self.assertRaisesRegex(ValueError, "inventory differs"):
            self.verify()

        fixture_path.write_bytes(original_source_bytes)
        self.write("kuna", b"wrong executable")

        with self.assertRaisesRegex(ValueError, "executable digest differs"):
            self.verify()

    def test_source_manifest_omission_cannot_be_hidden_by_rehashing_summary(self) -> None:
        self.fixture()
        manifest_lines = (
            (self.artifacts / "source-sha256.txt").read_bytes().splitlines(keepends=True)
        )
        incomplete_manifest_bytes = b"".join(manifest_lines[1:])
        self.write("source-sha256.txt", incomplete_manifest_bytes)
        self.json(
            "summary.json",
            dict(
                self.read_record("summary.json"),
                source_manifest_sha256=sha256(incomplete_manifest_bytes),
            ),
        )

        with self.assertRaisesRegex(ValueError, "inventory differs"):
            self.verify()

    def test_labels_can_be_bound_but_do_not_supply_source_or_success(self) -> None:
        self.fixture()
        verify_assembled(
            self.run_root, self.source, [], run_id="run-label", source_id="source-label"
        )
        for values in [{"run_id": "wrong"}, {"source_id": "wrong"}]:
            with self.assertRaisesRegex(ValueError, "label differs"):
                verify_assembled(self.run_root, self.source, [], **values)

        self.write("replay-again.json", b"different")

        with self.assertRaisesRegex(ValueError, "replay differs"):
            self.verify()

    def test_replay_leaves_simulation_and_core_diagnostics_to_rust(self) -> None:
        self.fixture()
        self.verify()
        capture = deepcopy(self.replay)
        capture.update(simulation={"producer_owned": [1, 2]}, debug={"producer_owned": True})
        object_record(capture["bookmark"]).update(
            config={"producer_owned": True}, initial_state="producer_owned", scheduler_version=99
        )
        self.write_replays(capture)

        self.assertEqual(self.verify()["evidence"], "consistent")

        capture["debug"] = {"producer_owned": False}
        self.json("replay-again.json", capture)
        with self.assertRaisesRegex(ValueError, "replay differs"):
            self.verify()

    def test_replay_requires_requested_parameters_and_build_identity(self) -> None:
        self.fixture()
        corruptions: list[tuple[tuple[str, ...], object]] = [
            (("status",), "failed"),
            (("status",), None),
            (("bookmark",), None),
            (("bookmark",), []),
            (("bookmark", "schema_version"), 1),
            (("bookmark", "schema_version"), 3),
            (("bookmark", "schema_version"), True),
            (("bookmark", "source_sha256"), "not a digest"),
            (("bookmark", "source_sha256"), "d" * 64),
            (("bookmark", "compiler_version"), ""),
            (("bookmark", "target"), ""),
            (("bookmark", "seed"), 8),
            (("bookmark", "seed"), "7"),
            (("bookmark", "event_prefix"), 0),
            (("bookmark", "event_prefix"), True),
            (("bookmark", "debug_stage"), "slot_reused"),
        ]

        for field_path, value in corruptions:
            capture = deepcopy(self.replay)
            parent_record = capture
            for key in field_path[:-1]:
                parent_record = object_record(parent_record[key])
            if value is None:
                del parent_record[field_path[-1]]
            else:
                parent_record[field_path[-1]] = value
            self.write_replays(capture)

            with (
                self.subTest(path=field_path, value=value),
                self.assertRaises((ValueError, KeyError)),
            ):
                self.verify()

        self.write_replays(self.replay)
        self.assertEqual(self.verify()["evidence"], "consistent")

    def test_completion_and_measurement_identity_controls(self) -> None:
        for suite, name, fields in [
            ("client", "client-completed.json", {"completed": False}),
            ("client", "direct/repeat-2/client-completed.json", {"completed": False}),
            ("bench", "benchmark-completed.json", {"repetitions": 2}),
            ("bench", "benchmark-identity.json", {"binary_sha256": "f" * 64}),
            ("client", "client-identity.json", {"configuration_sha256": "0" * 64}),
        ]:
            self.fixture(suite)
            original_record = self.read_record(name)
            self.json(name, dict(original_record, **fields))

            with self.subTest(suite=suite, name=name), self.assertRaises(ValueError):
                self.verify(suite)

            self.json(name, original_record)

    def test_probe_reference_digest_must_agree_with_its_artifact_inventory(self) -> None:
        for suite, prefix in [("client", ""), ("reuse", "reuse/a/")]:
            self.fixture(suite)
            name = prefix + "probe-reference.json"
            reference = self.read_record(name)
            object_record(reference["artifact_manifest"])["libcache_probe.rlib"] = "f" * 64
            self.json(name, reference)
            records = self.read_records(prefix + "results.json")
            for record in records:
                if record["name"] in (
                    "interrupted",
                    "repaired",
                    "probe-warm",
                    "unavailable-runtime",
                    "valid-probe",
                    "warm-probe",
                ):
                    record["artifact_manifest"] = reference["artifact_manifest"]
            self.json(prefix + "results.json", records)

            with (
                self.subTest(suite=suite),
                self.assertRaisesRegex(ValueError, "uncached probe reference"),
            ):
                self.verify(suite)

    def test_cli_corruption_is_nonzero_and_never_runs_evidence(self) -> None:
        self.fixture()
        self.write("summary.json", b"{corrupt")

        with (
            patch(
                "sys.argv",
                [
                    "verify_evidence.py",
                    str(self.artifacts),
                    "--expect",
                    "--source-root",
                    str(self.source),
                ],
            ),
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(main(), 1)

        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("Inconsistent or incomplete", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
