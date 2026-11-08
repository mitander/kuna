"""Check the fixture-process observation boundary with focused kernel-file facts."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kuna_tooling.sccache import client_processes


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
        proc = patch("kuna_tooling.sccache.Path", return_value=self.root)
        proc.start()
        self.addCleanup(proc.stop)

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
            ):
                if start_ticks < 100:
                    self.assertEqual(client_processes("/owned.sock"), [])
                    self.assertEqual(attempts, [])
                else:
                    with self.assertRaises(PermissionError):
                        client_processes("/owned.sock")
                    self.assertEqual(attempts, [process / "environ"])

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


if __name__ == "__main__":
    unittest.main()
