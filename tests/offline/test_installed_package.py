"""Negative controls for the artifact-only installed observer, without privileged operations."""

import hashlib
import io
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_installed_package import TARGET, InstalledTrial, check_archive, main


class InstalledPackageTests(unittest.TestCase):
    def test_archive_identity_and_members_are_checked_before_installation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "package.tar.gz"
            for name, kind in (
                ("kuna-linux-x86_64/bin/kuna", tarfile.REGTYPE),
                ("../escape", tarfile.REGTYPE),
                ("/absolute", tarfile.REGTYPE),
                ("kuna-linux-x86_64/link", tarfile.SYMTYPE),
                ("kuna-linux-x86_64/hardlink", tarfile.LNKTYPE),
            ):
                with self.subTest(name=name, kind=kind):
                    with tarfile.open(archive, "w:gz") as output:
                        member = tarfile.TarInfo(name)
                        member.type = kind
                        if kind == tarfile.REGTYPE:
                            member.size = 5
                            output.addfile(member, io.BytesIO(b"value"))
                        else:
                            member.linkname = "/etc/shadow"
                            output.addfile(member)
                    expected = hashlib.sha256(archive.read_bytes()).hexdigest()
                    if name == "kuna-linux-x86_64/bin/kuna":
                        check_archive(archive, expected)
                    else:
                        with self.assertRaisesRegex(RuntimeError, "unsupported archive"):
                            check_archive(archive, expected)
                    with self.assertRaisesRegex(RuntimeError, "digest differs"):
                        check_archive(archive, "0" * 64)

    def test_installation_receives_a_private_checked_archive_copy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            archive, output = root / "package.tar.gz", root / "results"
            with tarfile.open(archive, "w:gz") as package:
                member = tarfile.TarInfo("kuna-linux-x86_64/bin/kuna")
                member.size = 5
                package.addfile(member, io.BytesIO(b"value"))
            expected = hashlib.sha256(archive.read_bytes()).hexdigest()
            with (
                patch("test_installed_package.preflight"),
                patch("test_installed_package.InstalledTrial") as trial_type,
                patch(
                    "sys.argv",
                    [
                        "check",
                        "--archive",
                        str(archive),
                        "--archive-sha256",
                        expected,
                        "--output",
                        str(output),
                    ],
                ),
            ):
                main()
            snapshot = output / "input.tar.gz"
            trial_type.assert_called_once_with(snapshot, expected, output)
            archive.write_bytes(b"replaced transferred input")
            self.assertEqual(hashlib.sha256(snapshot.read_bytes()).hexdigest(), expected)
            self.assertEqual(snapshot.stat().st_mode & 0o777, 0o600)
            self.assertEqual(output.stat().st_mode & 0o777, 0o700)

    def test_uncertain_retirement_prevents_configuration_restoration(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            capacity = root / "capacity.env"
            capacity.write_bytes(b"original settings")
            template = root / "source/config/capacity.env.example"
            template.parent.mkdir(parents=True)
            template.write_bytes(b"invalid trial settings")
            trial = InstalledTrial(root / "archive", "0" * 64, root / "output")
            trial.release = root
            with (
                patch("test_installed_package.CAPACITY", capacity),
                patch("test_installed_package.stop"),
                patch("test_installed_package.clear_endpoints"),
                patch("test_installed_package.inventory", return_value={}),
                patch.object(trial, "start"),
                patch.object(trial, "check_value"),
                patch.object(trial, "failed_start", side_effect=RuntimeError("still running")),
                patch(
                    "test_installed_package.retired",
                    side_effect=RuntimeError("unresolved retirement"),
                ),
                self.assertRaisesRegex(RuntimeError, "unresolved retirement"),
            ):
                trial.check_lifecycle()
            self.assertEqual(capacity.read_bytes(), b"invalid trial settings")

    def test_operator_credential_negatives_cannot_pass_as_route_checks(self) -> None:
        for incorrect_role in (None, "reader", "writer"):
            with self.subTest(role=incorrect_role):
                trial = InstalledTrial(Path("/unused/archive"), "0" * 64, Path("/unused/results"))

                def request(
                    method: str,
                    path: str,
                    *,
                    role: str | None = None,
                    operator: bool = False,
                    body: bytes | None = None,
                    incorrectly_allowed_role: str | None = incorrect_role,
                ) -> tuple[int, bytes]:
                    if operator and path == "/_inspect":
                        return (
                            200 if role in ("operator", incorrectly_allowed_role) else 401
                        ), b"{}"
                    if (method, path) == ("PUT", TARGET):
                        return (401 if role == "reader" else 201), b""
                    if path == TARGET and not operator and role is None:
                        return 401, b""
                    return 404, b""

                with (
                    patch.object(trial, "start"),
                    patch.object(trial, "request", side_effect=request),
                    patch.object(trial, "check_value"),
                    patch(
                        "test_installed_package.access.permissions",
                        side_effect=AssertionError("missed operator refusal"),
                    ),
                    self.assertRaisesRegex(RuntimeError, "role/route differs"),
                ):
                    trial.check_access()


if __name__ == "__main__":
    unittest.main()
