"""Check assembled selection, isolation and failures without running Linux workloads."""

import hashlib
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import BinaryIO
from unittest.mock import patch

from kuna_tooling.cli import main
from kuna_tooling.history_inputs import Revision
from kuna_tooling.ripgrep_profile import PreparedRipgrep, prepare_revisions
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

        fixture_binary_path = self.root / "exact-binary"
        fixture_binary_path.write_bytes(b"tested executable")
        fixture_binary_path.chmod(0o755)
        (self.root / ".build/binary-path").write_text(str(fixture_binary_path))

    def fake_command(
        self, arguments: list[str], *, stdout: BinaryIO, **options: object
    ) -> subprocess.CompletedProcess[bytes]:
        stdout.write(b"fixture output\n")
        return subprocess.CompletedProcess(arguments, 0)

    def test_selected_suites_prepare_once_and_keep_full_workloads(self) -> None:
        # Expected inventories are independent of the runner's dispatch declarations.
        cases: list[tuple[list[str], list[str]]] = [
            ([], []),
            (["client"], ["client-trace", "client-direct"]),
            (["reuse"], ["reuse-workers", "reuse-direct"]),
            (
                ["client", "reuse"],
                ["client-trace", "client-direct", "reuse-workers"],
            ),
            (
                ["reuse", "client"],
                ["reuse-workers", "client-trace", "client-direct"],
            ),
            (["bench"], ["benchmark"]),
            (["history"], ["history-trace", "history-sweep"]),
        ]
        for index, (suites, selected_phases) in enumerate(cases):
            with self.subTest(suites=suites):
                artifacts = self.artifacts / str(index)
                artifacts.mkdir()
                run = QualificationRun(self.root, artifacts, suites)
                observations: list[str] = []

                def verify(
                    artifacts: Path,
                    source: Path,
                    summary: RunSummary,
                    observations: list[str] = observations,
                ) -> dict[str, str]:
                    observations.append(summary["status"])
                    self.assertTrue(all(p["status"] == "passed" for p in summary["phases"]))
                    return {"evidence": "consistent"}

                with (
                    patch.object(run, "identify_source"),
                    patch(
                        "kuna_tooling.run.subprocess.run", side_effect=self.fake_command
                    ) as commands,
                    patch("kuna_tooling.verify_evidence.verify_assembled_data", side_effect=verify),
                ):
                    run.execute()

                summary = json.loads((artifacts / "summary.json").read_text())
                expected = [
                    "bootstrap",
                    "setup",
                    "ci",
                    "native",
                    "replay",
                    "replay-again",
                    "versions",
                ]
                if any(suite != "bench" for suite in suites):
                    expected += ["client-clone", "client-identity", "client-prepare"]

                self.assertEqual([p["name"] for p in summary["phases"]], expected + selected_phases)
                self.assertEqual(summary["schema_version"], 3)
                self.assertEqual(summary["status"], "passed")
                self.assertEqual(summary["verification"]["status"], "passed")
                self.assertEqual(observations, ["running"])
                self.assertEqual(summary["suites"], suites)
                self.assertEqual(
                    summary["binary_sha256"], hashlib.sha256(b"tested executable").hexdigest()
                )
                self.assertEqual((artifacts / "kuna").read_bytes(), b"tested executable")
                self.assertTrue((artifacts / "kuna").stat().st_mode & 0o111)

                by_name = dict(
                    zip(expected + selected_phases, commands.call_args_list, strict=True)
                )
                for name in selected_phases:
                    if name == "benchmark":
                        expected_output = artifacts / "bench"
                    else:
                        suite = name.split("-", 1)[0]
                        expected_output = artifacts / suite
                        if name.endswith("-direct"):
                            expected_output /= "direct"
                        elif name == "history-sweep":
                            expected_output /= "history"
                    call = by_name[name]
                    self.assertEqual(call.kwargs["env"]["KUNA_ARTIFACT_DIR"], str(expected_output))
                    self.assertEqual(call.kwargs["env"]["KUNA_BINARY"], str(artifacts / "kuna"))
                    self.assertEqual(call.kwargs["env"]["PYTHONPATH"], str(self.root / "tests"))
                    module = {
                        "client-trace": "client",
                        "client-direct": "client",
                        "reuse-workers": "client_reuse",
                        "reuse-direct": "client",
                        "history-trace": "client",
                        "history-sweep": "client_history",
                        "benchmark": "benchmark",
                    }[name]
                    self.assertEqual(call.args[0][1:3], ["-m", "kuna_tooling." + module])
                    self.assertEqual(
                        call.kwargs["env"]["KUNA_SOURCE_MANIFEST"],
                        str(artifacts / "source-sha256.txt"),
                    )
                    if name != "benchmark":
                        self.assertEqual(call.kwargs["cwd"], self.root / ".build/client-fixture")
                        self.assertEqual(call.kwargs["env"]["RUSTUP_TOOLCHAIN"], "1.98.0")
                        self.assertEqual(call.kwargs["env"]["CARGO_BUILD_JOBS"], "4")
                        self.assertEqual(
                            call.kwargs["env"]["SCCACHE_BINARY"],
                            str(
                                self.root
                                / ".build/client-fixture/.cache-client-tools/sccache-v0.18.0-x86_64-unknown-linux-musl/sccache"
                            ),
                        )
                for name, repetitions in [
                    ("client-direct", "3"),
                    ("reuse-direct", "1"),
                    ("history-sweep", "2"),
                ]:
                    if name in by_name:
                        self.assertEqual(by_name[name].args[0][-2:], ["--repetitions", repetitions])
                direct_commands = [
                    call.args[0][3:]
                    for call in commands.call_args_list
                    if call.args[0][1:3] == ["-m", "kuna_tooling.client"]
                    and "direct" in call.args[0]
                ]
                if "client" in suites:
                    expected_direct_commands = [["--mode", "direct", "--repetitions", "3"]]
                elif suites == ["reuse"]:
                    expected_direct_commands = [["--mode", "direct", "--repetitions", "1"]]
                else:
                    expected_direct_commands = []
                self.assertEqual(direct_commands, expected_direct_commands)
                if "client-prepare" in by_name:
                    self.assertEqual(
                        by_name["client-prepare"].args[0],
                        ["bash", str(self.root / "tests/setup-client.sh")],
                    )

    def test_suites_consume_prepared_roots_and_environment_without_leaking_to_bench(self) -> None:
        run = QualificationRun(self.root, self.artifacts, ["client", "bench"])
        profile = PreparedRipgrep(
            self.root / "selected-source",
            {"SCCACHE_BINARY": "/selected/sccache", "PROFILE_MARKER": "prepared"},
        )
        with (
            patch.object(run, "identify_source"),
            patch("kuna_tooling.run.subprocess.run", side_effect=self.fake_command) as commands,
            patch("kuna_tooling.run.prepare_ripgrep", return_value=profile) as prepare,
            patch("kuna_tooling.verify_evidence.verify_assembled_data", return_value={}),
        ):
            run.execute()

        prepare.assert_called_once_with(self.root, self.artifacts, run.phase)
        by_name = dict(
            zip(
                [phase["name"] for phase in run.summary["phases"]],
                commands.call_args_list,
                strict=True,
            )
        )
        for name in ("client-trace", "client-direct"):
            self.assertEqual(by_name[name].kwargs["cwd"], self.root / "selected-source")
            self.assertEqual(by_name[name].kwargs["env"]["SCCACHE_BINARY"], "/selected/sccache")
            self.assertEqual(by_name[name].kwargs["env"]["PROFILE_MARKER"], "prepared")
            self.assertEqual(
                by_name[name].kwargs["env"]["KUNA_BINARY"], str(self.artifacts / "kuna")
            )
        self.assertEqual(by_name["benchmark"].kwargs["cwd"], self.root)
        self.assertNotIn("PROFILE_MARKER", by_name["benchmark"].kwargs["env"])
        self.assertNotIn("PROFILE_MARKER", run.environment)

    def test_source_manifest_includes_imported_tooling(self) -> None:
        root = Path(__file__).resolve().parent.parent
        run = QualificationRun(root, self.artifacts, [])

        run.identify_source()

        manifest = (self.artifacts / "source-sha256.txt").read_text()
        source_input_paths = {line.split("  ", 1)[1] for line in manifest.splitlines()}
        self.assertTrue(
            {
                "Cargo.toml",
                "Cargo.lock",
                ".cargo/config.toml",
                "rust-toolchain.toml",
                "dprint.json",
                "ruff.toml",
                "pyrightconfig.json",
                "crates/kuna-core/Cargo.toml",
                "crates/kuna-core/src/lib.rs",
                "crates/kuna-core/src/inspection.rs",
                "crates/kuna-engine/Cargo.toml",
                "crates/kuna-engine/src/lib.rs",
                "crates/kuna-engine/src/write.rs",
                "crates/kuna-engine/src/inspection.rs",
                "crates/kuna-engine/src/metadata.rs",
                "crates/kuna-server/Cargo.toml",
                "crates/kuna-server/build.rs",
                "crates/kuna-server/src/main.rs",
                "crates/kuna-server/src/snapshots/cancel_reuse.json",
                "xtask/src/main.rs",
                "xtask/src/tools.rs",
                "tests/test_server.py",
                "tests/tooling.py",
                "tests/kuna_tooling/__init__.py",
                "tests/kuna_tooling/run.py",
                "tests/kuna_tooling/server.py",
                "tests/kuna_tooling/client_history.py",
                "tests/kuna_tooling/client_command.py",
                "tests/kuna_tooling/sccache.py",
                "tests/kuna_tooling/client_fixture.py",
                "tests/kuna_tooling/compiler_probe.py",
                "tests/kuna_tooling/ripgrep.py",
                "tests/kuna_tooling/ripgrep_profile.py",
                "tests/kuna_tooling/measurement.py",
                "tests/kuna_tooling/verify_evidence.py",
            }.issubset(source_input_paths)
        )
        self.assertNotIn("build.rs", source_input_paths)
        self.assertNotIn("rustfmt-nightly.toml", source_input_paths)
        self.assertNotIn("xtask/dprint-exec.json", source_input_paths)

        for line in manifest.splitlines():
            observed_sha256, relative = line.split("  ", 1)
            self.assertEqual(
                observed_sha256, hashlib.sha256((root / relative).read_bytes()).hexdigest()
            )
        self.assertEqual(
            run.summary.get("source_manifest_sha256"), hashlib.sha256(manifest.encode()).hexdigest()
        )

    def test_failure_stops_run_and_retains_evidence(self) -> None:
        for failing_phase in (
            "ci",
            "client-identity",
            "client-prepare",
            "client-trace",
            "client-direct",
            "reuse-workers",
            "verify",
            "verify-interrupted",
        ):
            with self.subTest(phase=failing_phase):
                artifacts = self.artifacts / failing_phase
                artifacts.mkdir()
                run = QualificationRun(self.root, artifacts, ["client", "reuse"])

                def command(
                    arguments: list[str],
                    *,
                    stdout: BinaryIO,
                    stderr: BinaryIO,
                    run: QualificationRun = run,
                    failing_phase: str = failing_phase,
                    **options: object,
                ) -> subprocess.CompletedProcess[bytes]:
                    if run.summary["phases"][-1]["name"] == failing_phase:
                        stderr.write(b"independent failure marker\n")
                        raise subprocess.CalledProcessError(17, arguments)
                    return self.fake_command(arguments, stdout=stdout, **options)

                with (
                    patch("kuna_tooling.cli.ROOT", self.root),
                    patch("kuna_tooling.cli.platform.system", return_value="Linux"),
                    patch("kuna_tooling.cli.platform.machine", return_value="x86_64"),
                    patch("kuna_tooling.cli.QualificationRun", return_value=run),
                    patch.object(run, "identify_source"),
                    patch("kuna_tooling.run.subprocess.run", side_effect=command),
                    patch(
                        "kuna_tooling.verify_evidence.verify_assembled_data",
                        side_effect=(
                            KeyboardInterrupt()
                            if failing_phase == "verify-interrupted"
                            else ValueError("incomplete observations")
                        ),
                    ) as verify,
                    redirect_stderr(io.StringIO()),
                ):
                    self.assertEqual(
                        main(["qualify", "client", "reuse", "--output", str(artifacts)]), 1
                    )

                summary = json.loads((artifacts / "summary.json").read_text())
                self.assertEqual(summary["status"], "failed")
                if failing_phase.startswith("verify"):
                    self.assertEqual(summary["verification"]["status"], "failed")
                    verify.assert_called_once()
                else:
                    self.assertEqual(summary["phases"][-1]["name"], failing_phase)
                    self.assertEqual(summary["phases"][-1]["status"], "failed")
                    self.assertEqual(
                        (artifacts / f"{failing_phase}.log").read_bytes(),
                        b"independent failure marker\n",
                    )
                    verify.assert_not_called()

    def test_replay_mismatch_cannot_report_success(self) -> None:
        run = QualificationRun(self.root, self.artifacts, [])
        captures = iter([b"first observation\n", b"different observation\n"])

        def command(
            arguments: list[str], *, stdout: BinaryIO, **options: object
        ) -> subprocess.CompletedProcess[bytes]:
            if "explore" in arguments:
                stdout.write(next(captures))
            return subprocess.CompletedProcess(arguments, 0)

        with (
            patch.object(run, "identify_source"),
            patch("kuna_tooling.run.subprocess.run", side_effect=command),
            self.assertRaisesRegex(RuntimeError, "exact-binary replay differs"),
        ):
            run.execute()

        self.assertEqual(run.summary["status"], "running")
        self.assertNotIn("versions", [p["name"] for p in run.summary["phases"]])
        self.assertEqual((self.artifacts / "replay.json").read_bytes(), b"first observation\n")
        self.assertEqual(
            (self.artifacts / "replay-again.json").read_bytes(), b"different observation\n"
        )

    def test_cli_separates_conformance_from_experiments(self) -> None:
        for arguments, expected in [
            (["qualify", "--output", "out"], []),
            (["qualify", "client", "--output", "out"], ["client"]),
            (["qualify", "reuse", "--output", "out"], ["reuse"]),
            (["qualify", "client", "reuse", "--output", "out"], ["client", "reuse"]),
            (["qualify", "reuse", "client", "--output", "out"], ["reuse", "client"]),
            (["experiment", "history", "--output", "out"], ["history"]),
        ]:
            with patch("kuna_tooling.cli.run_selected", return_value=0) as selected:
                self.assertEqual(main(arguments), 0)
                self.assertEqual(selected.call_args.args[1:], (expected, Path("out")))

        for arguments in (
            ["qualify", "history", "--output", "out"],
            ["qualify", "client", "client", "--output", "out"],
            ["experiment", "comparison-baseline", "--output", "out"],
            ["experiment", "comparison-all", "--output", "out"],
        ):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                main(arguments)
            self.assertEqual(error.exception.code, 2)

    def test_nonempty_artifacts_and_existing_fixture_are_preserved(self) -> None:
        marker = self.artifacts / "summary.json"
        marker.write_text("retained evidence")

        with (
            patch("kuna_tooling.cli.platform.system", return_value="Linux"),
            patch("kuna_tooling.cli.platform.machine", return_value="x86_64"),
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as error,
        ):
            main(["qualify", "--output", str(self.artifacts)])

        self.assertEqual(error.exception.code, 2)
        self.assertEqual(marker.read_text(), "retained evidence")

        fixture = self.root / ".build/client-fixture"
        fixture.mkdir()
        (fixture / "marker").write_text("owned elsewhere")
        run = QualificationRun(self.root, self.artifacts, ["reuse"])

        with (
            patch.object(run, "identify_source"),
            patch("kuna_tooling.run.subprocess.run", side_effect=self.fake_command),
            self.assertRaisesRegex(RuntimeError, "client fixture already exists"),
        ):
            run.execute()

        self.assertEqual((fixture / "marker").read_text(), "owned elsewhere")


class ProfilePreparationTests(unittest.TestCase):
    def test_history_preparation_uses_the_selected_root_for_every_revision(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "selected-source"
            evidence = root / "evidence"
            source.mkdir()
            evidence.mkdir()
            (source / "Cargo.lock").write_bytes(b"selected lockfile")
            lockfile_sha256 = hashlib.sha256(b"selected lockfile").hexdigest()
            revisions = [
                Revision("a", "commit-a", lockfile_sha256),
                Revision("b", "commit-b", lockfile_sha256),
            ]
            with patch("kuna_tooling.ripgrep_profile.subprocess.run") as commands:
                prepare_revisions(source, evidence, revisions)

            self.assertEqual(
                [call.args[0] for call in commands.call_args_list],
                [
                    ["git", "diff", "--exit-code"],
                    ["git", "diff", "--cached", "--exit-code"],
                    ["git", "fetch", "--quiet", "--depth", "1", "origin", "commit-a"],
                    ["git", "checkout", "--quiet", "--detach", "commit-a"],
                    ["cargo", "fetch", "--locked"],
                    ["git", "fetch", "--quiet", "--depth", "1", "origin", "commit-b"],
                    ["git", "checkout", "--quiet", "--detach", "commit-b"],
                    ["cargo", "fetch", "--locked"],
                ],
            )
            self.assertTrue(
                all(
                    call.kwargs["cwd"] == source and call.kwargs["check"]
                    for call in commands.call_args_list
                )
            )
            self.assertEqual(
                {path.name for path in evidence.iterdir()}, {"fetch-a.log", "fetch-b.log"}
            )

    def test_history_preparation_stops_before_fetching_dependencies_for_wrong_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            evidence = root / "evidence"
            source.mkdir()
            evidence.mkdir()
            (source / "Cargo.lock").write_bytes(b"wrong input")
            revisions = [Revision("a", "commit-a", "a" * 64)]
            with (
                patch("kuna_tooling.ripgrep_profile.subprocess.run") as commands,
                self.assertRaisesRegex(RuntimeError, "lockfile identity differs"),
            ):
                prepare_revisions(source, evidence, revisions)
            self.assertEqual(len(commands.call_args_list), 4)
            self.assertFalse(any(call.args[0][0] == "cargo" for call in commands.call_args_list))
            self.assertEqual((source / "Cargo.lock").read_bytes(), b"wrong input")

            with (
                patch(
                    "kuna_tooling.ripgrep_profile.subprocess.run",
                    side_effect=subprocess.CalledProcessError(1, ["git", "diff"]),
                ) as commands,
                self.assertRaises(subprocess.CalledProcessError),
            ):
                prepare_revisions(source, evidence, revisions)
            commands.assert_called_once_with(["git", "diff", "--exit-code"], cwd=source, check=True)


if __name__ == "__main__":
    unittest.main()
