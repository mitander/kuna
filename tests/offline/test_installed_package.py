"""Negative controls for the artifact-only installed observer, without privileged operations."""

import base64
import hashlib
import io
import json
import subprocess
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from test_installed_package import (
    TARGET,
    UNITS,
    InstalledTrial,
    check_archive,
    main,
    stop_and_clear,
)


class InstalledPackageTests(unittest.TestCase):
    def test_operator_account_replacement_keeps_both_credentials_for_redaction(self) -> None:
        trial = InstalledTrial(Path("/unused/archive"), "0" * 64, Path("/unused/results"))
        for password, hashed in (("first", "$2y$12$first"), ("second", "$2b$12$second")):
            line = f"operator:{hashed}\n"
            result = subprocess.CompletedProcess(["htpasswd"], 0, stdout=line.encode())
            with (
                patch("test_access_permissions.secrets.token_urlsafe", return_value=password),
                patch("test_access_permissions.subprocess.run", return_value=result) as generate,
            ):
                self.assertEqual(trial.new_password("operator"), line)
            generate.assert_called_once_with(
                ["htpasswd", "-niB", "-C", "12", "operator"],
                input=(password + "\n").encode(),
                capture_output=True,
                timeout=30,
                check=False,
            )
            credential = b"Basic " + base64.b64encode(f"operator:{password}".encode())
            self.assertEqual(trial.credentials["operator"], credential.decode())

        for password, hashed in ((b"first", b"$2y$12$first"), (b"second", b"$2b$12$second")):
            self.assertIn(password, trial.secret_values)
            self.assertIn(hashed, trial.secret_values)
            self.assertIn(
                b"Basic " + base64.b64encode(b"operator:" + password), trial.secret_values
            )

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
                    archive_sha256 = hashlib.sha256(archive.read_bytes()).hexdigest()

                    if name == "kuna-linux-x86_64/bin/kuna":
                        check_archive(archive, archive_sha256)
                    else:
                        with self.assertRaisesRegex(RuntimeError, "unsupported archive"):
                            check_archive(archive, archive_sha256)
                    with self.assertRaisesRegex(RuntimeError, "digest differs"):
                        check_archive(archive, "0" * 64)

    def test_installation_receives_a_private_checked_archive_copy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source_archive = root / "package.tar.gz"
            evidence_directory = root / "results"
            with tarfile.open(source_archive, "w:gz") as package:
                member = tarfile.TarInfo("kuna-linux-x86_64/bin/kuna")
                member.size = 5
                package.addfile(member, io.BytesIO(b"value"))
            archive_sha256 = hashlib.sha256(source_archive.read_bytes()).hexdigest()

            with (
                patch("test_installed_package.preflight"),
                patch("test_installed_package.InstalledTrial") as trial_type,
                patch(
                    "sys.argv",
                    [
                        "check",
                        "--archive",
                        str(source_archive),
                        "--archive-sha256",
                        archive_sha256,
                        "--output",
                        str(evidence_directory),
                    ],
                ),
            ):
                main()

            private_archive = evidence_directory / "input.tar.gz"
            trial_type.assert_called_once_with(private_archive, archive_sha256, evidence_directory)
            source_archive.write_bytes(b"replaced transferred input")
            self.assertEqual(
                hashlib.sha256(private_archive.read_bytes()).hexdigest(), archive_sha256
            )
            self.assertEqual(private_archive.stat().st_mode & 0o777, 0o600)
            self.assertEqual(evidence_directory.stat().st_mode & 0o777, 0o700)

    def test_output_cannot_create_a_reserved_layout_even_through_an_alias(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            stores = root / "campaign-stores"
            alias = root / "alias"
            alias.symlink_to(stores)

            for output in (stores, stores / "results", alias / "results"):
                with (
                    self.subTest(output=output),
                    patch("test_installed_package.RESERVED_PATHS", (stores,)),
                    patch("test_installed_package.preflight") as preflight,
                    patch(
                        "sys.argv",
                        [
                            "check",
                            "--archive",
                            "unused",
                            "--archive-sha256",
                            "0" * 64,
                            "--output",
                            str(output),
                        ],
                    ),
                    self.assertRaisesRegex(RuntimeError, "outside the reserved install layout"),
                ):
                    main()
                preflight.assert_not_called()
                self.assertFalse(stores.exists())

    def test_empty_restart_distinguishes_ownership_marker_from_cached_files(self) -> None:
        for contents, status, error in (
            ((".kuna",), 404, None),
            ((), 404, "just the ownership marker"),
            ((".kuna", "a" * 64), 404, "just the ownership marker"),
            ((".kuna", ".upload-0-1"), 404, "just the ownership marker"),
            ((".kuna",), 200, "served a hit"),
        ):
            with (
                self.subTest(contents=contents, status=status),
                tempfile.TemporaryDirectory() as directory,
            ):
                store = Path(directory)
                trial = InstalledTrial(store / "unused-archive", "0" * 64, store / "unused-results")
                for name in contents:
                    (store / name).touch()

                with (
                    patch("test_installed_package.STORE", store),
                    patch.object(trial, "start") as start,
                    patch("test_installed_package.stop") as stop_service,
                    patch("test_installed_package.clear_endpoints") as clear_endpoints,
                    patch.object(trial, "request", return_value=(status, b"")) as request,
                ):
                    if error is None:
                        trial.check_empty_restart()
                        request.assert_called_once_with("GET", TARGET, role="reader")
                        self.assertIs(trial.observations["empty_store_restart"], True)
                    else:
                        with self.assertRaisesRegex(RuntimeError, error):
                            trial.check_empty_restart()
                        self.assertNotIn("empty_store_restart", trial.observations)

                    self.assertEqual(start.call_count, 2)
                    stop_service.assert_called_once()
                    clear_endpoints.assert_called_once()

    def test_final_stop_cannot_reset_the_removal_inventory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            trial = InstalledTrial(root / "archive", "0" * 64, root / "results")
            trial.release = root / "release"
            (trial.release / "bin").mkdir(parents=True)
            (trial.release / "bin/kuna").touch()
            store = root / "store"
            store.mkdir()
            value = store / ("a" * 64)
            value.write_bytes(b"saved")

            with (
                patch("test_installed_package.CURRENT", root / "current"),
                patch("test_installed_package.STORE", store),
                patch("test_installed_package.INSTANCE", root / "instance"),
                patch("test_installed_package.UNITS", ()),
                patch("test_installed_package.command") as command,
                patch.object(trial, "verify_release"),
                patch.object(trial, "failed_start"),
                patch.object(trial, "start"),
                patch.object(trial, "check_value"),
                patch("test_installed_package.stop_and_clear", side_effect=value.unlink),
                self.assertRaisesRegex(RuntimeError, "final stop changed storage"),
            ):
                trial.replace_and_remove()

            command.assert_not_called()
            self.assertFalse((root / "unrelated.keep").exists())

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

    def test_unresolved_proxy_stop_still_checks_kuna_without_clearing_sockets(self) -> None:
        proxy_state = {"MainPID": "5", "ActiveState": "active", "ControlGroup": "/owned/proxy"}
        kuna_state = {"MainPID": "0", "ActiveState": "inactive", "ControlGroup": ""}
        evidence: dict[str, object] = {}

        with (
            patch(
                "test_installed_package.command",
                side_effect=[subprocess.TimeoutExpired("stop", 1), b""],
            ) as command,
            patch("test_installed_package.unit_state", side_effect=[proxy_state, kuna_state]),
            patch("test_installed_package.clear_endpoints") as clear_endpoints,
            self.assertRaisesRegex(RuntimeError, "retirement unresolved"),
        ):
            stop_and_clear(evidence=evidence)

        self.assertEqual([call.args[0][-1] for call in command.call_args_list], list(UNITS))
        clear_endpoints.assert_not_called()
        self.assertEqual(
            evidence[UNITS[0]],
            {
                "state": proxy_state,
                "stop_error": "TimeoutExpired",
                "retirement_error": "RuntimeError",
            },
        )
        self.assertEqual(evidence[UNITS[1]], {"state": kuna_state})

    def test_failed_install_keeps_retirement_evidence_when_reporting_fails(self) -> None:
        for report_blocked in (False, True):
            with (
                self.subTest(report_blocked=report_blocked),
                tempfile.TemporaryDirectory() as directory,
            ):
                root = Path(directory)
                observations_path = root / "observations.json"
                if report_blocked:
                    observations_path.mkdir()
                trial = InstalledTrial(root / "archive", "0" * 64, root)
                trial.owned_units.append("kuna.service")
                state = {"MainPID": "4", "ControlGroup": "/owned/kuna", "ActiveState": "active"}
                stderr = io.StringIO()

                with (
                    patch.object(trial, "provision", side_effect=ValueError("trial failed")),
                    patch("test_installed_package.command") as command,
                    patch("test_installed_package.unit_state", return_value=state),
                    patch.object(trial, "save_journal") as journal,
                    redirect_stderr(stderr),
                    self.assertRaisesRegex(ValueError, "trial failed"),
                ):
                    trial.run()

                command.assert_called_once_with(["systemctl", "stop", "kuna.service"])
                journal.assert_called_once()
                self.assertFalse((root / "completed.json").exists())
                if report_blocked:
                    report = json.loads(stderr.getvalue())
                    self.assertEqual(report["observations_write_error"], "IsADirectoryError")
                else:
                    report = json.loads(observations_path.read_text())
                    self.assertEqual(report["failure_chain"], ["ValueError"])
                    self.assertEqual(report["cleanup_errors"], ["RuntimeError"])
                self.assertEqual(
                    report["final_retirement"],
                    {"kuna.service": {"state": state, "retirement_error": "RuntimeError"}},
                )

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
                        status = 200 if role in ("operator", incorrectly_allowed_role) else 401
                        return status, b"{}"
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
