"""Challenge executing qualification acceptance with independently specified observations."""

import io
import json
import os
import shutil
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from benchmark_evidence_fixture import write_benchmark
from client_evidence_fixture import write_client, write_client_identity
from evidence_fixture import EvidenceFixture, sha256
from kuna_tooling.evidence_json import array, object_record
from kuna_tooling.run import PhaseRecord, QualificationRun
from kuna_tooling.verify_evidence import verify_assembled_data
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
        self.summary: dict[str, object] = {
            "suites": suites,
            "source_manifest_sha256": self.source_sha256,
            "binary_sha256": self.binary_sha256,
            "phases": phases,
        }

    def fixture(self, suite: str | None = None) -> None:
        self.assembled([suite] if suite is not None else [])
        self.artifacts = self.run_root / suite if suite is not None else self.run_root

    def verify(self) -> None:
        verify_assembled_data(self.run_root, self.source, self.summary)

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

    def test_selected_suites_accept_complete_independent_observations(self) -> None:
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
                self.verify()
                if "reuse" in suites:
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
                        self.verify()

            self.assembled(suites)
            direct_phase = "client-direct" if "client" in suites else "reuse-direct"
            self.summary["phases"] = [
                phase
                for phase in array(self.summary["phases"])
                if object_record(phase)["name"] != direct_phase
            ]
            with self.assertRaisesRegex(ValueError, "phase inventory"):
                self.verify()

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
                        self.verify()

    def test_missing_failed_or_wrong_selection_cannot_complete(self) -> None:
        self.assembled(["client", "reuse"])
        original = deepcopy(self.summary)
        phases = array(original["phases"])
        changes_to_check: list[dict[str, object]] = [
            {"suites": ["client"]},
            {"phases": []},
            {"phases": phases[:-1]},
            {"phases": [*phases, phases[0]]},
        ]
        for changes in changes_to_check:
            with self.subTest(changes=changes):
                self.summary = {**original, **changes}
                with self.assertRaises(ValueError):
                    self.verify()
        self.summary = deepcopy(original)
        object_record(array(self.summary["phases"])[0])["status"] = "failed"
        with self.assertRaisesRegex(ValueError, "incomplete phase"):
            self.verify()
        self.summary = original
        (self.run_root / "ci.log").unlink()
        with self.assertRaises(OSError):
            self.verify()

    def test_assembled_paths_and_source_remain_bounded(self) -> None:
        self.assembled(["client"])
        client_directory = self.artifacts / "client"
        client_directory.rename(self.artifacts / "elsewhere")
        client_directory.symlink_to(self.artifacts / "elsewhere", target_is_directory=True)
        with self.assertRaises(OSError):
            self.verify()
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
            self.summary["suites"] = suites
            with self.subTest(suites=suites), self.assertRaises(ValueError):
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
        lines = (self.artifacts / "source-sha256.txt").read_bytes().splitlines(keepends=True)
        incomplete_manifest = b"".join(lines[1:])
        self.write("source-sha256.txt", incomplete_manifest)
        self.summary["source_manifest_sha256"] = sha256(incomplete_manifest)
        with self.assertRaisesRegex(ValueError, "inventory differs"):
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
        self.verify()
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
            parent = capture
            for key in field_path[:-1]:
                parent = object_record(parent[key])
            if value is None:
                del parent[field_path[-1]]
            else:
                parent[field_path[-1]] = value
            self.write_replays(capture)
            with (
                self.subTest(path=field_path, value=value),
                self.assertRaises((ValueError, KeyError)),
            ):
                self.verify()
        self.write_replays(self.replay)
        self.verify()

    def test_completion_and_measurement_identity_controls(self) -> None:
        for suite, name, fields in [
            ("client", "client-completed.json", {"completed": False}),
            ("client", "direct/repeat-2/client-completed.json", {"completed": False}),
            ("bench", "benchmark-completed.json", {"repetitions": 2}),
            ("bench", "benchmark-identity.json", {"binary_sha256": "f" * 64}),
            ("client", "client-identity.json", {"configuration_sha256": "0" * 64}),
        ]:
            self.fixture(suite)
            self.json(name, {**self.read_record(name), **fields})
            with self.subTest(suite=suite, name=name), self.assertRaises(ValueError):
                self.verify()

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
                self.verify()

    def test_runner_cannot_complete_with_empty_artifacts_or_absent_startup_traffic(self) -> None:
        for defect in (None, "empty-artifacts", "absent-traffic"):
            with self.subTest(defect=defect):
                self.assembled(["reuse"])
                if defect == "empty-artifacts":
                    for worker in ("a", "b"):
                        path = f"reuse/reuse/{worker}/results.json"
                        builds = self.read_records(path)
                        for build in builds[:3]:
                            build["artifact_manifest"] = {}
                        self.json(path, builds)
                elif defect == "absent-traffic":
                    for worker in ("a", "b"):
                        self.write(f"reuse/reuse/{worker}/http.jsonl", b"")

                run = QualificationRun(self.source, self.run_root, ["reuse"])
                run.summary.update(
                    source_manifest_sha256=self.source_sha256, binary_sha256=self.binary_sha256
                )

                # Substitute command execution only, not final acceptance. The complete
                # observations and phase expectations above are independent of dispatch.
                def prepare(run: QualificationRun = run) -> None:
                    for value in array(self.summary["phases"]):
                        phase = object_record(value)
                        record: PhaseRecord = {
                            "name": str(phase["name"]),
                            "log": str(phase["log"]),
                            "status": "passed",
                        }
                        if "output" in phase:
                            record["output"] = str(phase["output"])
                        run.summary["phases"].append(record)

                with (
                    patch.object(run, "prepare", side_effect=prepare),
                    patch.object(run, "suite"),
                    patch("kuna_tooling.run.prepare_ripgrep"),
                    redirect_stdout(io.StringIO()),
                ):
                    if defect is None:
                        run.execute()
                        self.assertEqual(run.summary["status"], "passed")
                    else:
                        message = (
                            "artifact inventory" if defect == "empty-artifacts" else "simultaneous"
                        )
                        with self.assertRaisesRegex(ValueError, message):
                            run.execute()
                        self.assertEqual(run.summary["status"], "failed")
                        self.assertEqual(
                            run.summary.get("verification", {}).get("status"), "failed"
                        )
                saved = json.loads((self.run_root / "summary.json").read_text())
                self.assertEqual(saved["status"], run.summary["status"])
                self.assertFalse((self.run_root / "verification.json").exists())


if __name__ == "__main__":
    unittest.main()
