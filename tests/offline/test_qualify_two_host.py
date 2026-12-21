"""Exercise local dispatch with an inert driver, never a guest or network endpoint."""

import hashlib
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import qualify_two_host


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class TwoHostDispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        cleanup = ExitStack()
        self.addCleanup(cleanup.close)
        self.root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        self.console = cleanup.enter_context(redirect_stdout(io.StringIO()))
        self.recipe = self.root / "recipe"
        self.recipe.mkdir()
        self.output = self.root / "new-run"
        self.control = {
            "archive_sha256": sha(b"frozen candidate"),
            "workload_sha256": sha(b"schedule"),
            "observer_bundle_sha256": sha(b"guest observer"),
        }
        self.result = {
            "archive_sha256": self.control["archive_sha256"],
            "workload_sha256": self.control["workload_sha256"],
            "windows": [
                {"window": f"{i}-{p}", "successes": 1200, "retention": 16}
                for i in range(3)
                for p in ("byte", "entry")
            ],
        }
        for name, data in {
            "kuna-linux-x86_64.tar.gz": b"frozen candidate",
            "observer.zip": b"guest observer",
            "workload-control.json": b"schedule",
            "control-identity.json": json.dumps(self.control).encode(),
        }.items():
            (self.recipe / name).write_bytes(data)

    def freeze(self, exit_code: int = 0) -> str:
        driver = f"from pathlib import Path\nPath('campaign-reconciliation.json').write_text({json.dumps(self.result)!r})\nraise SystemExit({exit_code})\n"
        (self.recipe / "run-campaign.py").write_text(driver)
        manifest = self.recipe / "observer-sources.json"
        files = {
            path.name: sha(path.read_bytes()) for path in self.recipe.iterdir() if path != manifest
        }
        manifest.write_text(json.dumps(files))
        return sha(manifest.read_bytes())

    def test_check_does_not_dispatch_or_create_output(self) -> None:
        expected = self.freeze()
        with patch.object(subprocess, "run", side_effect=AssertionError("unexpected dispatch")):
            qualify_two_host.qualify(self.recipe, expected, output=None)
        self.assertEqual(list(self.root.iterdir()), [self.recipe])
        output = self.console.getvalue()
        self.assertIn("recipe verified", output)
        self.assertIn(f"recipe: {expected}", output)
        self.assertIn(f"archive: {sha(b'frozen candidate')}", output)

    def test_run_uses_only_frozen_files_and_refuses_existing_output(self) -> None:
        expected = self.freeze()
        (self.recipe / "guest-state.json").write_text("retained state")
        qualify_two_host.qualify(self.recipe, expected, output=self.output)
        self.assertEqual(
            json.loads((self.output / "campaign-reconciliation.json").read_bytes()), self.result
        )
        self.assertFalse((self.output / "guest-state.json").exists())
        self.assertTrue(
            self.console.getvalue().startswith(
                "running  two-host qualification  private directory: "
            )
        )
        self.assertIn(
            "passed   two-host qualification  6 windows verified", self.console.getvalue()
        )
        with self.assertRaises(FileExistsError):
            qualify_two_host.qualify(self.recipe, expected, output=self.output)

    def test_changed_input_or_unmatched_control_cannot_start(self) -> None:
        expected = self.freeze()
        (self.recipe / "kuna-linux-x86_64.tar.gz").write_bytes(b"old archive")
        with patch.object(subprocess, "run", side_effect=AssertionError("unexpected dispatch")):
            with self.assertRaisesRegex(ValueError, "input differs"):
                qualify_two_host.qualify(self.recipe, expected, output=self.output)
            with self.assertRaisesRegex(ValueError, "loopback control"):
                qualify_two_host.qualify(self.recipe, self.freeze(), output=self.root / "unmatched")
            with self.assertRaisesRegex(ValueError, "manifest digest"):
                qualify_two_host.qualify(self.recipe, expected, output=None)

    def test_manifest_cannot_seed_results_or_escape_the_run(self) -> None:
        expected = self.freeze()
        manifest = self.recipe / "observer-sources.json"
        self.assertEqual(sha(manifest.read_bytes()), expected)
        files: dict[str, str] = json.loads(manifest.read_bytes())
        for name in ("campaign-reconciliation.json", "guest-state.json", "../driver.py"):
            with self.subTest(name=name):
                manifest.write_text(json.dumps(files | {name: sha(b"fixture")}))
                with self.assertRaisesRegex(ValueError, "unexpected recipe input path"):
                    qualify_two_host.qualify(
                        self.recipe, sha(manifest.read_bytes()), output=self.output
                    )
                self.assertFalse(self.output.exists())

    def test_report_does_not_override_driver_failure(self) -> None:
        with self.assertRaises(subprocess.CalledProcessError):
            qualify_two_host.qualify(self.recipe, self.freeze(3), output=self.output)
        self.assertTrue((self.output / "campaign-reconciliation.json").is_file())
        self.assertNotIn("passed", self.console.getvalue())

    def test_zero_exit_with_wrong_identity_or_windows_is_not_success(self) -> None:
        invalid: dict[str, object] = {"archive_sha256": sha(b"different"), "windows": []}
        for field, value in invalid.items():
            with self.subTest(field=field), patch.dict(self.result, {field: value}):
                with self.assertRaises(ValueError):
                    qualify_two_host.qualify(self.recipe, self.freeze(), output=self.root / field)
