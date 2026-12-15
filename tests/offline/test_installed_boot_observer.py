"""Controls for observation across reboot. No service or privileged operation runs here."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_installed_boot as boot
import test_installed_package as installed


class BootObserverTests(unittest.TestCase):
    def test_same_boot_cannot_begin_observation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            boot.save(root / "prepared.json", {"boot_id": "same"})
            trial = installed.InstalledTrial(root / "archive", "0" * 64, root)
            with (
                patch.object(boot, "STATE", root),
                patch.object(boot, "boot_id", return_value="same"),
                patch.object(trial, "provision") as provision,
                patch.object(trial, "start") as start,
                patch.object(trial, "request") as request,
                self.assertRaisesRegex(RuntimeError, "same kernel boot"),
            ):
                boot.observe(trial)
            provision.assert_not_called()
            start.assert_not_called()
            request.assert_not_called()
            self.assertFalse((root / "boot-observed.json").exists())

    def test_correct_access_entries_cannot_hide_a_default_directory_acl(self) -> None:
        default_acl = b"user::rwx\ngroup::r-x\nother::---\n"

        def getfacl(arguments: list[str]) -> bytes:
            self.assertEqual(arguments[0], "getfacl")
            if arguments[-1] == "/run/kuna":
                if "-d" in arguments:
                    return default_acl
                # POSIXLY_CORRECT shows just these access entries by default.
                return b"user::rwx\ngroup::r-x\nother::---\n"
            self.assertIn(arguments[-1], ("/run/kuna/data.sock", "/run/kuna/operator.sock"))
            return b"user::rw-\ngroup::rw-\nother::---\n"

        with patch.object(installed, "command", side_effect=getfacl):
            with self.assertRaisesRegex(RuntimeError, "unexpected installed default ACL"):
                boot.check_runtime_acls()
            default_acl = b"\n"
            boot.check_runtime_acls()

    def test_post_boot_route_checks_never_write_or_start(self) -> None:
        root = Path("/unused")
        trial = installed.InstalledTrial(root / "archive", "0" * 64, root)
        with (
            patch.object(
                trial,
                "request",
                side_effect=[(code, b"") for code in (401, 401, 401, 401, 401, 200, 404, 404)],
            ) as request,
            patch.object(trial, "start") as start,
        ):
            trial.check_routes(read_only=True)
        self.assertEqual([call.args[0] for call in request.call_args_list], ["GET"] * 8)
        start.assert_not_called()

    def test_missing_main_pid_does_not_hide_populated_descendants(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            group = root / "system.slice/kuna.service"
            group.mkdir(parents=True)
            events = group / "cgroup.events"
            state = {"ControlGroup": "", "ActiveState": "inactive", "MainPID": "0"}
            with (
                patch.object(installed, "unit_state", return_value=state),
                patch.object(installed, "CGROUP_ROOT", root),
            ):
                events.write_text("populated 1\nfrozen 0\n")
                with self.assertRaisesRegex(RuntimeError, "live descendants"):
                    installed.retired("kuna.service")
                events.write_text("populated 0\nfrozen 0\n")
                self.assertEqual(installed.retired("kuna.service"), state)
                events.unlink()
                group.rmdir()
                with self.assertRaises(FileNotFoundError):
                    installed.retired("kuna.service")
                (group.parent / "cgroup.controllers").touch()
                self.assertEqual(installed.retired("kuna.service"), state)

    def test_conflict_requires_the_original_inode_and_boot(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "conflict-before.json").write_text(
                json.dumps({"boot_id": "new", "runtime": {"inode": 10}})
            )
            (root / "refusals.json").write_text("{}")
            with (
                patch.object(boot, "STATE", root),
                patch.object(boot, "boot_id", return_value="new"),
                patch.object(boot, "snapshot", return_value={"inode": 11}),
                self.assertRaisesRegex(RuntimeError, "preparation changed conflict"),
            ):
                boot.observe_conflict()
            self.assertFalse((root / "conflict-observed.json").exists())
