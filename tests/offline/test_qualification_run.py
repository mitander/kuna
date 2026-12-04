"""Check single-journey dispatch, identities and failure propagation without Linux tools."""

import hashlib
import io
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import BinaryIO
from unittest.mock import patch

from kuna_tooling.cli import main
from kuna_tooling.evidence_json import object_record, records
from kuna_tooling.run import QualificationRun, RunSummary, Suite

ROOT = Path(__file__).resolve().parents[2]
CHECKS_WORKFLOW = ROOT / ".github/workflows/check.yml"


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
        # Make each retained phase log or replay identify the invocation that produced it.
        stdout.write(json.dumps(arguments).encode() + b"\n")
        return subprocess.CompletedProcess(arguments, 0)

    def test_prepare_once_and_check_before_passing_the_selected_work(self) -> None:
        common_phase_names = [
            "bootstrap",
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
            (
                "protected",
                [
                    "client-clone",
                    "client-identity",
                    "client-prepare",
                    "protected-transport",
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
                if suite == "client":
                    call = commands.call_args_list[-1]
                    self.assertEqual(call.args[0][1:], ["-m", "kuna_tooling.client"])
                    self.assertEqual(call.kwargs["cwd"], self.root / ".build/client-fixture")
                    self.assertEqual(
                        call.kwargs["env"]["KUNA_ARTIFACT_DIR"], str(artifacts / "client")
                    )
                    self.assertEqual(call.kwargs["env"]["RUSTUP_TOOLCHAIN"], "1.98.0")
                    self.assertEqual(call.kwargs["env"]["KUNA_BINARY"], str(artifacts / "kuna"))
                    self.assertEqual(
                        call.kwargs["env"]["KUNA_SOURCE_MANIFEST"],
                        str(artifacts / "source-sha256.txt"),
                    )
                elif suite == "protected":
                    transport, client = commands.call_args_list[-2:]
                    self.assertEqual(
                        transport.args[0][1:],
                        [str(self.root / "tests/test_protected_access.py"), "-v"],
                    )
                    self.assertEqual(
                        transport.kwargs["env"]["KUNA_ACCESS_RESULTS"],
                        str(artifacts / "protected/transport"),
                    )
                    self.assertEqual(
                        client.args[0][1:],
                        [
                            "-m",
                            "kuna_tooling.protected_client",
                            "--output",
                            str(artifacts / "protected/client"),
                        ],
                    )
                    self.assertEqual(client.kwargs["cwd"], self.root / ".build/client-fixture")
                    self.assertIn("SCCACHE_BINARY", client.kwargs["env"])
                    self.assertNotIn("SCCACHE_BINARY", transport.kwargs["env"])
                    for call in (transport, client):
                        self.assertEqual(call.kwargs["env"]["KUNA_BINARY"], str(artifacts / "kuna"))
                        self.assertEqual(
                            call.kwargs["env"]["KUNA_SOURCE_MANIFEST"],
                            str(artifacts / "source-sha256.txt"),
                        )
                elif suite == "bench":
                    call = commands.call_args
                    self.assertEqual(call.args[0][1:], ["-m", "kuna_tooling.benchmark"])
                    self.assertEqual(
                        call.kwargs["env"]["KUNA_ARTIFACT_DIR"], str(artifacts / "bench")
                    )
                    self.assertNotIn("SCCACHE_BINARY", call.kwargs["env"])

    def test_failure_cannot_complete_and_retains_command_observations(self) -> None:
        for failure_case in (
            "ci",
            "client-identity",
            "client-prepare",
            "client-journey",
            "verify",
            "verify-interrupted",
        ):
            with self.subTest(failure_case=failure_case):
                artifacts = self.artifacts / failure_case
                artifacts.mkdir()
                run = QualificationRun(self.root, artifacts, "client")

                def command(
                    arguments: list[str],
                    *,
                    stdout: BinaryIO,
                    stderr: BinaryIO,
                    run: QualificationRun = run,
                    failure_case: str = failure_case,
                    **options: object,
                ) -> subprocess.CompletedProcess[bytes]:
                    if run.summary["phases"][-1]["name"] == failure_case:
                        stderr.write(b"independent failure marker\n")
                        raise subprocess.CalledProcessError(17, arguments)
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
                    redirect_stderr(io.StringIO()),
                ):
                    self.assertEqual(main(["qualify", "client", "--output", str(artifacts)]), 1)

                summary = object_record(json.loads((artifacts / "summary.json").read_text()))
                self.assertEqual(summary["status"], "failed")
                if failure_case.startswith("verify"):
                    self.assertEqual(object_record(summary["verification"])["status"], "failed")
                    verify.assert_called_once()
                else:
                    verify.assert_not_called()
                    self.assertEqual(records(summary["phases"])[-1]["name"], failure_case)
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

    def test_hosted_jobs_run_independently_on_the_event_checkout(self) -> None:
        workflow = CHECKS_WORKFLOW.read_text()
        triggers, jobs = workflow.split("\njobs:\n")
        self.assertIn("  push:\n    branches: [master]\n    tags: ['**']", triggers)
        self.assertIn("  pull_request:\n", triggers)
        self.assertIn("  workflow_dispatch:\n", triggers)

        for suite in ("client", "protected", "bench"):
            job = jobs.split(f"  {suite}:\n", 1)[1].split("\n\n", 1)[0]
            self.assertIn(f"suite: {suite}", job)
            self.assertIn("uses: ./.github/workflows/qualify.yml", job)
            self.assertNotIn("needs:", job)
            if suite == "bench":
                self.assertIn("if: github.event_name == 'workflow_dispatch'", job)
            else:
                self.assertNotIn("if:", job)

        qualify = (CHECKS_WORKFLOW.parent / "qualify.yml").read_text()
        self.assertNotIn("ref: ${{ github.event.pull_request.head.sha", workflow + qualify)
        self.assertIn("    if: always()\n    needs: [macos, client, protected]", jobs)

    def test_hosted_suite_requires_its_report_even_when_other_evidence_exists(self) -> None:
        workflow = (CHECKS_WORKFLOW.parent / "qualify.yml").read_text()
        guard = workflow.split("- name: Require the suite report\n        run: ", 1)[
            1
        ].splitlines()[0]
        (self.artifacts / "protected-tools").mkdir()
        (self.artifacts / "protected-tools/tools-sha256.txt").write_text("tool digest")
        report = self.artifacts / "qualification/summary.json"
        report.parent.mkdir()
        for content, expected in ((None, 1), ("", 1), ('{"status":"passed"}', 0)):
            with self.subTest(content=content):
                if content is not None:
                    report.write_text(content)
                check = subprocess.run(
                    ["sh", "-c", guard], env={"RUNNER_TEMP": str(self.artifacts)}
                )
                self.assertEqual(check.returncode, expected)

    def test_linux_handoff_uses_the_retained_replay_and_executable(self) -> None:
        qualify = (CHECKS_WORKFLOW.parent / "qualify.yml").read_text()
        handoff = qualify.split("- uses: ./.github/actions/replay\n", 1)[1].split("\n      -", 1)[0]
        self.assertIn("if: inputs.suite == 'client'", handoff)
        self.assertIn("KUNA_BINARY: ${{ runner.temp }}/qualification/kuna", handoff)
        self.assertIn("source: ${{ runner.temp }}/qualification/replay.json", handoff)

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

    @unittest.skipUnless(shutil.which("jq"), "the hosted verdict runs with jq")
    def test_required_verdict_rejects_any_missing_or_unsuccessful_job(self) -> None:
        required = CHECKS_WORKFLOW.read_text().split("\n  required:\n", 1)[1]
        (predicate,) = re.findall(r"""^ +jq -e '([^'\n]+)' <<< "\$NEEDS_JSON"$""", required, re.M)
        healthy = {job: {"result": "success"} for job in ("macos", "client", "protected")}

        def check(results: dict[str, dict[str, str]], expected_exit: int) -> None:
            result = subprocess.run(
                ["jq", "-e", predicate], input=json.dumps(results), text=True, capture_output=True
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
