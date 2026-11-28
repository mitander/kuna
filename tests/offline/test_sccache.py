"""Check sccache session configuration, process retirement and statistics."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from unittest.mock import patch

from kuna_tooling.client.command import ClientCommands
from kuna_tooling.client.sccache import SccacheSession, client_processes


def process_stat(pid: int, start_ticks: int, command: bytes = b"fixture") -> bytes:
    # Field 22 follows comm, state and eighteen numeric fields. Expectations never
    # import the reader's column offsets or derive the required inventory from it.
    return (
        str(pid).encode()
        + b" ("
        + command
        + b") S "
        + b"0 " * 18
        + str(start_ticks).encode()
        + b"\n"
    )


class ClientProcessObservationTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "self").mkdir()
        (self.root / "self/environ").write_bytes(b"observer")
        (self.root / "self/stat").write_bytes(process_stat(os.getpid(), 100))

        proc_path_patch = patch("kuna_tooling.client.sccache.Path", return_value=self.root)
        proc_path_patch.start()
        self.addCleanup(proc_path_patch.stop)

    def process(
        self,
        pid: int,
        environment: bytes,
        *,
        start_ticks: int = 101,
        uid: int | None = None,
        command: bytes = b"fixture",
    ) -> Path:
        root = self.root / str(pid)
        root.mkdir(exist_ok=True)
        uid = os.getuid() if uid is None else uid
        (root / "stat").write_bytes(process_stat(pid, start_ticks, command))
        (root / "status").write_bytes(
            b"Name:\t" + command + b"\n" + f"Uid:\t{uid} {uid} {uid} {uid}\n".encode()
        )
        (root / "environ").write_bytes(environment)
        return root

    def test_client_process_identity_requires_exact_socket_marker(self) -> None:
        self.process(101, b"SCCACHE_SERVER_UDS=/owned.sock\0")
        self.process(102, b"SCCACHE_SERVER_UDS=/owned.sock-extra\0")
        self.process(103, b"OTHER=SCCACHE_SERVER_UDS=/owned.sock\0")
        self.assertEqual(client_processes("/owned.sock"), [101])

    def test_old_unreadable_processes_are_excluded_but_same_tick_and_newer_work_is_unknown(
        self,
    ) -> None:
        read_bytes = Path.read_bytes
        for start_ticks in (99, 100, 101):
            process = self.process(
                101, b"SCCACHE_SERVER_UDS=/owned.sock\0", start_ticks=start_ticks
            )
            attempts: list[Path] = []

            def unreadable(
                path: Path, *, process: Path = process, attempts: list[Path] = attempts
            ) -> bytes:
                if path == process / "environ":
                    attempts.append(path)
                    raise PermissionError("environment is unreadable")
                return read_bytes(path)

            with (
                self.subTest(start_ticks=start_ticks),
                patch.object(Path, "read_bytes", autospec=True, side_effect=unreadable),
                patch("kuna_tooling.client.sccache.time.monotonic", side_effect=[10, 11]),
            ):
                if start_ticks < 100:
                    self.assertEqual(client_processes("/owned.sock"), [])
                    self.assertEqual(attempts, [])
                else:
                    with self.assertRaises(PermissionError):
                        client_processes("/owned.sock")
                    self.assertEqual(attempts, [process / "environ"])

    def test_permission_retry_recollects_identity_and_never_accepts_partial_inventory(self) -> None:
        read_bytes = Path.read_bytes
        for outcome in ("matching", "unrelated", "gone", "older", "other-user"):
            first_candidate = self.process(101, b"SCCACHE_SERVER_UDS=/owned.sock\0")
            denied_candidate = self.process(102, b"SCCACHE_SERVER_UDS=/owned.sock\0")
            candidates = (first_candidate, denied_candidate)
            denied = False

            def transient_permission(
                path: Path,
                *,
                first_candidate: Path = first_candidate,
                denied_candidate: Path = denied_candidate,
                outcome: str = outcome,
            ) -> bytes:
                nonlocal denied
                if path == denied_candidate / "environ" and not denied:
                    denied = True
                    # Change the already observed candidate too. A successful retry must
                    # not retain its stale PID from the interrupted scan.
                    (first_candidate / "environ").write_bytes(b"unrelated\0")
                    if outcome == "unrelated":
                        path.write_bytes(b"unrelated\0")
                    elif outcome == "gone":
                        path.unlink()
                    elif outcome == "older":
                        (denied_candidate / "stat").write_bytes(process_stat(102, 99))
                    elif outcome == "other-user":
                        uid = os.getuid() + 1
                        (denied_candidate / "status").write_bytes(
                            f"Uid:\t{uid} {uid} {uid} {uid}\n".encode()
                        )
                    raise PermissionError("transient proc access")
                return read_bytes(path)

            with (
                self.subTest(outcome=outcome),
                patch.object(Path, "iterdir", side_effect=partial(iter, candidates)),
                patch.object(Path, "read_bytes", autospec=True, side_effect=transient_permission),
                patch("kuna_tooling.client.sccache.time.monotonic", side_effect=[10, 10.1]),
                patch("kuna_tooling.client.sccache.time.sleep") as wait,
            ):
                self.assertEqual(
                    client_processes("/owned.sock"), [102] if outcome == "matching" else []
                )
                self.assertTrue(denied)
                wait.assert_called_once_with(0.01)

    def test_persistent_permission_failure_has_one_shared_retry_deadline(self) -> None:
        process = self.process(101, b"SCCACHE_SERVER_UDS=/owned.sock\0")
        read_bytes = Path.read_bytes
        attempts = 0

        def unreadable(path: Path) -> bytes:
            nonlocal attempts
            if path == process / "environ":
                attempts += 1
                raise PermissionError("still unreadable")
            return read_bytes(path)

        with (
            patch.object(Path, "read_bytes", autospec=True, side_effect=unreadable),
            patch("kuna_tooling.client.sccache.time.monotonic", side_effect=[10, 10.1, 10.9, 11]),
            patch("kuna_tooling.client.sccache.time.sleep") as wait,
            self.assertRaisesRegex(PermissionError, "still unreadable"),
        ):
            client_processes("/owned.sock")
        self.assertEqual(attempts, 3)
        self.assertEqual(wait.call_count, 2)

    def test_reused_pid_is_not_an_exemption_for_new_work(self) -> None:
        process = self.process(101, b"SCCACHE_SERVER_UDS=/owned.sock\0", start_ticks=99)
        self.assertEqual(client_processes("/owned.sock"), [])
        (process / "stat").write_bytes(process_stat(101, 101))
        self.assertEqual(client_processes("/owned.sock"), [101])

    def test_uid_and_birth_records_do_not_decode_opaque_process_names(self) -> None:
        command = b"name) \xc3"
        self.process(101, b"SCCACHE_SERVER_UDS=/owned.sock\0", command=command)
        self.assertEqual(client_processes("/owned.sock"), [101])

    def test_other_users_environments_are_not_read(self) -> None:
        process = self.process(101, b"SCCACHE_SERVER_UDS=/owned.sock\0", uid=os.getuid() + 1)
        (process / "environ").unlink()
        (process / "environ").mkdir()
        self.assertEqual(client_processes("/owned.sock"), [])

    def test_missing_or_malformed_identity_cannot_establish_absence(self) -> None:
        self.process(101, b"SCCACHE_SERVER_UDS=/owned.sock\0")
        for relative, content in (
            ("self/stat", b"malformed"),
            ("self/stat", process_stat(os.getpid(), -1)),
            ("101/stat", b"101 (unterminated"),
            ("101/status", b"Uid:\t0\n"),
        ):
            path = self.root / relative
            original = path.read_bytes()
            path.write_bytes(content)
            try:
                with (
                    self.subTest(relative=relative, content=content),
                    self.assertRaises(RuntimeError),
                ):
                    client_processes("/owned.sock")
            finally:
                path.write_bytes(original)
        (self.root / "self/environ").unlink()
        with self.assertRaises(FileNotFoundError):
            client_processes("/owned.sock")


class SccacheSessionTests(unittest.TestCase):
    endpoint = "http://127.0.0.1:12345"

    def setUp(self) -> None:
        cleanup = ExitStack()
        self.addCleanup(cleanup.close)
        self.root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        cleanup.enter_context(
            patch.dict(os.environ, {"SCCACHE_BINARY": "/fixture/sccache"}, clear=True)
        )
        self.commands = ClientCommands(self.root, self.root)
        self.session = SccacheSession(self.root, self.commands)
        cleanup.callback(self.commands.close)
        cleanup.callback(self.session.stop, "cleanup")

    def test_session_configuration_is_owned_and_operation_overrides_do_not_leak(self) -> None:
        session = SccacheSession(
            self.root,
            self.commands,
            socket_path=self.root / "owned.sock",
            webdav_credentials=("reader", "synthetic"),
            webdav_read_only=True,
            tls_ca=self.root / "ca.pem",
        )
        environment = session.environment({"RUSTFLAGS": "--cfg=selected"})
        self.assertEqual(environment["SCCACHE_WEBDAV_RW_MODE"], "READ_ONLY")
        self.assertEqual(environment["SSL_CERT_FILE"], str((self.root / "ca.pem").resolve()))
        environment["SCCACHE_SERVER_UDS"] = "changed"
        self.assertEqual(session.environment()["SCCACHE_SERVER_UDS"], str(self.root / "owned.sock"))
        self.assertNotIn("RUSTFLAGS", session.environment())
        for key in (
            "SCCACHE_SERVER_UDS",
            "SCCACHE_CONF",
            "SCCACHE_WEBDAV_ENDPOINT",
            "SCCACHE_WEBDAV_RW_MODE",
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                session.start("invalid", "http://127.0.0.1", overrides={key: "wrong"})
        with (
            patch.dict(os.environ, {"SCCACHE_BINARY": "/fixture/renamed"}),
            self.assertRaises(ValueError),
        ):
            SccacheSession(self.root, self.commands)

    def test_unavailable_process_inventory_keeps_shutdown_and_observation_obligations(self) -> None:
        with (
            patch.object(self.session, "command", return_value={"exit_code": 0}) as command,
            patch(
                "kuna_tooling.client.sccache.client_processes",
                side_effect=PermissionError("unobservable"),
            ),
        ):
            with self.assertRaises(PermissionError):
                self.session.start("start", self.endpoint)
            with self.assertRaises(PermissionError):
                self.session.stop("cleanup")
            self.assertEqual(
                [call.args[0] for call in command.call_args_list],
                [["/fixture/sccache", "--start-server"], ["/fixture/sccache", "--stop-server"]],
            )
        with (
            patch.object(self.session, "command", return_value={"exit_code": 1}) as retry,
            patch("kuna_tooling.client.sccache.client_processes", return_value=[]),
        ):
            self.session.stop("observed-absent")
        retry.assert_called_once()

    def test_failed_and_unobservable_startups_still_own_retirement(self) -> None:
        for failure in (
            RuntimeError("start failed"),
            subprocess.TimeoutExpired("start", 1),
            KeyboardInterrupt(),
            None,
        ):
            with (
                self.subTest(failure=failure),
                patch.object(
                    self.session, "command", side_effect=failure, return_value={"exit_code": 0}
                ),
                patch("kuna_tooling.client.sccache.client_processes", return_value=[]),
                self.assertRaises(type(failure) if failure is not None else RuntimeError),
            ):
                self.session.start("start", self.endpoint)

            with (
                patch.object(self.session, "command") as stop,
                patch("kuna_tooling.client.sccache.client_processes", side_effect=[[123], []]),
                patch("kuna_tooling.client.sccache.time.sleep") as wait,
            ):
                self.session.stop("cleanup")
            stop.assert_called_once()
            self.assertEqual(stop.call_args.args[0], ["/fixture/sccache", "--stop-server"])
            wait.assert_called_once_with(0.01)
            with (
                patch.object(self.session, "command") as stopped,
                patch("kuna_tooling.client.sccache.client_processes") as observe,
            ):
                self.session.stop("again")
            stopped.assert_not_called()
            observe.assert_not_called()

    def test_failed_retirement_keeps_ownership_until_a_later_physical_absence(self) -> None:
        with patch.object(self.session, "command", return_value={"exit_code": 1}):
            self.session.start("expected-failure", self.endpoint, expect_success=False)
        for failure in ("command", "deadline"):
            with (
                self.subTest(failure=failure),
                patch.object(
                    self.session,
                    "command",
                    side_effect=RuntimeError("stop failed") if failure == "command" else None,
                ),
                patch("kuna_tooling.client.sccache.client_processes", return_value=[123]),
                patch("kuna_tooling.client.sccache.time.monotonic", side_effect=[10, 71]),
                self.assertRaises(RuntimeError),
            ):
                self.session.stop("cleanup")
        with (
            patch.object(self.session, "command", return_value={"exit_code": 1}) as stop,
            patch("kuna_tooling.client.sccache.client_processes", return_value=[]) as observe,
        ):
            self.session.stop("absent")
        stop.assert_called_once()
        self.assertGreater(observe.call_count, 0)

    @unittest.skipUnless(sys.platform == "linux", "physical sccache identity uses /proc")
    def test_failed_startup_retires_the_observed_daemon_process(self) -> None:
        processes: list[subprocess.Popen[bytes]] = []
        calls: list[str] = []

        def command(arguments: list[str], _name: str, **_options: object) -> dict[str, object]:
            calls.append(arguments[1])
            if arguments[1] == "--start-server":
                processes.append(
                    subprocess.Popen(
                        [sys.executable, "-c", "import time; time.sleep(30)"],
                        env=self.session.cache_environment(self.endpoint),
                        start_new_session=True,
                    )
                )
                raise subprocess.TimeoutExpired("startup reply", 1)
            processes[0].terminate()
            processes[0].wait(timeout=5)
            return {"argv": arguments, "exit_code": 0, "seconds": 0}

        try:
            with patch.object(self.session, "command", side_effect=command):
                with self.assertRaises(subprocess.TimeoutExpired):
                    self.session.start("start", self.endpoint)
                self.assertIn(processes[0].pid, client_processes(str(self.root / "sccache.sock")))
                self.session.stop("cleanup")
            self.assertEqual(calls, ["--start-server", "--stop-server"])
            self.assertIsNotNone(processes[0].poll())
            with self.assertRaises(ChildProcessError):
                os.waitpid(processes[0].pid, os.WNOHANG)
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)

    def test_statistics_validate_external_fields_and_wait_for_successful_writes(self) -> None:
        statistics = {
            "cache_hits": {"counts": {"Rust": 0}},
            "cache_misses": {"counts": {"Rust": 1}},
            "cache_writes": 0,
            "cache_write_errors": 0,
            "compile_fails": 1,
            "non_cacheable_compilations": 0,
            "requests_not_cacheable": 0,
            "not_cached": {},
        }
        snapshots = [
            {"stats": statistics, "external": [7]},
            {"stats": {**statistics, "cache_writes": 1}, "external": [7]},
        ]
        for successful in (False, True):
            responses = [
                subprocess.CompletedProcess([], 0, stdout=json.dumps(snapshot).encode())
                for snapshot in snapshots
            ]
            with (
                patch("kuna_tooling.client.sccache.subprocess.run", side_effect=responses) as poll,
                patch("kuna_tooling.client.sccache.time.sleep"),
            ):
                self.assertEqual(
                    self.session.stats("settlement", {}, successful_compilation=successful),
                    snapshots[1 if successful else 0],
                )
                self.assertEqual(poll.call_count, 2 if successful else 1)
        for invalid in (True, -1, "0", None, 0.5, 2**63):
            snapshot = {"stats": {**statistics, "cache_writes": invalid}}
            response = subprocess.CompletedProcess([], 0, stdout=json.dumps(snapshot).encode())
            with (
                self.subTest(invalid=invalid),
                patch("kuna_tooling.client.sccache.subprocess.run", return_value=response),
                self.assertRaises(RuntimeError),
            ):
                self.session.stats("invalid", {})
        malformed: list[object] = [
            None,
            [],
            {"stats": []},
            {"stats": {}},
            {"stats": {**statistics, "cache_hits": {"counts": {"Rust": "1"}}}},
        ]
        for snapshot in malformed:
            response = subprocess.CompletedProcess([], 0, stdout=json.dumps(snapshot).encode())
            with (
                patch("kuna_tooling.client.sccache.subprocess.run", return_value=response),
                self.assertRaises(RuntimeError),
            ):
                self.session.stats("invalid", {})


if __name__ == "__main__":
    unittest.main()
