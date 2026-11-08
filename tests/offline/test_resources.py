"""Observe dependent roots across successful, failed and interrupted client cleanup."""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_access_permissions
import test_server
from kuna_tooling import benchmark as http_benchmark
from kuna_tooling.resources import FixtureResources
from kuna_tooling.server import Daemon


class FixtureResourceTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def process(self) -> subprocess.Popen[bytes]:
        process = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        def cleanup() -> None:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)

        self.addCleanup(cleanup)
        return process

    def test_unresolved_retirement_keeps_roots_and_attempts_other_cleanup(self) -> None:
        process = self.process()
        scope = FixtureResources()
        events: list[str] = []

        def unresolved() -> None:
            events.append("unresolved")
            raise RuntimeError("retirement unresolved")

        root: Path | None = None
        with self.assertRaisesRegex(RuntimeError, "retirement unresolved"):
            with scope:
                root = scope.directory(prefix="client-", parent=self.root)
                (root / "shutdown-path").write_bytes(b"owned endpoint")
                scope.callback(lambda: events.append("independent"))
                scope.callback(unresolved)
        if root is None:
            self.fail("client workspace was not created")
        self.assertEqual(events, ["unresolved", "independent"])
        self.assertIsNone(process.poll())
        self.assertEqual((root / "shutdown-path").read_bytes(), b"owned endpoint")
        with self.assertRaisesRegex(RuntimeError, "cannot be reused"), scope:
            self.fail("an unresolved resource scope was reused")
        self.assertTrue(root.is_dir())

    def test_scenario_failure_removes_roots_only_after_proven_retirement(self) -> None:
        process = self.process()
        root: Path | None = None
        with self.assertRaisesRegex(ValueError, "scenario failed"):
            with FixtureResources() as scope:
                root = scope.directory(prefix="client-", parent=self.root)

                def retire(root: Path = root) -> None:
                    self.assertTrue(root.is_dir())
                    process.terminate()
                    process.wait(timeout=5)

                scope.callback(retire)
                raise ValueError("scenario failed")
        if root is None:
            self.fail("client workspace was not created")
        self.assertIsNotNone(process.poll())
        self.assertFalse(root.exists())

    def test_success_retires_every_resource_before_removing_any_root(self) -> None:
        with FixtureResources() as scope:
            roots = [
                scope.directory(prefix=name, parent=self.root) for name in ("work-", "socket-")
            ]
            events: list[str] = []

            def retire(name: str) -> None:
                self.assertTrue(all(root.is_dir() for root in roots))
                events.append(name)

            scope.callback(lambda: retire("first"))
            scope.callback(lambda: retire("second"))
        self.assertEqual(events, ["second", "first"])
        self.assertTrue(all(not root.exists() for root in roots))

    def test_retry_repeats_final_redaction_after_previously_unresolved_work(self) -> None:
        resources = FixtureResources()
        root = resources.directory(prefix="retry-", parent=self.root)
        pending = True
        events: list[str] = []

        def retire() -> None:
            events.append("retire")
            if pending:
                raise RuntimeError("still running")

        resources.callback(lambda: events.append("redact"))
        resources.callback(retire)
        with self.assertRaisesRegex(RuntimeError, "still running"):
            resources.close()
        self.assertTrue(root.is_dir())
        pending = False
        resources.close()
        self.assertEqual(events, ["retire", "redact", "retire", "redact"])
        self.assertFalse(root.exists())

    def test_failed_root_removal_still_removes_independent_roots_and_can_retry(self) -> None:
        resources = FixtureResources()
        removable = resources.directory(prefix="removable-", parent=self.root)
        retained = resources.directory(prefix="retained-", parent=self.root)
        remove = shutil.rmtree
        attempted: list[Path] = []

        def fail_one(root: Path) -> None:
            attempted.append(root)
            if root == retained:
                raise PermissionError("root removal failed")
            remove(root)

        with (
            patch("kuna_tooling.resources.shutil.rmtree", side_effect=fail_one),
            self.assertRaisesRegex(PermissionError, "root removal failed"),
        ):
            resources.close()
        self.assertEqual(attempted, [retained, removable])
        self.assertTrue(retained.is_dir())
        self.assertFalse(removable.exists())
        resources.close()
        self.assertFalse(retained.exists())

    def test_native_composition_retains_its_live_child_root_after_cleanup_failure(self) -> None:
        for unresolved in (False, True):
            case = test_server.NativeServerTests("test_same_key_uploads_conflict_until_publication")
            result = unittest.TestResult()

            def start(daemon: Daemon) -> None:
                daemon.process = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(30)"], cwd=daemon.root
                )

            try:
                with (
                    self.subTest(unresolved=unresolved),
                    patch("kuna_tooling.server.unused_port", return_value=12345),
                    patch.object(Daemon, "start", start),
                    patch.object(
                        case,
                        "test_same_key_uploads_conflict_until_publication",
                        side_effect=ValueError("scenario failed"),
                    ),
                ):
                    if unresolved:
                        with patch.object(Daemon, "stop", side_effect=RuntimeError("reap failed")):
                            case.run(result)
                    else:
                        case.run(result)
                self.assertEqual(len(result.errors), 2 if unresolved else 1)
                self.assertEqual(case.root.exists(), unresolved)
                if unresolved:
                    self.assertIsNotNone(case.daemon.process)
                    if case.daemon.process is None:
                        self.fail("owned child disappeared")
                    self.assertIsNone(case.daemon.process.poll())
            finally:
                case.daemon.stop(crash=True)
                case.resources.close()

    def test_benchmark_composition_retains_roots_after_failed_daemon_retirement(self) -> None:
        daemons: list[Daemon] = []

        def start(daemon: Daemon) -> None:
            daemons.append(daemon)
            daemon.process = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"], cwd=daemon.root
            )

        try:
            with (
                patch("kuna_tooling.server.unused_port", return_value=12345),
                patch.object(Daemon, "start", start),
                patch.object(Daemon, "stop", side_effect=RuntimeError("reap failed")),
                patch("kuna_tooling.benchmark.capture", side_effect=ValueError("scenario failed")),
                self.assertRaisesRegex(RuntimeError, "reap failed"),
            ):
                http_benchmark.benchmark(self.root)
            self.assertEqual(len(daemons), 1)
            daemon = daemons[0]
            self.assertTrue(daemon.root.is_dir())
            if daemon.process is None:
                self.fail("owned child disappeared")
            self.assertIsNone(daemon.process.poll())
        finally:
            for daemon in daemons:
                daemon.stop(crash=True)
                # This failed command has ended. Its retained root is now independently settled.
                shutil.rmtree(daemon.root)

    def test_standalone_permission_workspace_requires_observed_child_retirement(self) -> None:
        process = self.process()
        root: Path | None = None
        try:
            with self.assertRaisesRegex(RuntimeError, "processes did not retire"):
                with test_access_permissions.permission_workspace([process]) as root:
                    (root / "shutdown-path").write_bytes(b"owned endpoint")
            if root is None:
                self.fail("permission workspace was not created")
            self.assertIsNone(process.poll())
            self.assertEqual((root / "shutdown-path").read_bytes(), b"owned endpoint")
        finally:
            process.terminate()
            process.wait(timeout=5)
            if root is not None:
                shutil.rmtree(root)

        with self.assertRaisesRegex(ValueError, "scenario failed"):
            with test_access_permissions.permission_workspace([process]) as root:
                raise ValueError("scenario failed")
        if root is None:
            self.fail("permission workspace was not created")
        self.assertFalse(root.exists())


if __name__ == "__main__":
    unittest.main()
