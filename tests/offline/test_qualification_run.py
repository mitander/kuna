"""Check selected work, real command failures and hosted verdicts without Linux tools."""

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import BinaryIO
from unittest.mock import patch

from kuna_tooling.cli import main
from kuna_tooling.evidence_json import array, object_record, records, text
from kuna_tooling.run import QualificationRun, Suite

from offline.evidence_fixture import COMMON_PHASES, SUITE_PHASES

ROOT = Path(__file__).resolve().parents[2]


class QualificationRunTests(unittest.TestCase):
    def setUp(self) -> None:
        cleanup = ExitStack()
        self.addCleanup(cleanup.close)
        cleanup.enter_context(redirect_stdout(io.StringIO()))
        self.root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        self.artifacts = self.root / "artifacts"
        self.artifacts.mkdir()
        (self.root / ".build").mkdir()
        binary = self.root / "exact-binary"
        binary.write_bytes(b"tested executable")
        binary.chmod(0o755)
        (self.root / ".build/binary-path").write_text(str(binary))

    def simulate_command(
        self, arguments: list[str], *, stdout: BinaryIO, **_options: object
    ) -> subprocess.CompletedProcess[bytes]:
        stdout.write(json.dumps(arguments).encode() + b"\n")
        return subprocess.CompletedProcess(arguments, 0)

    def test_selected_phases_and_exact_binary_replay(self) -> None:
        for suite, phases in SUITE_PHASES.items():
            artifacts = self.artifacts / str(suite)
            artifacts.mkdir()
            run = QualificationRun(self.root, artifacts, suite)
            with (
                self.subTest(suite=suite),
                patch.object(run, "identify_source"),
                patch("kuna_tooling.run.subprocess.run", self.simulate_command),
                patch("kuna_tooling.verify_evidence.verify_assembled_data") as verify,
            ):
                run.execute()
            verify.assert_called_once()
            summary = json.loads((artifacts / "summary.json").read_bytes())
            self.assertEqual(summary["status"], "passed")
            self.assertEqual([p["name"] for p in summary["phases"]], [*COMMON_PHASES, *phases])
            self.assertEqual((artifacts / "kuna").read_bytes(), b"tested executable")
            for gate in ("ci", "native"):
                self.assertEqual(
                    json.loads((artifacts / f"{gate}.log").read_bytes()), ["cargo", "xtask", gate]
                )
            for name in ("replay.json", "replay-again.json"):
                self.assertEqual(
                    json.loads((artifacts / name).read_bytes()),
                    [str(artifacts / "kuna"), "explore", "--seed", "7", "--events", "1000"],
                )

    def test_failure_cannot_complete_and_retains_command_observations(self) -> None:
        run_child = subprocess.run
        fail = [
            sys.executable,
            "-I",
            "-S",
            "-c",
            "import sys; print('failed', file=sys.stderr); sys.exit(17)",
        ]
        failures: tuple[tuple[Suite, str], ...] = (
            ("client", "ci"),
            ("client", "client-identity"),
            ("client", "client-prepare"),
            ("client", "client-journey"),
            ("client", "verify"),
            ("client", "verify-interrupted"),
            ("transport", "protected-transport"),
            ("capacity", "capacity"),
            ("protected", "client-clone"),
            ("protected", "protected-client"),
        )
        for suite, failure in failures:
            artifacts = self.artifacts / failure
            artifacts.mkdir()
            run = QualificationRun(self.root, artifacts, suite)

            def command(
                arguments: list[str],
                *,
                stdout: BinaryIO,
                stderr: BinaryIO,
                check: bool = False,
                run: QualificationRun = run,
                failure: str = failure,
                **options: object,
            ) -> subprocess.CompletedProcess[bytes]:
                if run.summary["phases"][-1]["name"] == failure:
                    # Substitute the workload, not the runner's decision to check its exit.
                    return run_child(fail, stdout=stdout, stderr=stderr, check=check)
                return self.simulate_command(arguments, stdout=stdout, **options)

            with (
                self.subTest(failure=failure),
                patch("kuna_tooling.cli.platform.system", return_value="Linux"),
                patch("kuna_tooling.cli.platform.machine", return_value="x86_64"),
                patch("kuna_tooling.cli.QualificationRun", return_value=run),
                patch.object(run, "identify_source"),
                patch("kuna_tooling.run.subprocess.run", command),
                patch(
                    "kuna_tooling.verify_evidence.verify_assembled_data",
                    side_effect=KeyboardInterrupt()
                    if failure == "verify-interrupted"
                    else ValueError(),
                ) as verify,
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(main(["qualify", suite, "--output", str(artifacts)]), 1)

            summary = json.loads((artifacts / "summary.json").read_bytes())
            self.assertEqual(summary["status"], "failed")
            if failure.startswith("verify"):
                self.assertEqual(summary["verification"]["status"], "failed")
                verify.assert_called_once()
            else:
                verify.assert_not_called()
                last = summary["phases"][-1]
                self.assertEqual((last["name"], last["status"]), (failure, "failed"))
                self.assertEqual((artifacts / f"{failure}.log").read_bytes(), b"failed\n")

    def test_replay_mismatch_stops_before_suites(self) -> None:
        run = QualificationRun(self.root, self.artifacts, None)
        captures = iter([b"one", b"two"])

        def command(
            arguments: list[str], *, stdout: BinaryIO, **_options: object
        ) -> subprocess.CompletedProcess[bytes]:
            if "explore" in arguments:
                stdout.write(next(captures))
            return subprocess.CompletedProcess(arguments, 0)

        with (
            patch.object(run, "identify_source"),
            patch("kuna_tooling.run.subprocess.run", command),
            self.assertRaisesRegex(RuntimeError, "replay differs"),
        ):
            run.execute()
        self.assertNotIn("versions", [phase["name"] for phase in run.summary["phases"]])

    def workflow_job(self, workflow: str, job: str) -> dict[str, object]:
        # Read YAML with the hosted runner's Ruby standard library, not line or key order.
        if shutil.which("ruby") is None and not os.getenv("GITHUB_ACTIONS"):
            self.skipTest("hosted workflow wiring checks require Ruby for YAML")
        raw = subprocess.check_output(
            [
                "ruby",
                "-ryaml",
                "-rjson",
                "-e",
                'puts JSON.generate(YAML.safe_load(File.read(ARGV[0])).fetch("jobs").fetch(ARGV[1]))',
                ROOT / ".github/workflows" / workflow,
                job,
            ]
        )
        return object_record(json.loads(raw))

    def test_required_jobs_still_select_both_compiler_journeys(self) -> None:
        for suite in ("client", "protected"):
            job = self.workflow_job("check.yml", suite)
            self.assertEqual(job["uses"], "./.github/workflows/qualify.yml")
            self.assertEqual(object_record(job["with"])["suite"], suite)

    def test_hosted_suite_requires_its_report_before_upload(self) -> None:
        job = self.workflow_job("qualify.yml", "qualify")
        steps = records(job["steps"])
        guard = next(step for step in steps if step.get("id") == "require-report")
        upload = next(step for step in steps if step.get("id") == "evidence")
        self.assertLess(steps.index(guard), steps.index(upload))
        self.assertNotIn("if", guard)
        tools = self.root / "protected-tools"
        tools.mkdir()
        (tools / "tools-sha256.txt").write_text("unrelated evidence")
        report = self.root / "qualification/summary.json"
        report.parent.mkdir()
        for content, expected in ((None, 1), ("", 1), ('{"status":"passed"}', 0)):
            with self.subTest(content=content):
                if content is not None:
                    report.write_text(content)
                result = subprocess.run(
                    ["bash", "-ec", text(guard["run"])], env={"RUNNER_TEMP": str(self.root)}
                )
                self.assertEqual(result.returncode, expected)

    @unittest.skipUnless(
        os.getenv("GITHUB_ACTIONS") or shutil.which("jq"), "the hosted verdict runs with jq"
    )
    def test_required_verdict_rejects_any_missing_or_unsuccessful_job(self) -> None:
        job = self.workflow_job("check.yml", "required")
        self.assertEqual(job["if"], "always()")
        self.assertCountEqual(array(job["needs"]), ["macos", "client", "protected"])
        verdict = next(step for step in records(job["steps"]) if step.get("id") == "verdict")
        self.assertNotIn("if", verdict)
        self.assertEqual(object_record(verdict["env"])["NEEDS_JSON"], "${{ toJSON(needs) }}")
        healthy = {job: {"result": "success"} for job in ("macos", "client", "protected")}

        def check(results: dict[str, dict[str, str]], expected_exit: int) -> None:
            result = subprocess.run(
                ["bash", "-ec", text(verdict["run"])],
                cwd=ROOT,
                env={
                    **os.environ,
                    "NEEDS_JSON": json.dumps(results),
                    "GITHUB_STEP_SUMMARY": str(self.root / "step-summary"),
                },
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, expected_exit, result.stderr)

        check(healthy, 0)
        for job in healthy:
            for status in ("failure", "cancelled", "skipped", None):
                with self.subTest(job=job, status=status):
                    results = healthy.copy()
                    if status is None:
                        del results[job]
                    else:
                        results[job] = {"result": status}
                    check(results, 1)

    def test_source_manifest_includes_qualification_inputs_with_their_digests(self) -> None:
        run = QualificationRun(ROOT, self.artifacts, None)
        run.identify_source()
        manifest = (self.artifacts / "source-sha256.txt").read_text()
        paths = {line.split("  ", 1)[1] for line in manifest.splitlines()}
        self.assertTrue(
            {
                "Cargo.toml",
                "Cargo.lock",
                "clippy.toml",
                ".cargo/config.toml",
                "README.md",
                "docs/configuration.md",
                "docs/testing/evidence.md",
                "xtask/src/package/README.md.in",
                "crates/kuna-engine/src/lib.rs",
                "crates/kuna-server/src/main.rs",
                "tests/kuna_tooling/client/__main__.py",
                "tests/kuna_tooling/client/journey.py",
                "tests/kuna_tooling/client/evidence.py",
                "tests/kuna_tooling/client/command.py",
                "tests/kuna_tooling/benchmark/capacity/__main__.py",
                "tests/kuna_tooling/benchmark/capacity/evidence.py",
                "tests/kuna_tooling/protected_client.py",
                "tests/kuna_tooling/verify_evidence.py",
                "tests/offline/test_qualification_run.py",
                ".github/workflows/qualify.yml",
                ".github/actions/replay/action.yml",
            }.issubset(paths)
        )
        for line in manifest.splitlines():
            digest, path = line.split("  ", 1)
            self.assertEqual(digest, hashlib.sha256((ROOT / path).read_bytes()).hexdigest())

    def test_nonempty_evidence_and_existing_fixture_are_preserved(self) -> None:
        marker = self.artifacts / "summary.json"
        marker.write_text("retained evidence")
        with (
            patch("kuna_tooling.cli.platform.system", return_value="Linux"),
            patch("kuna_tooling.cli.platform.machine", return_value="x86_64"),
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit),
        ):
            main(["qualify", "--output", str(self.artifacts)])
        self.assertEqual(marker.read_text(), "retained evidence")
        fixture = self.root / ".build/client-fixture"
        fixture.mkdir()
        (fixture / "marker").write_text("owned elsewhere")
        run = QualificationRun(self.root, self.artifacts, "client")
        with (
            patch.object(run, "identify_source"),
            patch("kuna_tooling.run.subprocess.run", self.simulate_command),
            self.assertRaisesRegex(RuntimeError, "fixture already exists"),
        ):
            run.execute()
        self.assertEqual((fixture / "marker").read_text(), "owned elsewhere")
