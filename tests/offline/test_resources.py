"""Observe dependent roots across successful, failed and interrupted client cleanup."""

import io
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

import test_access_permissions
import test_server
from kuna_tooling.benchmark import campaign as http_benchmark
from kuna_tooling.resources import FixtureResources
from kuna_tooling.server import Daemon


class FixtureResourceTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def _start_child(self) -> subprocess.Popen[bytes]:
        process = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        def reap_child() -> None:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)

        self.addCleanup(reap_child)
        return process

    def test_unresolved_retirement_keeps_roots_and_attempts_other_cleanup(self) -> None:
        process = self._start_child()
        resources = FixtureResources()
        events: list[str] = []

        def unresolved() -> None:
            events.append("unresolved")
            raise RuntimeError("retirement unresolved")

        root: Path | None = None
        with (
            redirect_stderr(io.StringIO()) as errors,
            self.assertRaisesRegex(RuntimeError, "retirement unresolved"),
        ):
            with resources:
                root = resources.directory(prefix="client-", parent=self.root)
                (root / "shutdown-path").write_bytes(b"owned endpoint")
                resources.callback(lambda: events.append("independent"))
                resources.callback(unresolved)

        if root is None:
            self.fail("client workspace was not created")
        self.assertIn(str(root), errors.getvalue())
        self.assertEqual(events, ["unresolved", "independent"])
        self.assertIsNone(process.poll())
        self.assertEqual((root / "shutdown-path").read_bytes(), b"owned endpoint")
        with self.assertRaisesRegex(RuntimeError, "cannot be reused"), resources:
            self.fail("an unresolved resource scope was reused")
        self.assertTrue(root.is_dir())

    def test_closed_stderr_preserves_cleanup_error_and_retained_root(self) -> None:
        resources = FixtureResources()
        root = resources.directory(prefix="owned-", parent=self.root)
        errors = io.StringIO()
        errors.close()
        with (
            redirect_stderr(errors),
            patch("kuna_tooling.resources.shutil.rmtree", side_effect=PermissionError("denied")),
            self.assertRaisesRegex(PermissionError, "denied"),
        ):
            resources.close()
        self.assertTrue(root.is_dir())
        resources.close()
        self.assertFalse(root.exists())

    def test_scenario_failure_removes_roots_only_after_proven_retirement(self) -> None:
        process = self._start_child()
        root: Path | None = None
        with self.assertRaisesRegex(ValueError, "scenario failed"):
            with FixtureResources() as resources:
                root = resources.directory(prefix="client-", parent=self.root)

                def retire(root: Path = root) -> None:
                    self.assertTrue(root.is_dir())
                    process.terminate()
                    process.wait(timeout=5)

                resources.callback(retire)
                raise ValueError("scenario failed")

        if root is None:
            self.fail("client workspace was not created")
        self.assertIsNotNone(process.poll())
        self.assertFalse(root.exists())

    def test_success_retires_every_resource_before_removing_any_root(self) -> None:
        with FixtureResources() as resources:
            roots = [
                resources.directory(prefix=name, parent=self.root) for name in ("work-", "socket-")
            ]
            events: list[str] = []

            def retire(name: str) -> None:
                self.assertTrue(all(root.is_dir() for root in roots))
                events.append(name)

            resources.callback(lambda: retire("first"))
            resources.callback(lambda: retire("second"))

        self.assertEqual(events, ["second", "first"])
        self.assertTrue(all(not root.exists() for root in roots))

    def test_retry_repeats_final_redaction_after_previously_unresolved_work(self) -> None:
        resources = FixtureResources()
        root = resources.directory(prefix="retry-", parent=self.root)
        should_fail_retirement = True
        events: list[str] = []

        def retire() -> None:
            events.append("retire")
            if should_fail_retirement:
                raise RuntimeError("still running")

        resources.callback(lambda: events.append("redact"))
        resources.callback(retire)
        with (
            redirect_stderr(io.StringIO()) as errors,
            self.assertRaisesRegex(RuntimeError, "still running"),
        ):
            resources.close()
        self.assertIn(str(root), errors.getvalue())
        self.assertTrue(root.is_dir())

        should_fail_retirement = False
        resources.close()
        self.assertEqual(events, ["retire", "redact", "retire", "redact"])
        self.assertFalse(root.exists())

    def test_failed_root_removal_still_removes_independent_roots_and_can_retry(self) -> None:
        resources = FixtureResources()
        roots = [resources.directory(prefix="owned-", parent=self.root) for _ in range(2)]
        remove_tree = shutil.rmtree
        failed_root: Path | None = None

        def fail_first_removal(root: Path) -> None:
            nonlocal failed_root
            if failed_root is None:
                failed_root = root
                raise PermissionError("root removal failed")
            remove_tree(root)

        with (
            redirect_stderr(io.StringIO()) as errors,
            patch("kuna_tooling.resources.shutil.rmtree", side_effect=fail_first_removal),
            self.assertRaisesRegex(PermissionError, "root removal failed"),
        ):
            resources.close()
        self.assertEqual([root for root in roots if root.exists()], [failed_root])
        self.assertIn("fixture cleanup", errors.getvalue())
        self.assertIn(f"retained root: {failed_root}", errors.getvalue())
        self.assertEqual(errors.getvalue().count("retained root:"), 1)

        resources.close()
        self.assertFalse(any(root.exists() for root in roots))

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
                        with (
                            patch.object(Daemon, "stop", side_effect=RuntimeError("reap failed")),
                            redirect_stderr(io.StringIO()) as errors,
                        ):
                            case.run(result)
                        self.assertIn(str(case.root), errors.getvalue())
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
                patch(
                    "kuna_tooling.benchmark.campaign.capture",
                    side_effect=ValueError("scenario failed"),
                ),
                redirect_stderr(io.StringIO()) as errors,
                self.assertRaisesRegex(RuntimeError, "reap failed"),
            ):
                http_benchmark.benchmark(self.root)
            self.assertEqual(len(daemons), 1)
            daemon = daemons[0]
            self.assertIn(str(daemon.root), errors.getvalue())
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
        process = self._start_child()
        root: Path | None = None
        try:
            with (
                redirect_stderr(io.StringIO()) as errors,
                self.assertRaisesRegex(RuntimeError, "processes did not retire"),
            ):
                with test_access_permissions.permission_workspace([process]) as root:
                    (root / "shutdown-path").write_bytes(b"owned endpoint")
            if root is None:
                self.fail("permission workspace was not created")
            self.assertIsNone(process.poll())
            self.assertEqual(
                errors.getvalue(),
                f"failed   permission fixture retirement\n  retained root: {root}\n",
            )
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
