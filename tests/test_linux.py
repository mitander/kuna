"""Test the runner's saved results. Fake commands don't test Linux or the application itself."""

import hashlib
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from linux import LinuxRun, main


class LinuxRunTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(io.StringIO()))

    def test_lanes_and_binary_identity(self):
        for lane, expensive in [
            ("fast", []),
            ("client", ["client-clone", "client-identity", "client"]),
            ("bench", ["benchmark"]),
            ("history", ["client-clone", "client-identity", "client"]),
            ("reuse", ["client-clone", "client-identity", "client"]),
            ("comparison-baseline", ["client-clone", "client-identity", "client"]),
            ("comparison-all", ["client-clone", "client-identity", "client"]),
            ("all", ["client-clone", "client-identity", "client", "benchmark"]),
        ]:
            with self.subTest(lane=lane), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                artifacts = root / "artifacts"
                artifacts.mkdir()
                (root / ".build").mkdir()
                binary = root / "exact-binary"
                binary.write_bytes(b"tested executable")
                (root / ".build/binary-path").write_text(str(binary))
                run = LinuxRun(root, artifacts, lane)

                def command(arguments, **options):
                    options["stdout"].write(b"fixture output\n")
                    return subprocess.CompletedProcess(arguments, 0)

                with (
                    patch.object(run, "identify_source"),
                    patch("linux.subprocess.run", side_effect=command) as commands,
                    patch.dict("os.environ"),
                ):
                    run.execute()
                summary = json.loads((artifacts / "summary.json").read_text())
                self.assertEqual(summary["status"], "passed")
                self.assertEqual(
                    [phase["name"] for phase in summary["phases"]],
                    [
                        "bootstrap",
                        "setup",
                        "ci",
                        "native",
                        "replay",
                        "replay-again",
                        "versions",
                        *expensive,
                    ],
                )
                self.assertTrue(all(phase["status"] == "passed" for phase in summary["phases"]))
                self.assertEqual(
                    summary["binary_sha256"], hashlib.sha256(b"tested executable").hexdigest()
                )
                self.assertEqual((artifacts / "kuna").read_bytes(), b"tested executable")
                if lane in ("history", "reuse", "comparison-baseline", "comparison-all"):
                    self.assertIn(
                        ["bash", str(root / "tests/setup-client.sh"), lane],
                        [call.args[0] for call in commands.call_args_list],
                    )

    def test_source_manifest_covers_product_packages_and_build_configuration(self):
        root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as directory:
            artifacts = Path(directory)
            run = LinuxRun(root, artifacts, "fast")
            run.identify_source()
            manifest = (artifacts / "source-sha256.txt").read_text()
            paths = {line.split("  ", 1)[1] for line in manifest.splitlines()}
            self.assertTrue(
                {
                    "Cargo.toml",
                    "Cargo.lock",
                    ".cargo/config.toml",
                    "rust-toolchain.toml",
                    "dprint.json",
                    "crates/kuna-core/Cargo.toml",
                    "crates/kuna-core/src/lib.rs",
                    "crates/kuna-core/src/inspection.rs",
                    "crates/kuna-server/Cargo.toml",
                    "crates/kuna-server/build.rs",
                    "crates/kuna-server/src/main.rs",
                    "crates/kuna-server/src/snapshots/cancel_reuse.json",
                    "xtask/src/main.rs",
                    "xtask/dprint-exec.json",
                    "tests/test_server.py",
                    "tests/client_history.py",
                }.issubset(paths)
            )
            self.assertNotIn("build.rs", paths)
            self.assertFalse(any(path.startswith("src/") for path in paths))
            for line in manifest.splitlines():
                observed_sha256, relative_path = line.split("  ", 1)
                with self.subTest(path=relative_path):
                    self.assertEqual(
                        observed_sha256,
                        hashlib.sha256((root / relative_path).read_bytes()).hexdigest(),
                    )
            self.assertEqual(
                run.summary["source_manifest_sha256"],
                hashlib.sha256(manifest.encode()).hexdigest(),
            )

    def test_failed_phase_retains_log_and_stops_before_native(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = LinuxRun(root, root, "fast")

            def command(arguments, **options):
                if arguments == ["cargo", "xtask", "ci"]:
                    options["stderr"].write(b"independent failure marker\n")
                    raise subprocess.CalledProcessError(17, arguments)
                return subprocess.CompletedProcess(arguments, 0)

            with (
                patch.object(run, "identify_source"),
                patch("linux.subprocess.run", side_effect=command),
                self.assertRaises(subprocess.CalledProcessError),
            ):
                run.execute()
            summary = json.loads((root / "summary.json").read_text())
            self.assertEqual(summary["status"], "failed")
            self.assertEqual(
                [phase["name"] for phase in summary["phases"]], ["bootstrap", "setup", "ci"]
            )
            self.assertEqual(summary["phases"][-1]["status"], "failed")
            self.assertEqual((root / "ci.log").read_bytes(), b"independent failure marker\n")

    def test_replay_mismatch_cannot_report_success(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".build").mkdir()
            binary = root / "exact-binary"
            binary.write_bytes(b"tested executable")
            (root / ".build/binary-path").write_text(str(binary))
            artifacts = root / "artifacts"
            captures = iter([b"first observation\n", b"different observation\n"])

            def command(arguments, **options):
                if arguments == [str(binary), "explore", "--seed", "7", "--events", "1000"]:
                    options["stdout"].write(next(captures))
                return subprocess.CompletedProcess(arguments, 0)

            with (
                patch("linux.ROOT", root),
                patch("linux.platform.system", return_value="Linux"),
                patch("linux.platform.machine", return_value="x86_64"),
                patch.dict("os.environ", {"KUNA_ARTIFACT_DIR": str(artifacts)}),
                patch("sys.argv", ["linux.py", "fast"]),
                patch.object(LinuxRun, "identify_source"),
                patch("linux.subprocess.run", side_effect=command),
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(main(), 1)
            summary = json.loads((artifacts / "summary.json").read_text())
            self.assertEqual(summary["status"], "failed")
            self.assertEqual(summary["error"], "exact-binary replay differs")
            self.assertNotIn("versions", [phase["name"] for phase in summary["phases"]])
            self.assertEqual((artifacts / "replay.json").read_bytes(), b"first observation\n")
            self.assertEqual(
                (artifacts / "replay-again.json").read_bytes(), b"different observation\n"
            )

    def test_nonempty_artifacts_are_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "summary.json"
            marker.write_text("retained evidence")
            with (
                patch("linux.platform.system", return_value="Linux"),
                patch("linux.platform.machine", return_value="x86_64"),
                patch.dict("os.environ", {"KUNA_ARTIFACT_DIR": directory}),
                patch("sys.argv", ["linux.py", "fast"]),
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as error,
            ):
                main()
            self.assertEqual(error.exception.code, 2)
            self.assertEqual(marker.read_text(), "retained evidence")


if __name__ == "__main__":
    unittest.main()
