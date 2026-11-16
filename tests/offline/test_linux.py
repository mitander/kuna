"""Check single-journey dispatch, identities and failure propagation without Linux tools."""

import hashlib
import io
import json
import re
import subprocess
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import BinaryIO
from unittest.mock import patch

from kuna_tooling.cli import main
from kuna_tooling.ripgrep_profile import PreparedRipgrep
from kuna_tooling.run import QualificationRun, RunSummary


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

    def command(
        self, arguments: list[str], *, stdout: BinaryIO, **_options: object
    ) -> subprocess.CompletedProcess[bytes]:
        stdout.write(b"fixture output\n")
        return subprocess.CompletedProcess(arguments, 0)

    def test_prepare_once_and_check_before_passing_the_selected_work(self) -> None:
        for index, suites in enumerate(([], ["client"], ["bench"], ["protected"])):
            artifacts = self.artifacts / str(index)
            artifacts.mkdir()
            run = QualificationRun(self.root, artifacts, suites)
            checked: list[str] = []

            def verify(
                _artifacts: Path,
                _source: Path,
                summary: RunSummary,
                *,
                checked: list[str] = checked,
            ) -> None:
                checked.append(summary["status"])
                self.assertTrue(all(phase["status"] == "passed" for phase in summary["phases"]))

            with (
                patch.object(run, "identify_source"),
                patch("kuna_tooling.run.subprocess.run", side_effect=self.command) as commands,
                patch("kuna_tooling.verify_evidence.verify_assembled_data", side_effect=verify),
            ):
                run.execute()
            summary = json.loads((artifacts / "summary.json").read_text())
            expected = ["bootstrap", "setup", "ci", "native", "replay", "replay-again", "versions"]
            if suites == ["client"]:
                expected += ["client-clone", "client-identity", "client-prepare", "client-journey"]
            elif suites == ["bench"]:
                expected += ["benchmark"]
            elif suites == ["protected"]:
                expected += [
                    "client-clone",
                    "client-identity",
                    "client-prepare",
                    "protected-transport",
                    "protected-client",
                ]
            self.assertEqual([phase["name"] for phase in summary["phases"]], expected)
            self.assertEqual(checked, ["running"])
            self.assertEqual(summary["status"], "passed")
            self.assertEqual(summary["verification"]["status"], "passed")
            self.assertEqual(
                summary["binary_sha256"], hashlib.sha256(b"tested executable").hexdigest()
            )
            self.assertEqual((artifacts / "kuna").read_bytes(), b"tested executable")
            if suites == ["client"]:
                call = commands.call_args_list[-1]
                self.assertEqual(call.args[0][1:], ["-m", "kuna_tooling.client"])
                self.assertEqual(call.kwargs["cwd"], self.root / ".build/client-fixture")
                self.assertEqual(call.kwargs["env"]["KUNA_ARTIFACT_DIR"], str(artifacts / "client"))
                self.assertEqual(call.kwargs["env"]["RUSTUP_TOOLCHAIN"], "1.98.0")
                self.assertEqual(call.kwargs["env"]["KUNA_BINARY"], str(artifacts / "kuna"))
                self.assertEqual(
                    call.kwargs["env"]["KUNA_SOURCE_MANIFEST"], str(artifacts / "source-sha256.txt")
                )

    def test_protected_commands_keep_exact_binary_source_and_prepared_client(self) -> None:
        run = QualificationRun(self.root, self.artifacts, ["protected"])
        run.environment.update(
            KUNA_BINARY="/retained/kuna", KUNA_SOURCE_MANIFEST="/retained/source-sha256.txt"
        )
        profile = PreparedRipgrep(
            self.root / "selected-source", {"SCCACHE_BINARY": "/selected/sccache"}
        )
        with patch("kuna_tooling.run.subprocess.run", side_effect=self.command) as commands:
            run.suite("protected", profile)
        transport, client = commands.call_args_list
        self.assertEqual(
            transport.args[0][1:], [str(self.root / "tests/test_protected_access.py"), "-v"]
        )
        self.assertEqual(
            transport.kwargs["env"]["KUNA_ACCESS_RESULTS"],
            str(self.artifacts / "protected/transport"),
        )
        self.assertEqual(
            client.args[0][1:],
            [
                "-m",
                "kuna_tooling.protected_client",
                "--output",
                str(self.artifacts / "protected/client"),
            ],
        )
        self.assertEqual(client.kwargs["cwd"], profile.source_root)
        self.assertEqual(client.kwargs["env"]["SCCACHE_BINARY"], "/selected/sccache")
        for call in (transport, client):
            self.assertEqual(call.kwargs["env"]["KUNA_BINARY"], "/retained/kuna")
            self.assertEqual(
                call.kwargs["env"]["KUNA_SOURCE_MANIFEST"], "/retained/source-sha256.txt"
            )

    def test_profile_environment_is_scoped_to_client_not_benchmark(self) -> None:
        run = QualificationRun(self.root, self.artifacts, ["client"])
        profile = PreparedRipgrep(
            self.root / "selected-source",
            {"SCCACHE_BINARY": "/selected/sccache", "PROFILE_MARKER": "prepared"},
        )
        with patch("kuna_tooling.run.subprocess.run", side_effect=self.command) as commands:
            run.suite("client", profile)
            run.suite("bench", None)
        client, benchmark = commands.call_args_list
        self.assertEqual(client.kwargs["cwd"], profile.source_root)
        self.assertEqual(client.kwargs["env"]["SCCACHE_BINARY"], "/selected/sccache")
        self.assertNotIn("PROFILE_MARKER", benchmark.kwargs["env"])
        self.assertNotIn("PROFILE_MARKER", run.environment)

    def test_failure_cannot_complete_and_retains_command_observations(self) -> None:
        for failing in (
            "ci",
            "client-identity",
            "client-prepare",
            "client-journey",
            "verify",
            "verify-interrupted",
        ):
            artifacts = self.artifacts / failing
            artifacts.mkdir()
            run = QualificationRun(self.root, artifacts, ["client"])

            def command(
                arguments: list[str],
                *,
                stdout: BinaryIO,
                stderr: BinaryIO,
                run: QualificationRun = run,
                failing: str = failing,
                **options: object,
            ) -> subprocess.CompletedProcess[bytes]:
                if run.summary["phases"][-1]["name"] == failing:
                    stderr.write(b"independent failure marker\n")
                    raise subprocess.CalledProcessError(17, arguments)
                return self.command(arguments, stdout=stdout, **options)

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
                    if failing == "verify-interrupted"
                    else ValueError("incomplete observations"),
                ) as verify,
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(main(["qualify", "client", "--output", str(artifacts)]), 1)
            summary = json.loads((artifacts / "summary.json").read_text())
            self.assertEqual(summary["status"], "failed")
            if failing.startswith("verify"):
                self.assertEqual(summary["verification"]["status"], "failed")
                verify.assert_called_once()
            else:
                verify.assert_not_called()
                self.assertEqual(summary["phases"][-1]["name"], failing)
                self.assertEqual(
                    (artifacts / f"{failing}.log").read_bytes(), b"independent failure marker\n"
                )

    def test_replay_mismatch_stops_before_suites(self) -> None:
        run = QualificationRun(self.root, self.artifacts, [])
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
            (["qualify", "--output", "out"], []),
            (["qualify", "client", "--output", "out"], ["client"]),
            (["qualify", "protected", "--output", "out"], ["protected"]),
            (["experiment", "bench", "--output", "out"], ["bench"]),
        ):
            with patch("kuna_tooling.cli.run_selected", return_value=0) as selected:
                self.assertEqual(main(arguments), 0)
                self.assertEqual(selected.call_args.args[1:], (expected, Path("out")))
        for arguments in (
            ["qualify", "reuse"],
            ["qualify", "client", "reuse"],
            ["qualify", "client", "protected"],
            ["qualify", "history"],
            ["experiment", "history"],
            ["verify", "retained-results"],
        ):
            with (
                patch("kuna_tooling.cli.run_selected") as selected,
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as error,
            ):
                main([*arguments, "--output", "out"])
            self.assertEqual(error.exception.code, 2)
            selected.assert_not_called()

    def test_hosted_request_keeps_one_client_journey_and_full_benchmark(self) -> None:
        workflow = (Path(__file__).resolve().parents[2] / ".github/workflows/check.yml").read_text()
        self.assertEqual(
            re.findall(r"run: cargo xtask (.+) --output", workflow),
            ["qualify client", "experiment bench", "qualify protected"],
        )
        for lane in ("client", "bench", "protected"):
            self.assertIn(f"if: needs.selection.outputs.{lane} == 'true'", workflow)
        self.assertIn("needs: [check, selection, client, bench, protected]", workflow)
        self.assertIn("fetch-depth: 0", workflow)
        self.assertNotIn("ref: ${{ github.event.pull_request.head.sha", workflow)
        self.assertNotIn("cargo xtask verify", workflow)

    def test_source_manifest_contains_retained_owners_and_excludes_retired_files(self) -> None:
        root = Path(__file__).resolve().parents[2]
        run = QualificationRun(root, self.artifacts, [])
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
                "tests/kuna_tooling/client.py",
                "tests/kuna_tooling/client_evidence.py",
                "tests/kuna_tooling/client_command.py",
                "tests/kuna_tooling/protected_client.py",
                "tests/kuna_tooling/verify_evidence.py",
                "tests/offline/test_linux.py",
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
            self.assertEqual(digest, hashlib.sha256((root / path).read_bytes()).hexdigest())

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
        run = QualificationRun(self.root, self.artifacts, ["client"])
        with (
            patch.object(run, "identify_source"),
            patch("kuna_tooling.run.subprocess.run", side_effect=self.command),
            self.assertRaisesRegex(RuntimeError, "fixture already exists"),
        ):
            run.execute()
        self.assertEqual((fixture / "marker").read_text(), "owned elsewhere")


if __name__ == "__main__":
    unittest.main()
