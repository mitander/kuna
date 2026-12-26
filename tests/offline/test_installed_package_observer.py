"""Negative controls for the artifact-only installed observer, without privileged operations."""

import base64
import hashlib
import io
import json
import subprocess
import tarfile
import tempfile
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import BinaryIO
from unittest.mock import call, create_autospec, patch

from test_installed_package import (
    PAYLOAD,
    TARGET,
    UNITS,
    InstalledTrial,
    check_archive,
    main,
    stop,
    stop_and_clear,
    wait_for_upload_prefixes,
)


class SaturationUploadTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Path(directory.name)
        self.envelope = b"KUNA0001" + bytes(40)
        self.expected = {f".upload-{i}-1": self.envelope + b"x" for i in range(16)}
        for name, data in self.expected.items():
            (self.store / name).write_bytes(data)
        self.last = self.store / ".upload-15-1"

    def test_snapshot_waits_for_the_last_body_write(self) -> None:
        self.last.write_bytes(self.envelope)

        def finish_write(_seconds: float) -> None:
            with self.last.open("ab") as upload:
                upload.write(b"x")

        with patch("test_installed_package.time") as clock:
            clock.monotonic.side_effect = (0, 0, 1, 3)
            clock.sleep.side_effect = finish_write
            self.assertEqual(wait_for_upload_prefixes(self.store), self.expected)

    def test_missing_upload_or_inexact_prefix_times_out(self) -> None:
        for body in (None, b"", b"y", b"xx"):
            with self.subTest(body=body), patch("test_installed_package.time") as clock:
                if body is None:
                    self.last.unlink()
                else:
                    self.last.write_bytes(self.envelope + body)

                clock.monotonic.side_effect = (0, 0, 3)
                with self.assertRaisesRegex(RuntimeError, "16 private upload prefixes"):
                    wait_for_upload_prefixes(self.store)


class InstalledPackageTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        hierarchy = Path(directory.name)
        system_slice = hierarchy / "system.slice"
        system_slice.mkdir()
        (system_slice / "cgroup.controllers").touch()
        mount = patch("test_installed_package.CGROUP_ROOT", hierarchy)
        mount.start()
        self.addCleanup(mount.stop)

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

            def arguments(output: Path) -> list[str]:
                return [
                    "check",
                    "--archive",
                    str(source_archive),
                    "--archive-sha256",
                    archive_sha256,
                    "--output",
                    str(output),
                ]

            def short_copy(source: BinaryIO, destination: BinaryIO) -> None:
                destination.write(source.read(16))

            with (
                patch("test_installed_package.preflight"),
                patch("test_installed_package.InstalledTrial") as trial_type,
            ):
                with (
                    patch("sys.argv", arguments(root / "rejected")),
                    patch("test_installed_package.shutil.copyfileobj", side_effect=short_copy),
                    self.assertRaisesRegex(RuntimeError, "outer archive digest differs"),
                ):
                    main()
                trial_type.assert_not_called()
                with (
                    patch("sys.argv", arguments(evidence_directory)),
                    redirect_stdout(io.StringIO()) as console,
                ):
                    main()
                self.assertEqual(
                    console.getvalue(),
                    "passed   installed archive trial  Storage and its owner retained.\n",
                )

            private_archive = evidence_directory / "input.tar.gz"
            trial_type.assert_called_once_with(private_archive, archive_sha256, evidence_directory)
            trial_type.return_value.run.assert_called_once_with()
            self.assertFalse(private_archive.samefile(source_archive))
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

    def test_occupied_verifier_requires_its_own_fresh_pre_start_refusal(self) -> None:
        previous, current = "a" * 32, "b" * 32
        refusal = b"verifier endpoint occupied\n"
        query = [
            "journalctl",
            "-b",
            "--no-pager",
            "-o",
            "cat",
            f"_SYSTEMD_INVOCATION_ID={current}",
            "_SYSTEMD_UNIT=kuna-verifier.service",
            "_UID=123",
        ]

        def check(root: Path, invocation: str, journal: bytes, error: str | None) -> None:
            (root / "verifier").mkdir()
            endpoint = root / "verifier/check.sock"
            trial = InstalledTrial(root / "archive", "0" * 64, root / "results")

            def retired(name: str) -> dict[str, str]:
                if name == "kuna-verifier.service" and endpoint.is_symlink():
                    return {"ActiveState": "failed", "InvocationID": invocation}
                return {"ActiveState": "inactive"}

            def command(arguments: list[str]) -> bytes:
                return journal if arguments == query else b""

            active = {"ActiveState": "active", "InvocationID": previous}
            with (
                patch("test_installed_package.INSTANCE", root),
                patch(
                    "test_installed_package.pwd.getpwnam", return_value=SimpleNamespace(pw_uid=123)
                ),
                patch("test_installed_package.unit_state", return_value=active),
                patch("test_installed_package.retired", retired),
                patch("test_installed_package.command", side_effect=command) as commands,
                patch(
                    "test_installed_package.subprocess.run",
                    return_value=subprocess.CompletedProcess([], 1),
                ),
                self.assertRaisesRegex(RuntimeError, error) if error else nullcontext(),
            ):
                trial.check_verifier_restart()

            if error:
                self.assertNotIn("occupied_verifier_refused", trial.observations)
                self.assertTrue(endpoint.is_symlink())
            else:
                self.assertIs(trial.observations["occupied_verifier_refused"], True)
                self.assertEqual(trial.observations.get("verifier_refusal_invocation"), current)
                self.assertFalse(endpoint.is_symlink())
                commands.assert_any_call(["systemctl", "stop", "kuna-verifier.service"])
                commands.assert_has_calls([call(["journalctl", "--sync"]), call(query)])

        for invocation, journal, error in (
            (previous, refusal, "new kuna-verifier.service invocation"),
            (current, b"nginx: bind failed\n", "expected pre-start refusal"),
            (current, refusal, None),
        ):
            with (
                self.subTest(invocation=invocation, journal=journal),
                tempfile.TemporaryDirectory() as directory,
            ):
                check(Path(directory), invocation, journal, error)

    def test_recovered_store_rejects_an_extra_non_upload_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Path(directory)
            trial = InstalledTrial(store / "unused-archive", "0" * 64, store / "unused-results")
            (store / ("a" * 64)).write_bytes(b"value")
            before = {"a" * 64: hashlib.sha256(b"value").hexdigest()}
            extra = store / ("c" * 64)
            extra.touch()

            with (
                patch("test_installed_package.STORE", store),
                patch.object(trial, "start"),
                patch.object(trial, "check_value"),
                patch("test_installed_package.stop_and_clear"),
            ):
                with self.assertRaisesRegex(RuntimeError, "recovery changed storage"):
                    trial.restart_after_interruption(before)
                self.assertNotIn("stop_restart_and_interruption_recovery", trial.observations)
                extra.unlink()
                trial.restart_after_interruption(before)
                self.assertIs(trial.observations["stop_restart_and_interruption_recovery"], True)

    def test_running_binary_distinguishes_same_artifact_releases(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            current = root / "current"
            original, replacement = root / "original", root / "replacement"
            for release in (original, replacement):
                (release / "bin").mkdir(parents=True)
                (release / "bin/kuna").write_bytes(b"same executable bytes")
            current.symlink_to(original)
            trial = InstalledTrial(root / "archive", "0" * 64, root / "results")
            trial.observations["binary_sha256"] = hashlib.sha256(
                b"same executable bytes"
            ).hexdigest()
            proc = root / "proc-main"
            proc.mkdir()
            arguments = [
                str(current / "bin/kuna"),
                "/var/lib/kuna",
                "--unix-socket",
                "/run/kuna/data.sock",
                "--operator-socket",
                "/run/kuna/operator.sock",
                "--entries-max",
                "32",
                "--disk-bytes-max",
                "16777216",
                "--core-pool-bytes-max",
                "8388608",
            ]
            (proc / "cmdline").write_bytes(("\0".join(arguments) + "\0").encode())
            exe = proc / "exe"
            exe.symlink_to(original / "bin/kuna")

            with (
                patch("test_installed_package.CURRENT", current),
                patch("test_installed_package.Path", return_value=proc) as process_path,
            ):
                with self.assertRaisesRegex(RuntimeError, "running release differs"):
                    trial.check_running_binary(321, replacement)
                process_path.assert_called_once_with("/proc/321")
                exe.unlink()
                exe.symlink_to(replacement / "bin/kuna")
                self.assertEqual(trial.check_running_binary(321, replacement), arguments)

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
            evidence: dict[str, object] = {}
            stopped = {unit: {"state": {"InvocationID": unit}} for unit in UNITS}

            def stop_and_lose_value(*, evidence: dict[str, object]) -> None:
                evidence.update(stopped)
                value.unlink()

            with (
                patch("test_installed_package.CURRENT", root / "current"),
                patch("test_installed_package.STORE", store),
                patch("test_installed_package.INSTANCE", root / "instance"),
                patch(
                    "test_installed_package.unit_state", return_value={"MainPID": "321"}
                ) as state,
                patch("test_installed_package.command") as command,
                patch.object(trial, "verify_release"),
                patch.object(trial, "failed_start"),
                patch.object(trial, "start"),
                patch.object(trial, "check_running_binary") as check_running,
                patch.object(trial, "check_value"),
                patch("test_installed_package.stop_and_clear", side_effect=stop_and_lose_value),
                self.assertRaisesRegex(RuntimeError, "final stop changed storage"),
            ):
                trial.replace_and_remove(evidence)

            check_running.assert_called_once_with(
                321, root / (trial.archive_sha256 + "-replacement-trial")
            )
            state.assert_called_once_with("kuna.service")
            self.assertEqual(evidence, stopped)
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

    def test_failed_proxy_stop_checks_the_backend_and_survives_a_retry(self) -> None:
        proxy_state = {"MainPID": "5", "ActiveState": "active", "ControlGroup": "/owned/proxy"}
        kuna_state = {"MainPID": "0", "ActiveState": "inactive", "ControlGroup": ""}
        evidence: dict[str, object] = {}

        with (
            patch(
                "test_installed_package.command",
                side_effect=[subprocess.TimeoutExpired("stop", 1), b"", b""],
            ) as command,
            patch(
                "test_installed_package.unit_state",
                side_effect=[proxy_state, kuna_state, kuna_state],
            ),
            patch("test_installed_package.clear_endpoints") as clear_endpoints,
            self.assertRaisesRegex(RuntimeError, "retirement unresolved"),
        ):
            stop_and_clear(evidence=evidence)

        self.assertEqual(
            [call.args[0] for call in command.call_args_list],
            [
                ["systemctl", "stop", "kuna-proxy.service"],
                ["systemctl", "stop", "kuna-verifier.service"],
                ["systemctl", "stop", "kuna.service"],
            ],
        )
        clear_endpoints.assert_not_called()
        first_attempt = {
            "kuna-proxy.service": {
                "state": proxy_state,
                "stop_error": "TimeoutExpired",
                "retirement_error": "RuntimeError",
            },
            "kuna-verifier.service": {"state": kuna_state},
            "kuna.service": {"state": kuna_state},
        }
        self.assertEqual(evidence, first_attempt)

        # A successful retry must not erase why the first stop failed.
        with (
            patch("test_installed_package.command"),
            patch("test_installed_package.unit_state", return_value=kuna_state),
        ):
            stop(evidence=evidence)
        for unit, previous_attempt in first_attempt.items():
            self.assertEqual(
                evidence[unit], {"state": kuna_state, "previous_attempt": previous_attempt}
            )

    def test_trial_reports_pre_removal_evidence_on_success_and_failure(self) -> None:
        states = {unit: {"state": {"InvocationID": unit}} for unit in UNITS}
        for failed in (False, True):
            with self.subTest(failed=failed), tempfile.TemporaryDirectory() as directory:
                # Exercise the report writer, not the privileged installation steps.
                trial = create_autospec(InstalledTrial, instance=True)
                root = Path(directory)
                trial.evidence_directory = root
                trial.observations = {}
                trial.owned_units = [UNITS[0]] if failed else []

                def remove(evidence: dict[str, object], *, fail: bool = failed) -> None:
                    evidence.update(states)
                    if fail:
                        raise RuntimeError("removal failed")

                trial.replace_and_remove.side_effect = remove
                retired = {"MainPID": "0", "ActiveState": "inactive", "ControlGroup": ""}
                with (
                    patch("test_installed_package.command") as command,
                    patch("test_installed_package.unit_state", return_value=retired),
                    self.assertRaisesRegex(RuntimeError, "removal failed")
                    if failed
                    else nullcontext(),
                ):
                    InstalledTrial.run(trial)
                self.assertEqual((root / "completed.json").exists(), not failed)
                report = json.loads(
                    (root / ("observations.json" if failed else "completed.json")).read_bytes()
                )
                expected: dict[str, object] = dict(states)
                if failed:
                    expected[UNITS[0]] = {"state": retired, "previous_attempt": states[UNITS[0]]}
                else:
                    command.assert_not_called()
                self.assertEqual(report["final_retirement"], expected)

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

    def test_installed_access_rejects_wrong_grants_and_publication_despite_denial(self) -> None:
        denied = (
            ("GET", TARGET, None, False),
            ("PUT", TARGET, "reader", False),
            ("GET", TARGET, "operator", False),
            ("PUT", TARGET, "operator", False),
            ("GET", "/_inspect", None, True),
            ("GET", "/_inspect", "reader", True),
            ("GET", "/_inspect", "writer", True),
        )

        def challenge(route: tuple[str, str, str | None, bool], *, publish: bool = False) -> None:
            with (
                self.subTest(route=route, publish=publish),
                tempfile.TemporaryDirectory() as directory,
            ):
                store = Path(directory)
                trial = InstalledTrial(store / "archive", "0" * 64, store / "results")
                challenged = False

                def request(
                    method: str,
                    path: str,
                    *,
                    role: str | None,
                    operator: bool = False,
                    body: bytes | None = None,
                ) -> tuple[int, bytes]:
                    nonlocal challenged
                    actual = (method, path, role, operator)
                    if challenged or actual not in denied:
                        self.fail(f"unexpected request before rejection of {route}: {actual}")
                    if actual == route:
                        challenged = True
                        if not publish:
                            return (201 if method == "PUT" else 200), b""
                        if not body or body == PAYLOAD:
                            self.fail("denied PUT needs a distinct body")
                        (store / ("a" * 64)).write_bytes(body)
                    return 401, b""

                with (
                    patch("test_installed_package.STORE", store),
                    patch.object(trial, "start"),
                    patch.object(trial, "request", side_effect=request),
                    patch.object(trial, "check_process_boundary", side_effect=AssertionError),
                    self.assertRaises(RuntimeError) as failure,
                ):
                    trial.check_access()
                self.assertTrue(challenged)
                method, path, role, operator = route
                expected = (
                    f"denied {role} PUT changed storage"
                    if publish
                    else f"role/route differs: {method} {path} {role} operator={operator}"
                )
                self.assertEqual(str(failure.exception), expected)

        for route in denied:
            challenge(route)
            if route[0] == "PUT":
                challenge(route, publish=True)


if __name__ == "__main__":
    unittest.main()
