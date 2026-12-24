"""Check single-journey dispatch, identities and failure propagation without Linux tools."""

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
from kuna_tooling.run import QualificationRun, RunSummary, Suite

ROOT = Path(__file__).resolve().parents[2]


class QualificationRunTests(unittest.TestCase):
    def setUp(self) -> None:
        cleanup = ExitStack()
        self.addCleanup(cleanup.close)
        self.console = cleanup.enter_context(redirect_stdout(io.StringIO()))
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
        # Make each retained phase log or replay identify the invocation that produced it.
        stdout.write(json.dumps(arguments).encode() + b"\n")
        return subprocess.CompletedProcess(arguments, 0)

    def test_live_progress_stays_out_of_phase_logs_and_summary(self) -> None:
        run = QualificationRun(self.root, self.artifacts, None)
        with (
            patch("kuna_tooling.run.time.monotonic", side_effect=[2.0, 3.25]),
            patch("kuna_tooling.run.subprocess.run", side_effect=self.simulate_command),
        ):
            run.phase("ci", ["cargo", "xtask", "ci"])

        self.assertEqual(self.console.getvalue(), "running  ci  ci.log\npassed   ci  1.250s\n")
        self.assertEqual((self.artifacts / "ci.log").read_bytes(), b'["cargo", "xtask", "ci"]\n')
        summary = object_record(json.loads((self.artifacts / "summary.json").read_bytes()))
        self.assertEqual(
            summary["phases"],
            [{"name": "ci", "status": "passed", "log": "ci.log", "elapsed_seconds": 1.25}],
        )

    def test_closed_progress_stream_preserves_the_failed_phase(self) -> None:
        run = QualificationRun(self.root, self.artifacts, None)
        with self.assertRaisesRegex(RuntimeError, "verification failed"):
            with run.observe("verify", {"status": "running"}):
                self.console.close()
                raise RuntimeError("verification failed")
        self.assertEqual(run.summary["status"], "failed")

    def test_prepare_once_and_check_before_passing_the_selected_work(self) -> None:
        common_phase_names = [
            "setup",
            "ci",
            "native",
            "replay",
            "replay-again",
            "versions",
        ]
        cases: tuple[tuple[Suite | None, list[str]], ...] = (
            (None, []),
            ("client", ["client-clone", "client-identity", "client-prepare", "client-journey"]),
            ("bench", ["benchmark"]),
            ("transport", ["protected-transport"]),
            (
                "protected",
                [
                    "protected-transport",
                    "client-clone",
                    "client-identity",
                    "client-prepare",
                    "protected-client",
                ],
            ),
        )
        for suite, suite_phase_names in cases:
            with self.subTest(suite=suite):
                artifacts = self.artifacts / str(suite)
                artifacts.mkdir()
                run = QualificationRun(self.root, artifacts, suite)
                run.environment.pop("SCCACHE_BINARY", None)
                statuses_at_verification: list[str] = []

                def verify(
                    _artifacts: Path,
                    _source: Path,
                    summary: RunSummary,
                    *,
                    statuses: list[str] = statuses_at_verification,
                ) -> None:
                    statuses.append(summary["status"])
                    self.assertTrue(all(phase["status"] == "passed" for phase in summary["phases"]))

                with (
                    patch.object(run, "identify_source"),
                    patch(
                        "kuna_tooling.run.subprocess.run", side_effect=self.simulate_command
                    ) as commands,
                    patch("kuna_tooling.verify_evidence.verify_assembled_data", side_effect=verify),
                ):
                    run.execute()

                summary = object_record(json.loads((artifacts / "summary.json").read_text()))
                self.assertEqual(
                    [record["name"] for record in records(summary["phases"])],
                    common_phase_names + suite_phase_names,
                )
                explore = [str(artifacts / "kuna"), "explore", "--seed", "7", "--events", "1000"]
                for output, expected_command in (
                    ("ci.log", ["cargo", "xtask", "ci"]),
                    ("native.log", ["cargo", "xtask", "native"]),
                    ("replay.json", explore),
                    ("replay-again.json", explore),
                ):
                    self.assertEqual(
                        json.loads((artifacts / output).read_bytes()), expected_command, output
                    )
                self.assertEqual(summary["suite"], suite)
                self.assertEqual(statuses_at_verification, ["running"])
                self.assertEqual(summary["status"], "passed")
                self.assertEqual(object_record(summary["verification"])["status"], "passed")
                self.assertEqual(
                    summary["binary_sha256"], hashlib.sha256(b"tested executable").hexdigest()
                )
                self.assertEqual((artifacts / "kuna").read_bytes(), b"tested executable")

                selected = commands.call_args_list[len(common_phase_names) :]
                self.assertEqual(len(selected), len(suite_phase_names))
                for call in selected:
                    self.assertEqual(call.kwargs["env"]["KUNA_BINARY"], str(artifacts / "kuna"))
                    self.assertEqual(
                        call.kwargs["env"]["KUNA_SOURCE_MANIFEST"],
                        str(artifacts / "source-sha256.txt"),
                    )

                if suite in ("transport", "protected"):
                    transport = selected[0]
                    self.assertEqual(
                        transport.args[0][1:],
                        [str(self.root / "tests/test_protected_access.py"), "-v"],
                    )
                    self.assertEqual(
                        transport.kwargs["env"]["KUNA_ACCESS_RESULTS"],
                        str(artifacts / "protected/transport"),
                    )
                    self.assertNotIn("SCCACHE_BINARY", transport.kwargs["env"])

                if suite == "transport":
                    self.assertFalse((artifacts / "protected/client").exists())
                elif suite in ("client", "protected"):
                    client = selected[-1]
                    self.assertEqual(client.kwargs["cwd"], self.root / ".build/client-fixture")
                    self.assertEqual(client.kwargs["env"]["RUSTUP_TOOLCHAIN"], "1.98.0")
                    self.assertIn("SCCACHE_BINARY", client.kwargs["env"])

                    if suite == "client":
                        self.assertEqual(client.args[0][1:], ["-m", "kuna_tooling.client"])
                        self.assertEqual(
                            client.kwargs["env"]["KUNA_ARTIFACT_DIR"], str(artifacts / "client")
                        )
                    else:
                        self.assertEqual(
                            client.args[0][1:],
                            [
                                "-m",
                                "kuna_tooling.protected_client",
                                "--output",
                                str(artifacts / "protected/client"),
                            ],
                        )
                elif suite == "bench":
                    call = selected[-1]
                    self.assertEqual(call.args[0][1:], ["-m", "kuna_tooling.benchmark"])
                    self.assertEqual(
                        call.kwargs["env"]["KUNA_ARTIFACT_DIR"], str(artifacts / "bench")
                    )
                    self.assertNotIn("SCCACHE_BINARY", call.kwargs["env"])

    def test_failure_cannot_complete_and_retains_command_observations(self) -> None:
        run_child = subprocess.run
        fail = [
            sys.executable,
            "-I",
            "-S",
            "-c",
            "import sys; print('independent failure marker', file=sys.stderr); sys.exit(17)",
        ]
        failures: tuple[tuple[Suite, str], ...] = (
            ("client", "ci"),
            ("client", "client-identity"),
            ("client", "client-prepare"),
            ("client", "client-journey"),
            ("client", "verify"),
            ("client", "verify-interrupted"),
            ("transport", "protected-transport"),
            ("protected", "client-clone"),
            ("protected", "protected-client"),
        )
        for suite, failure_case in failures:
            with self.subTest(failure_case=failure_case):
                artifacts = self.artifacts / failure_case
                artifacts.mkdir()
                run = QualificationRun(self.root, artifacts, suite)

                def command(
                    arguments: list[str],
                    *,
                    stdout: BinaryIO,
                    stderr: BinaryIO,
                    check: bool = False,
                    run: QualificationRun = run,
                    failure_case: str = failure_case,
                    **options: object,
                ) -> subprocess.CompletedProcess[bytes]:
                    if run.summary["phases"][-1]["name"] == failure_case:
                        # Substitute the workload, not the runner's decision to check its exit.
                        return run_child(fail, stdout=stdout, stderr=stderr, check=check)
                    return self.simulate_command(arguments, stdout=stdout, **options)

                with (
                    patch("kuna_tooling.cli.ROOT", self.root),
                    patch("kuna_tooling.cli.platform.system", return_value="Linux"),
                    patch("kuna_tooling.cli.platform.machine", return_value="x86_64"),
                    patch("kuna_tooling.cli.QualificationRun", return_value=run),
                    patch.object(run, "identify_source"),
                    patch("kuna_tooling.run.subprocess.run", side_effect=command),
                    patch(
                        "kuna_tooling.verify_evidence.verify_assembled_data",
                        side_effect=KeyboardInterrupt()
                        if failure_case == "verify-interrupted"
                        else ValueError("incomplete observations"),
                    ) as verify,
                    redirect_stderr(io.StringIO()) as errors,
                ):
                    self.assertEqual(main(["qualify", suite, "--output", str(artifacts)]), 1)

                phase = "verify" if failure_case.startswith("verify") else failure_case
                self.assertIn(f"failed   {phase}  ", self.console.getvalue().splitlines()[-1])
                self.assertTrue(errors.getvalue().startswith(f"failed   {suite}\n"))
                self.assertIn(str(artifacts / "summary.json"), errors.getvalue())
                if failure_case == "verify-interrupted":
                    self.assertIn("KeyboardInterrupt", errors.getvalue())
                summary = object_record(json.loads((artifacts / "summary.json").read_text()))
                self.assertEqual(summary["status"], "failed")
                if failure_case.startswith("verify"):
                    self.assertEqual(object_record(summary["verification"])["status"], "failed")
                    verify.assert_called_once()
                else:
                    verify.assert_not_called()
                    last = records(summary["phases"])[-1]
                    self.assertEqual((last["name"], last["status"]), (failure_case, "failed"))
                    self.assertEqual(
                        (artifacts / f"{failure_case}.log").read_bytes(),
                        b"independent failure marker\n",
                    )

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
            patch("kuna_tooling.run.subprocess.run", side_effect=command),
            self.assertRaisesRegex(RuntimeError, "replay differs"),
        ):
            run.execute()
        self.assertNotIn("versions", [phase["name"] for phase in run.summary["phases"]])

    def test_cli_rejects_retired_selections_before_running_work(self) -> None:
        for arguments, expected in (
            (["qualify", "--output", "out"], None),
            (["qualify", "client", "--output", "out"], "client"),
            (["qualify", "transport", "--output", "out"], "transport"),
            (["qualify", "protected", "--output", "out"], "protected"),
            (["experiment", "bench", "--output", "out"], "bench"),
        ):
            with (
                self.subTest(arguments=arguments),
                patch("kuna_tooling.cli.run_selected", return_value=0) as run_selected,
            ):
                self.assertEqual(main(arguments), 0)
                self.assertEqual(run_selected.call_args.args[1:], (expected, Path("out")))
        for arguments in (
            ["qualify", "bench"],
            ["qualify", "client", "client"],
            ["qualify", "reuse"],
            ["qualify", "client", "reuse"],
            ["qualify", "client", "protected"],
            ["qualify", "history"],
            ["experiment", "history"],
            ["verify", "retained-results"],
        ):
            with self.subTest(arguments=arguments):
                with (
                    patch("kuna_tooling.cli.run_selected") as run_selected,
                    redirect_stderr(io.StringIO()),
                    self.assertRaises(SystemExit) as error,
                ):
                    main([*arguments, "--output", "out"])
                self.assertEqual(error.exception.code, 2)
                run_selected.assert_not_called()

    @unittest.skipUnless(shutil.which("jq"), "the hosted summary runs with jq")
    def test_partial_report_keeps_failed_phase_and_absent_identity_visible(self) -> None:
        report = {
            "status": "failed",
            "phases": [{"name": "ci", "status": "failed", "elapsed_seconds": 4, "log": "ci.log"}],
        }
        result = subprocess.run(
            ["jq", "-r", "-f", ROOT / "tests/ci-qualification-summary.jq"],
            input=json.dumps(report),
            text=True,
            capture_output=True,
            check=True,
        )
        self.assertIn("Suite result: **failed**", result.stdout)
        self.assertIn("Executable: `not recorded`", result.stdout)
        self.assertIn("| ci | failed | 4 | `ci.log` |", result.stdout)
        self.assertNotIn("| verify |", result.stdout)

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

    def test_source_manifest_contains_retained_owners_and_excludes_retired_files(self) -> None:
        source_root = Path(__file__).resolve().parents[2]
        run = QualificationRun(source_root, self.artifacts, None)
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
                "tests/kuna_tooling/benchmark/__main__.py",
                "tests/kuna_tooling/benchmark/capacity/evidence.py",
                "tests/kuna_tooling/protected_client.py",
                "tests/kuna_tooling/verify_evidence.py",
                "tests/offline/test_qualification_run.py",
                ".github/workflows/qualify.yml",
                ".github/actions/replay/action.yml",
            }.issubset(paths)
        )
        for retired in (
            "client_reuse.py",
            "reuse_evidence.py",
            "client_evidence_fixture.py",
            "reuse_evidence_fixture.py",
        ):
            self.assertFalse(any(path.endswith("/" + retired) for path in paths))
        for line in manifest.splitlines():
            digest, path = line.split("  ", 1)
            self.assertEqual(digest, hashlib.sha256((source_root / path).read_bytes()).hexdigest())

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
            patch("kuna_tooling.run.subprocess.run", side_effect=self.simulate_command),
            self.assertRaisesRegex(RuntimeError, "fixture already exists"),
        ):
            run.execute()
        self.assertEqual((fixture / "marker").read_text(), "owned elsewhere")


if __name__ == "__main__":
    unittest.main()
