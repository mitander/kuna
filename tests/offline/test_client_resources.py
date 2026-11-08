"""Observe dependent roots across successful, failed and interrupted client cleanup."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from kuna_tooling.client_fixture import ClientResources


class ClientResourceTests(unittest.TestCase):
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
        scope = ClientResources()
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
            with ClientResources() as scope:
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
        with ClientResources() as scope:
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


if __name__ == "__main__":
    unittest.main()
