"""Check the supplied Kuna binary over real sockets, using test-owned temporary storage."""

import argparse
import hashlib
import http.client
import io
import json
import os
import sched
import shutil
import socket
import stat
import subprocess
import tempfile
import time
import unittest
import xml.etree.ElementTree as xml
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stderr
from functools import partial
from pathlib import Path
from unittest.mock import ANY, Mock, patch

from ci_replay import publish, restore
from kuna_tooling.evidence_json import count
from kuna_tooling.http_wire import (
    ResponseObservation,
    bounded_connection,
    request_connection,
    request_with_deadline,
)
from kuna_tooling.resources import FixtureResources
from kuna_tooling.server import (
    CoreSnapshot,
    Daemon,
    binary_path,
    object_path,
    start_daemon,
    unused_port,
)


class RequestDeadlineTests(unittest.TestCase):
    def test_connect_time_is_charged_to_the_request_deadline(self) -> None:
        with (
            socket.create_server(("127.0.0.1", 0)) as listener,
            patch("kuna_tooling.http_wire.time") as clock,
            patch("kuna_tooling.http_wire.threading.Timer") as alarm,
        ):
            clock.monotonic.side_effect = (100, 103, 103)
            client = http.client.HTTPConnection("127.0.0.1", listener.getsockname()[1])
            with bounded_connection(client, timeout_seconds=10):
                alarm.assert_called_once_with(7, ANY)
                alarm.return_value.start.assert_called_once_with()

    def test_response_completion_when_watchdog_delivery_is_delayed(self) -> None:
        for fire_after_sample in (False, True):
            with self.subTest(fire_after_sample=fire_after_sample):
                result = self._request_with_delayed_watchdog(
                    body_at=104, body=b"x", fire_after_sample=fire_after_sample
                )
                self.assertEqual(result, (200, 1, hashlib.sha256(b"x").digest()))
        with self.assertRaisesRegex(TimeoutError, "^absolute request deadline expired$"):
            self._request_with_delayed_watchdog(body_at=106, body=b"x")
        with self.assertRaises(http.client.IncompleteRead):
            self._request_with_delayed_watchdog(body_at=106, body=b"")

    def _request_with_delayed_watchdog(
        self, *, body_at: int, body: bytes, fire_after_sample: bool = False
    ) -> ResponseObservation:
        with (
            socket.create_server(("127.0.0.1", 0)) as listener,
            ExitStack() as resources,
            patch("kuna_tooling.http_wire.time") as clock,
            patch("kuna_tooling.http_wire.threading.Timer") as alarm,
        ):
            clock.monotonic.return_value = 100
            client = http.client.HTTPConnection("127.0.0.1", listener.getsockname()[1])
            getresponse = client.getresponse

            def sample_then_fire() -> int:
                sampled_at = body_at
                clock.monotonic.return_value = 105
                clock.monotonic.side_effect = None
                alarm.call_args.args[1]()
                return sampled_at

            def supply_response() -> http.client.HTTPResponse:
                peer = resources.enter_context(listener.accept()[0])
                peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\n\r\n")
                response = getresponse()
                clock.monotonic.return_value = body_at
                peer.sendall(body)
                peer.shutdown(socket.SHUT_WR)
                if fire_after_sample:
                    clock.monotonic.side_effect = sample_then_fire
                return response

            with patch.object(client, "getresponse", supply_response):
                result = request_with_deadline(client, "GET", "/", None, timeout_seconds=5)
            if fire_after_sample:
                self.assertEqual(clock.monotonic.return_value, 105)
            return result

    def test_progress_does_not_renew_the_deadline_during_headers_or_body(self) -> None:
        headers = b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 2\r\n"
        for phase, prefix in (("headers", headers + b"X-Partial: "), ("body", headers + b"\r\n")):
            with self.subTest(phase=phase):
                self._expire_after_progress(prefix, response_owns_socket=phase == "body")

    def _expire_after_progress(self, prefix: bytes, *, response_owns_socket: bool) -> None:
        with (
            socket.create_server(("127.0.0.1", 0)) as listener,
            ExitStack() as resources,
            # Let one body byte complete a read while the second byte is still outstanding.
            patch("kuna_tooling.http_wire.READ_CHUNK_BYTES", 1),
            patch("kuna_tooling.http_wire.time") as clock,
        ):
            clock.monotonic.return_value = 100
            alarms = sched.scheduler(clock.monotonic, lambda _: None)

            def timer(delay: float, expire: Callable[[], None]) -> Mock:
                handle = Mock(spec_set=["start", "cancel", "join"])

                def fire_if_active() -> None:
                    if not handle.cancel.called:
                        expire()

                handle.start.side_effect = lambda: alarms.enter(delay, 0, fire_if_active)
                return handle

            def advance_to(seconds: int) -> None:
                clock.monotonic.return_value = seconds
                alarms.run(blocking=False)

            client = http.client.HTTPConnection("127.0.0.1", listener.getsockname()[1])
            peer: socket.socket | None = None
            received = bytearray()
            saw_eof = False
            recv_into = socket.socket.recv_into

            # Supply each fragment when the HTTP reader needs it. Use the real recv even after
            # expiry: a timeout exception alone doesn't prove the callback shut down the socket.
            def receive(sock: socket.socket, buffer: memoryview) -> int:
                nonlocal peer, saw_eof
                if peer is None:
                    peer = resources.enter_context(listener.accept()[0])
                    peer.sendall(prefix)
                elif len(received) == len(prefix):
                    advance_to(109)
                    peer.sendall(b"x")
                elif len(received) == len(prefix) + 1 and not saw_eof:
                    self.assertEqual(client.sock is None, response_owns_socket)
                    sock.setblocking(False)
                    with self.assertRaises(BlockingIOError):
                        sock.recv(1, socket.MSG_PEEK)

                    advance_to(110)

                count = recv_into(sock, buffer)
                received.extend(buffer[:count])
                if count == 0:
                    saw_eof = True
                return count

            with (
                patch("kuna_tooling.http_wire.threading.Timer", timer),
                patch.object(socket.socket, "recv_into", receive),
                self.assertRaisesRegex(TimeoutError, "^absolute request deadline expired$"),
            ):
                request_with_deadline(client, "GET", "/", None, timeout_seconds=10)

            self.assertEqual(received, prefix + b"x")
            self.assertTrue(saw_eof, "client did not receive EOF while the peer remained open")


class CommandLineTests(unittest.TestCase):
    def test_help_and_version_do_not_need_a_store(self) -> None:
        with tempfile.TemporaryDirectory() as work:
            for option in ("--help", "-h", "--version", "-V"):
                with self.subTest(option=option):
                    result = subprocess.run(
                        [binary_path(), option],
                        cwd=work,
                        capture_output=True,
                        timeout=5,
                        check=True,
                    )
                    self.assertEqual(result.stderr, b"")
                    if option in ("--help", "-h"):
                        for operand in (
                            b"STORAGE_DIRECTORY",
                            b"--operator-socket",
                            b"DISK_BYTES_MAX | --disk-bytes-max N",
                            b"operator socket requires Unix data mode",
                            b"kuna explore",
                        ):
                            self.assertIn(operand, result.stdout)
                    else:
                        self.assertRegex(result.stdout, rb"^kuna \d+\.\d+\.\d+[^\s]*\n$")
            self.assertEqual(list(Path(work).iterdir()), [])


class ReadmeTests(unittest.TestCase):
    def setUp(self) -> None:
        resources = FixtureResources()
        self.addCleanup(resources.close)
        self.daemon = Daemon(resources.directory(prefix="kuna-readme-"), disk_bytes_max=None)
        resources.callback(self.daemon.stop)
        self.daemon.start()

    def test_documented_capacity_defaults_match_startup(self) -> None:
        if self.daemon.log is None:
            self.fail("missing startup log")
        self.daemon.log.seek(0)
        startup = self.daemon.log.readline().decode().split()
        self.assertEqual(startup[:2], ["listening", f"127.0.0.1:{self.daemon.port}"])

        # Keep the byte values independent of the server and the human-readable units in the guides.
        defaults = [
            ("`--entries-max`", "256", "entries_max=256"),
            ("`--disk-bytes-max`", "1 GiB", "disk_bytes_max=1073741824"),
            ("`--core-pool-bytes-max`", "64 MiB", "core_pool_bytes_max=67108864"),
        ]
        for _, _, setting in defaults:
            self.assertIn(setting, startup)

        root = Path(__file__).resolve().parents[1]
        for guide in (root / "README.md", root / "docs/configuration.md"):
            with self.subTest(guide=guide.name):
                rows = [
                    [cell.strip() for cell in line.split("|")[1:3]]
                    for line in guide.read_text(encoding="utf-8").splitlines()
                    if line.startswith("|")
                ]
                for option, value, _ in defaults:
                    self.assertEqual([row for row in rows if row[0] == option], [[option, value]])

    def test_quick_start_route_output_and_stored_bytes(self) -> None:
        readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
        key = "0" * 64
        route = "/rust-ci/v1/0/0/0/"
        self.assertIn("key=$(printf '%064d' 0)", readme)
        self.assertIn(f'url="http://127.0.0.1:8080{route}$key"', readme)
        self.assertIn("http://127.0.0.1:8080/_inspect", readme)

        values = ("first version", "second version")
        self.assertIn("```text\n" + "\n".join(values) + "\n```", readme)
        for value in values:
            self.assertIn(f"--data-binary '{value}' \"$url\"", readme)
            self.assertEqual(self.daemon.request("PUT", route + key, value.encode()), (201, b""))
            self.assertEqual(self.daemon.request("GET", route + key), (200, value.encode()))

        core = json.loads(self.daemon.settled_inspection())["core"]
        self.assertIn("**62 bytes**", readme)
        self.assertEqual(core["stored_bytes"], 62)
        self.assertEqual((self.daemon.root / key).stat().st_size, 62)


class ReplayEvidenceTests(unittest.TestCase):
    def test_reproduction_binds_a_stationary_artifact_file_and_requested_history(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="kuna-replay-artifact-")
        self.addCleanup(directory.cleanup)
        executable = Path(directory.name) / "kuna"
        shutil.copyfile(binary_path(), executable)
        executable.chmod(0o500)
        expected_sha256 = hashlib.sha256(executable.read_bytes()).hexdigest()
        result = subprocess.run(
            [str(executable), "explore", "--seed", "19", "--events", "37"],
            capture_output=True,
            timeout=10,
            check=True,
        )
        record = json.loads(result.stderr)
        capture = json.loads(result.stdout)
        bookmark = capture["bookmark"]

        self.assertEqual(record["kind"], "simulation-reproduction")
        self.assertEqual(record["schema_version"], 1)
        self.assertEqual(record["executable_file_sha256"], expected_sha256)
        self.assertEqual(record["executable_file_assumption"], "unchanged_since_launch")
        self.assertEqual(hashlib.sha256(executable.read_bytes()).hexdigest(), expected_sha256)
        self.assertEqual(record["seed"], 19)
        self.assertEqual(record["event_prefix"], 37)
        self.assertEqual(
            record["config"],
            {
                "disk_bytes_max": 512,
                "entries_max": 4,
                "uploads_max": 2,
                "readers_max": 2,
            },
        )
        self.assertEqual((record["operations_max"], record["buffers_max"]), (3, 3))
        self.assertEqual(record["initial_state"], "two_complete_values_v1")
        self.assertEqual(record["scheduler_version"], 7)
        self.assertEqual(bookmark["scheduler_version"], 7)
        self.assertGreater(capture["simulation"]["settlement_events"], 0)
        self.assertLessEqual(capture["simulation"]["settlement_events"], 413)
        for field in ("source_sha256", "compiler_version", "target", "seed", "event_prefix"):
            self.assertEqual(record[field], bookmark[field])
        self.assertRegex(record["source_sha256"], r"^[0-9a-f]{64}$")
        self.assertTrue(record["build_profile"])
        self.assertIn(record["optimization_level"], ("0", "1", "2", "3", "s", "z"))
        self.assertIsInstance(record["rustflags"], str)
        self.assertIsInstance(record["debug_assertions"], bool)
        self.assertEqual(capture["status"], "passed")
        self.assertEqual(bookmark["schema_version"], 2)


class FixtureReadinessTests(unittest.TestCase):
    def test_failed_readiness_retains_roots_until_child_reaping_succeeds(self) -> None:
        for transport in ("tcp", "unix"):
            with self.subTest(transport=transport), FixtureResources() as resources:
                root = resources.directory(prefix="kuna-start-", parent=Path("/tmp"))
                endpoint = root / "http.sock" if transport == "unix" else None
                daemon = Daemon(root, unix_socket=endpoint)
                resources.callback(daemon.stop)
                inspection_responses: list[tuple[int, bytes]] = []

                def reject_inspection(
                    daemon: Daemon,
                    inspection_responses: list[tuple[int, bytes]],
                    method: str,
                    path: str,
                    body: bytes | None = None,
                    headers: dict[str, str] | None = None,
                ) -> tuple[int, bytes]:
                    response = Daemon.request(daemon, method, path, body, headers)
                    inspection_responses.append(response)
                    return 500, b"broken inspection"

                with (
                    patch.object(
                        daemon,
                        "request",
                        side_effect=partial(reject_inspection, daemon, inspection_responses),
                    ),
                    self.assertRaisesRegex(RuntimeError, "inspection returned 500"),
                ):
                    daemon.start()

                self.assertEqual(len(inspection_responses), 1)
                inspection_status, inspection_body = inspection_responses[0]
                self.assertEqual(inspection_status, 200)
                process = daemon.process
                log = daemon.log
                if process is None or log is None:
                    self.fail("failed startup lost its child or log")
                self.assertEqual(json.loads(inspection_body)["process_id"], process.pid)
                self.assertIsNone(process.poll())
                self.assertFalse(log.closed)

                with (
                    patch.object(process, "terminate"),
                    patch.object(
                        process, "wait", side_effect=subprocess.TimeoutExpired("kuna", 10)
                    ),
                    redirect_stderr(io.StringIO()) as errors,
                    self.assertRaises(subprocess.TimeoutExpired),
                ):
                    resources.close()

                self.assertIn(f"retained root: {root}", errors.getvalue())
                self.assertTrue(root.is_dir())
                if endpoint is not None:
                    self.assertTrue(stat.S_ISSOCK(endpoint.stat().st_mode))
                self.assertIs(daemon.process, process)
                self.assertIs(daemon.log, log)
                self.assertIsNone(process.poll())
                self.assertFalse(log.closed)

            self.assertIsNotNone(process.poll())
            self.assertTrue(log.closed)
            self.assertFalse(root.exists())


class NativeServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.resources = FixtureResources()
        self.addCleanup(self.resources.close)
        self.root = self.resources.directory(prefix="kuna-native-")
        self.daemon = start_daemon(self.resources, self.root)

        self.key = hashlib.sha256(b"compiler inputs, not payload").hexdigest()
        self.path = object_path(self.key)

    def test_replay_handoff_rejects_same_length_replacement(self) -> None:
        directory = self.resources.directory(prefix="kuna-replay-")
        source = directory / "original.json"
        fetched = directory / "fetched.json"
        source.write_bytes(b'{"seed":7}\n')

        producer_sha256 = publish(self.daemon, self.path, source)
        source.unlink()
        self.daemon.stop()
        self.daemon.start()
        restore(self.daemon, self.path, fetched, producer_sha256)
        self.assertEqual(fetched.read_bytes(), b'{"seed":7}\n')

        fetched.unlink()
        self.assertEqual(self.daemon.request("PUT", self.path, b'{"seed":8}\n')[0], 201)
        with self.assertRaisesRegex(ValueError, "producer SHA-256"):
            restore(self.daemon, self.path, fetched, producer_sha256)
        self.assertFalse(fetched.exists())

    def test_publication_replacement_restart_and_corruption(self) -> None:
        self.assertEqual(self.daemon.request("GET", self.path)[0], 404)
        self.assertEqual(self.daemon.request("PUT", self.path, b"old")[0], 201)
        self.assertEqual(self.daemon.request("PUT", self.path, b"new complete value")[0], 201)

        self.daemon.stop(crash=True)
        self.daemon.start()
        self.assertEqual(self.daemon.request("GET", self.path), (200, b"new complete value"))

        with (self.root / self.key).open("r+b") as stored:
            stored.seek(48)
            stored.write(b"X")
        self.assertEqual(self.daemon.request("GET", self.path)[0], 500)

        self.assertEqual(self.daemon.request("GET", self.path)[0], 404)
        cleanup_deadline = time.monotonic() + 2
        while self.daemon.snapshot()["stored_bytes"] != 0:
            if time.monotonic() >= cleanup_deadline:
                self.fail("corrupt value remained charged after its reader closed")
            time.sleep(0.01)
        self.assertFalse((self.root / self.key).exists())
        self.assertEqual(self.daemon.request("PUT", self.path, b"healthy")[0], 201)
        self.assertEqual(self.daemon.request("GET", self.path), (200, b"healthy"))

        self.daemon.stop(crash=True)
        with (self.root / self.key).open("r+b") as stored:
            stored.seek(48)
            stored.write(b"X")
        self.daemon.start()
        self.assertEqual(self.daemon.request("GET", self.path)[0], 404)
        self.assertFalse((self.root / self.key).exists())

        # A small receive window holds the verified reader before it can finish.
        # Change only this test-owned file to force a read EOF after the response headers.
        body_bytes = 8 * 1024 * 1024
        self.assertEqual(self.daemon.request("PUT", self.path, b"x" * body_bytes)[0], 201)
        with socket.create_connection(("127.0.0.1", self.daemon.port), timeout=15) as connection:
            connection.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 16384)
            connection.sendall(f"GET {self.path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
            response = http.client.HTTPResponse(connection)
            try:
                response.begin()
                self.assertEqual(response.status, 200)
                inspection_before_truncation = json.loads(
                    self.daemon.request("GET", "/_inspect")[1]
                )
                reader_connections = [
                    connection_state
                    for connection_state in inspection_before_truncation["connections"]
                    if connection_state and connection_state["reader"]
                ]
                self.assertEqual(len(reader_connections), 1)
                self.assertEqual(reader_connections[0]["phase"], "send")
                self.assertLess(reader_connections[0]["transferred_bytes"], body_bytes)

                with (self.root / self.key).open("r+b") as stored:
                    stored.truncate(48)
                connection.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
                with self.assertRaises(http.client.IncompleteRead):
                    response.read()

                inspection_after_truncation = json.loads(self.daemon.request("GET", "/_inspect")[1])
                self.assertGreater(
                    inspection_after_truncation["io_failure_count"],
                    inspection_before_truncation["io_failure_count"],
                )
                self.assertEqual(inspection_after_truncation["last_io_failure"], "UnexpectedEof")
            finally:
                response.close()

    def test_open_get_finishes_old_value_after_same_length_replacement(self) -> None:
        body_bytes = 16 * 1024 * 1024
        old_value = b"A" * body_bytes
        new_value = b"B" * body_bytes
        self.assertEqual(self.daemon.request("PUT", self.path, old_value)[0], 201)
        with socket.socket() as connection:
            # Negotiate the receive window before connecting; don't let TCP absorb all of A.
            connection.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)
            connection.settimeout(15)
            connection.connect(("127.0.0.1", self.daemon.port))
            connection.sendall(f"GET {self.path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
            with http.client.HTTPResponse(connection) as response:
                response.begin()
                self.assertEqual(response.status, 200)
                self.assertEqual(self.daemon.request("PUT", self.path, new_value)[0], 201)
                self.assertEqual(self.daemon.request("GET", self.path), (200, new_value))
                status, body = self.daemon.request("GET", "/_inspect")
                self.assertEqual(status, 200)
                readers = [row for row in json.loads(body)["connections"] if row and row["reader"]]
                self.assertEqual(len(readers), 1)
                self.assertEqual(readers[0]["phase"], "send")
                self.assertLess(readers[0]["transferred_bytes"], body_bytes)
                self.assertEqual(response.read(), old_value)

    def test_failed_publication_releases_charge_and_allows_healthy_retry(self) -> None:
        # A directory at the destination forces the real rename to fail, including as root.
        # This is a test-owned fault, not support for external writers in a live store.
        destination = self.root / self.key
        destination.mkdir()
        inspection_before = json.loads(self.daemon.request("GET", "/_inspect")[1])

        self.assertEqual(
            self.daemon.request("PUT", self.path, b"not published"),
            (507, b"publication failed\n"),
        )

        inspection_after = json.loads(self.daemon.request("GET", "/_inspect")[1])
        self.assertEqual(
            inspection_after["io_failure_count"], inspection_before["io_failure_count"] + 1
        )
        self.assertEqual(inspection_after["last_io_failure"], "Io")
        self.assertEqual(inspection_after["core"]["reserved_bytes"], 0)

        cleanup_deadline = time.monotonic() + 2
        while self.daemon.snapshot()["stored_bytes"] != 0:
            if time.monotonic() >= cleanup_deadline:
                self.fail("failed publication kept its garbage charge")
            time.sleep(0.01)
        self.assertTrue(destination.is_dir())
        self.assertEqual({path.name for path in self.root.iterdir()}, {".kuna", self.key})

        destination.rmdir()
        self.assertEqual(self.daemon.request("PUT", self.path, b"healthy retry")[0], 201)
        self.assertEqual(self.daemon.request("GET", self.path), (200, b"healthy retry"))
        # The literal charge is a 48-byte envelope plus the 13-byte value.
        self.assertEqual(self.daemon.snapshot()["stored_bytes"], 61)

    def test_same_key_uploads_conflict_until_publication(self) -> None:
        old_value = b"old complete value"
        replacement_body = b"replacement" * 16384
        self.assertEqual(self.daemon.request("PUT", self.path, old_value)[0], 201)
        with socket.create_connection(
            ("127.0.0.1", self.daemon.port), timeout=5
        ) as upload_connection:
            upload_connection.sendall(
                f"PUT {self.path} HTTP/1.1\r\nHost: localhost\r\nContent-Length: {len(replacement_body)}\r\n\r\n".encode()
            )
            upload_connection.sendall(replacement_body[:1])

            admission_deadline = time.monotonic() + 2
            while self.daemon.snapshot()["reserved_bytes"] == 0:
                if time.monotonic() >= admission_deadline:
                    self.fail("the first replacement was not admitted")
                time.sleep(0.01)

            self.assertEqual(self.daemon.request("PUT", self.path, b"conflicting value")[0], 409)
            self.assertEqual(self.daemon.request("GET", self.path), (200, old_value))

            upload_connection.sendall(replacement_body[1:])
            response = http.client.HTTPResponse(upload_connection)
            try:
                response.begin()
                self.assertEqual(response.status, 201)
                response.read()
            finally:
                response.close()

        self.assertEqual(self.daemon.request("GET", self.path), (200, replacement_body))
        self.assertEqual(self.daemon.request("PUT", self.path, b"settled replacement")[0], 201)
        self.assertEqual(self.daemon.request("GET", self.path), (200, b"settled replacement"))

    def test_retained_envelope_and_fail_closed_startup(self) -> None:
        # Specify KUNA0001 bytes independently of the server's envelope encoder.
        self.daemon.stop()
        payload = b"a retained complete value"
        envelope = (
            b"KUNA0001" + len(payload).to_bytes(8, "little") + hashlib.sha256(payload).digest()
        )
        (self.root / self.key).write_bytes(envelope + payload)
        private_upload_path = self.root / ".upload-123-456"
        private_upload_path.write_bytes(b"interrupted private bytes")

        self.daemon.start()
        self.assertEqual(self.daemon.request("GET", self.path), (200, payload))
        self.assertFalse(private_upload_path.exists())

        lock_attempt = subprocess.run(
            [str(binary_path()), str(self.root), str(unused_port())],
            capture_output=True,
            timeout=3,
            check=False,
        )
        self.assertNotEqual(lock_attempt.returncode, 0)
        self.assertEqual(self.daemon.request("GET", self.path), (200, payload))

        self.daemon.stop()
        (self.root / ".upload-42-7").write_bytes(b"another interrupted private upload")
        unknown_upload_path = self.root / ".upload-notes"
        unknown_upload_path.write_bytes(b"unrecognized user data")
        for owned in (True, False):
            if not owned:
                (self.root / ".kuna").unlink()
            startup_rejection = subprocess.run(
                [str(binary_path()), str(self.root), str(unused_port())],
                capture_output=True,
                timeout=3,
                check=False,
            )
            self.assertNotEqual(startup_rejection.returncode, 0)
            self.assertEqual(unknown_upload_path.read_bytes(), b"unrecognized user data")

    def test_bounded_buffers_and_redacted_steady_inspection(self) -> None:
        process = self.daemon.process
        if process is None:
            self.fail("startup lost its child")
        initial_inspection = json.loads(self.daemon.settled_inspection())
        self.assertEqual(initial_inspection["process_id"], process.pid)

        payload = b"opaque payload marker" * 8192

        def round_trip(index: int) -> None:
            path = self.path if index == 0 else object_path(f"{index:064x}")
            for version in range(2):
                value = bytes([index, version]) + payload
                self.assertEqual(self.daemon.request("PUT", path, value)[0], 201)
                self.assertEqual(self.daemon.request("GET", path), (200, value))

        with ThreadPoolExecutor(max_workers=4) as workers:
            list(workers.map(round_trip, range(4)))

        body = self.daemon.settled_inspection(
            headers={"Authorization": "Basic private-credential-marker"}
        )
        final_inspection = json.loads(body)
        # std's pinned bounded channel lazily creates one thread-local wait context per worker.
        # Charge the allowance once across all concurrent uploads, replacements and reads.
        for field, limit in (("application_allocations", 4), ("application_allocated_bytes", 256)):
            before = count(initial_inspection[field])
            after = count(final_inspection[field])
            self.assertGreaterEqual(after, before, field)
            self.assertLessEqual(after - before, limit, field)
        for secret in (
            b"private-credential-marker",
            b"opaque payload marker",
            self.key.encode(),
            str(self.root).encode(),
        ):
            self.assertNotIn(secret, body)

        self.assertEqual(final_inspection["file_io_concurrency_max"], 4)
        self.assertEqual(final_inspection["file_io_queue_depth"], 0)

    def test_cancelled_upload_cleanup_progresses_without_request_traffic(self) -> None:
        for entries_max in (256, 16384):
            with self.subTest(entries_max=entries_max):
                self.daemon.stop()
                self.daemon.entries_max = entries_max
                self.daemon.start()
                with socket.create_connection(
                    ("127.0.0.1", self.daemon.port), timeout=5
                ) as upload_connection:
                    upload_connection.sendall(
                        f"PUT {self.path} HTTP/1.1\r\nHost: localhost\r\nContent-Length: 100\r\n\r\npart".encode()
                    )
                    creation_deadline = time.monotonic() + 2
                    while not list(self.root.glob(".upload-*")):
                        if time.monotonic() >= creation_deadline:
                            self.fail("private upload was not created")
                        time.sleep(0.005)

                # No inspection or other request may accelerate this wait.
                cleanup_started_at = time.monotonic()
                while list(self.root.glob(".upload-*")):
                    if time.monotonic() - cleanup_started_at >= 2:
                        self.fail("idle cleanup did not reclaim the cancelled private file")
                    time.sleep(0.005)

                self.assertEqual(self.daemon.snapshot()["stored_bytes"], 0)
                self.assertEqual(self.daemon.snapshot()["reserved_bytes"], 0)
                self.assertEqual(self.daemon.request("PUT", self.path, b"healthy suffix")[0], 201)
                self.assertEqual(self.daemon.request("GET", self.path), (200, b"healthy suffix"))
                self.daemon.stop()
                (self.root / self.key).unlink()

    def test_interrupted_replacement_preserves_old_and_releases_reservation(self) -> None:
        self.assertEqual(self.daemon.request("PUT", self.path, b"old")[0], 201)
        with socket.create_connection(
            ("127.0.0.1", self.daemon.port), timeout=5
        ) as upload_connection:
            upload_connection.sendall(
                f"PUT {self.path} HTTP/1.1\r\nHost: localhost\r\nContent-Length: 1000\r\n\r\npartial".encode()
            )

            admission_deadline = time.monotonic() + 2
            while not (
                self.daemon.snapshot()["reserved_bytes"] == 1048
                and any(path.is_file() for path in self.root.glob(".upload-*"))
            ):
                if time.monotonic() >= admission_deadline:
                    self.fail("replacement never held its full reservation and private file")
                time.sleep(0.01)

        snapshot: CoreSnapshot | None = None
        for _ in range(300):
            snapshot = self.daemon.snapshot()
            if (
                snapshot["reserved_bytes"] == 0
                and snapshot["stored_bytes"] == 51
                and not list(self.root.glob(".upload-*"))
            ):
                break
            time.sleep(0.01)

        assert snapshot is not None
        self.assertEqual(snapshot["reserved_bytes"], 0)
        self.assertEqual(snapshot["stored_bytes"], 51)
        self.assertEqual(self.daemon.request("GET", self.path), (200, b"old"))
        self.assertEqual(list(self.root.glob(".upload-*")), [])

    def test_probe_round_trip_and_read_only_discovery(self) -> None:
        probe = "/rust-ci/v1/.sccache_check"
        self.assertEqual(self.daemon.request("GET", probe), (404, b""))
        self.assertEqual(self.daemon.request("PUT", probe, b"Hello, World!")[0], 201)
        self.assertEqual(self.daemon.request("GET", probe), (200, b"Hello, World!"))

        with self.daemon.expect_unchanged_core():
            self.assertEqual(self.daemon.request("PROPFIND", "/", b"", {"Depth": "0"})[0], 207)
            status, body = self.daemon.request(
                "PROPFIND", "/rust-ci/v1/", b"<allprop/>", {"Depth": "0"}
            )
            self.assertEqual(status, 207)
            properties = xml.fromstring(body)
            self.assertEqual(properties.tag, "{DAV:}multistatus")
            self.assertEqual(properties.findtext("./{DAV:}response/{DAV:}href"), "/rust-ci/v1/")
            self.assertEqual(
                properties.findtext("./{DAV:}response/{DAV:}propstat/{DAV:}status"),
                "HTTP/1.1 200 OK",
            )
            self.assertEqual(
                properties.findtext(".//{DAV:}getlastmodified"), "Thu, 01 Jan 1970 00:00:00 GMT"
            )
            self.assertIsNotNone(properties.find(".//{DAV:}resourcetype/{DAV:}collection"))
            self.assertEqual(self.daemon.request("MKCOL", "/rust-ci/v1/")[0], 405)

    def test_malformed_framing_oversize_and_traversal(self) -> None:
        requests = [
            b"PUT / HTTP/1.1\r\nContent-Length: 1\r\nContent-Length: 2\r\n\r\nx",
            b"PUT / HTTP/1.1\r\nContent-Length: 1\r\nTransfer-Encoding: chunked\r\n\r\nx",
            b"PROPFIND / HTTP/1.1\r\nDepth: infinity\r\n\r\n",
        ]
        for request in requests:
            self.assertEqual(self.daemon.request_raw(request), (400, b"invalid request\n"))

        self.assertEqual(self.daemon.request("GET", "/../../etc/passwd"), (404, b"not found\n"))
        self.assertEqual(self.daemon.request("GET", self.path), (404, b""))
        oversized = f"PUT {self.path} HTTP/1.1\r\nContent-Length: 67108865\r\n\r\n".encode()
        self.assertEqual(self.daemon.request_raw(oversized), (413, b"upload rejected\n"))
        self.assertEqual(self.daemon.snapshot()["reserved_bytes"], 0)

    def test_maximum_object_round_trip(self) -> None:
        # Distinguish dropped or reordered chunks without keeping two 64 MiB buffers.
        expected = hashlib.sha256()
        upload = http.client.HTTPConnection("127.0.0.1", self.daemon.port, timeout=15)
        try:
            upload.putrequest("PUT", self.path)
            upload.putheader("Content-Length", "67108864")
            upload.endheaders()
            for index in range(64):
                chunk = bytes([index]) * (1024 * 1024)
                expected.update(chunk)
                upload.send(chunk)
            with upload.getresponse() as response:
                self.assertEqual((response.status, response.read()), (201, b""))
        finally:
            upload.close()

        download = http.client.HTTPConnection("127.0.0.1", self.daemon.port, timeout=15)
        self.assertEqual(
            request_connection(download, "GET", self.path, None),
            ResponseObservation(200, 67108864, expected.digest()),
        )

    def test_rejected_requests_preserve_cached_bytes_and_storage_charges(self) -> None:
        self.assertEqual(self.daemon.request("PUT", self.path, b"retained")[0], 201)
        before = self.daemon.snapshot()
        files_before = {path.name: path.read_bytes() for path in self.root.iterdir()}

        # Fill the independently specified 8 KiB request-prefix buffer without ending the head.
        prefix = f"PUT {self.path} HTTP/1.1\r\nContent-Length: 100\r\nX-Pad: ".encode()
        unterminated_head = prefix + b"x" * (8192 - len(prefix))
        requests = [
            (f"PUT {self.path} HTTP/1.1\r\n\r\n".encode(), 411),
            (f"GET {self.path} HTTP/1.1\r\nContent-Length: 1\r\n\r\nx".encode(), 400),
            (unterminated_head, 431),
            (
                b"PROPFIND /rust-ci/v1/ HTTP/1.1\r\nDepth: 0\r\nContent-Length: 1025\r\n\r\n",
                413,
            ),
        ]
        for request, expected_status in requests:
            with self.subTest(expected_status=expected_status):
                self.assertEqual(self.daemon.request_raw(request), (expected_status, b""))
                self.assertEqual(self.daemon.snapshot(), before)
                self.assertEqual(
                    {path.name: path.read_bytes() for path in self.root.iterdir()}, files_before
                )

        self.assertEqual(self.daemon.request("GET", self.path), (200, b"retained"))
        self.assertEqual(self.daemon.request("PUT", self.path, b"healthy retry")[0], 201)
        self.assertEqual(self.daemon.request("GET", self.path), (200, b"healthy retry"))

    def test_impossible_upload_preserves_values_before_pressure_eviction(self) -> None:
        self.daemon.stop()
        self.daemon = start_daemon(self.resources, self.root, disk_bytes_max=104, entries_max=4)
        retained = {
            hashlib.sha256(b"first retained key").hexdigest(): b"aaaa",
            hashlib.sha256(b"second retained key").hexdigest(): b"bbbb",
        }
        for key, payload in retained.items():
            self.assertEqual(self.daemon.request("PUT", object_path(key), payload)[0], 201)

        # Independent envelope expectations: two (4 + 48)-byte charges fill 104 bytes.
        core_before = json.loads(self.daemon.request("GET", "/_inspect")[1])["core"]
        self.assertEqual((core_before["stored_bytes"], core_before["reserved_bytes"]), (104, 0))
        files_before = {path.name: path.read_bytes() for path in self.root.iterdir()}
        for path in (self.path, object_path(next(iter(retained))), self.path):
            # A 57-byte body needs 105 bytes, even for a replacement. Send only the head
            # so rejection cannot depend on receiving or creating a private body first.
            self.assertEqual(
                self.daemon.request_raw(
                    f"PUT {path} HTTP/1.1\r\nContent-Length: 57\r\n\r\n".encode()
                ),
                (507, b"upload rejected\n"),
            )
        oversized = f"PUT {self.path} HTTP/1.1\r\nContent-Length: 67108865\r\n\r\n".encode()
        self.assertEqual(self.daemon.request_raw(oversized)[0], 413)

        core_after = json.loads(self.daemon.request("GET", "/_inspect")[1])["core"]
        for field in ("stored_bytes", "reserved_bytes", "entries", "uploads", "readers"):
            self.assertEqual(core_after[field], core_before[field], field)
        self.assertEqual(
            core_after["admission_rejection_count"], core_before["admission_rejection_count"] + 4
        )
        self.assertEqual(core_after["last_admission_failure"], "Oversize")
        self.assertEqual(
            {path.name: path.read_bytes() for path in self.root.iterdir()}, files_before
        )
        self.assertEqual(list(self.root.glob(".upload-*")), [])
        for key, payload in retained.items():
            self.assertEqual(self.daemon.request("GET", object_path(key)), (200, payload))

        # A healthy 52-byte charge still admits after exactly one of the two values is evicted.
        self.assertEqual(self.daemon.request("PUT", self.path, b"cccc")[0], 201)
        self.assertEqual(self.daemon.request("GET", self.path), (200, b"cccc"))
        responses = [self.daemon.request("GET", object_path(key)) for key in retained]
        self.assertEqual(sorted(status for status, _ in responses), [200, 404])
        for payload, response in zip(retained.values(), responses, strict=True):
            if response[0] == 200:
                self.assertEqual(response[1], payload)
        snapshot = self.daemon.snapshot()
        self.assertEqual((snapshot["stored_bytes"], snapshot["reserved_bytes"]), (104, 0))
        self.assertEqual(list(self.root.glob(".upload-*")), [])

    def test_pressure_preserves_a_recent_value_after_replacement(self) -> None:
        self.daemon.stop()
        self.daemon = start_daemon(self.resources, self.root, disk_bytes_max=196, entries_max=4)

        # Four one-byte values fit. Replacing A frees its first slot for D.
        for key, body in (("a", b"A"), ("b", b"B"), ("c", b"C"), ("a", b"x"), ("d", b"D")):
            self.assertEqual(self.daemon.request("PUT", object_path(key * 64), body)[0], 201)
        recent = object_path("d" * 64)
        self.assertEqual(self.daemon.request("GET", recent), (200, b"D"))

        # Reading B must not refresh its age. Let the close release its pin before eviction.
        oldest = object_path("b" * 64)
        self.assertEqual(self.daemon.request("GET", oldest), (200, b"B"))
        self.daemon.settled_inspection()
        self.assertEqual(self.daemon.request("PUT", object_path("e" * 64), b"E")[0], 201)
        self.assertEqual(self.daemon.request("GET", oldest), (404, b""))
        self.assertEqual(self.daemon.request("GET", recent), (200, b"D"))

    def test_pressure_admission_reclaims_several_values_before_creating_the_upload(self) -> None:
        self.daemon.stop()
        self.daemon = start_daemon(self.resources, self.root, disk_bytes_max=524672, entries_max=32)
        retained = {
            hashlib.sha256(f"small-{index}".encode()).hexdigest(): bytes([index]) * 65536
            for index in range(8)
        }
        for key, value in retained.items():
            self.assertEqual(self.daemon.request("PUT", object_path(key), value)[0], 201)

        # Eight literal 65,584-byte charges fill the store. The new 196,656-byte charge
        # needs three victims. A successful response alone would miss an incorrect value/charge.
        self.assertEqual(self.daemon.snapshot()["stored_bytes"], 524672)
        payload = b"large" * 39321 + b"end"
        self.assertEqual(len(payload), 196608)
        self.assertEqual(self.daemon.request("PUT", self.path, payload)[0], 201)
        self.assertEqual(self.daemon.request("GET", self.path), (200, payload))

        hit_count = 0
        for key, expected_body in retained.items():
            status, response_body = self.daemon.request("GET", object_path(key))
            if status == 200:
                hit_count += 1
                self.assertEqual(response_body, expected_body)
            else:
                self.assertEqual(status, 404)
        self.assertEqual(hit_count, 5)
        snapshot = self.daemon.snapshot()
        self.assertEqual((snapshot["stored_bytes"], snapshot["reserved_bytes"]), (524576, 0))
        self.assertEqual(list(self.root.glob(".upload-*")), [])
        object_paths = [path for path in self.root.iterdir() if len(path.name) == 64]
        self.assertEqual(len(object_paths), 6)
        self.assertEqual(sum(path.stat().st_size for path in object_paths), 524576)
        self.assertEqual((self.root / self.key).read_bytes()[48:], payload)

    def test_upload_charge_exact_fit_and_empty_body_boundaries(self) -> None:
        self.daemon.stop()
        # Literal limits keep the expected 48-byte envelope independent of production facts.
        for disk_bytes_max, body_bytes in ((104, 56), (48, 0)):
            with self.subTest(disk_bytes_max=disk_bytes_max, body_bytes=body_bytes):
                root = self.root / str(disk_bytes_max)
                root.mkdir()
                daemon = start_daemon(
                    self.resources, root, disk_bytes_max=disk_bytes_max, entries_max=4
                )
                payload = b"x" * body_bytes
                self.assertEqual(daemon.request("PUT", self.path, payload)[0], 201)
                self.assertEqual(daemon.request("GET", self.path), (200, payload))
                self.assertEqual(daemon.snapshot()["stored_bytes"], disk_bytes_max)
                self.assertEqual(daemon.request("PUT", self.path, payload + b"x")[0], 507)
                self.assertEqual(daemon.request("GET", self.path), (200, payload))
                self.assertEqual(daemon.snapshot()["stored_bytes"], disk_bytes_max)
                self.assertEqual(daemon.snapshot()["reserved_bytes"], 0)
                self.assertEqual(list(root.glob(".upload-*")), [])
                daemon.stop()

    def test_entry_and_byte_limits_are_independent_and_survive_restart(self) -> None:
        self.daemon.stop()
        for label, entries_max, disk_bytes_max, operation_count, retained_value_count in [
            ("entries", 2, 4096, 5, 2),
            ("bytes", 512, 104, 5, 2),
            ("raised", 512, 1048576, 300, 300),
        ]:
            with self.subTest(label=label):
                root = self.root / label
                root.mkdir()
                daemon = start_daemon(
                    self.resources, root, disk_bytes_max=disk_bytes_max, entries_max=entries_max
                )
                expected_values: dict[str, bytes] = {}
                for index in range(operation_count):
                    key = hashlib.sha256(f"configured-{index}".encode()).hexdigest()
                    payload = index.to_bytes(4, "little")
                    expected_values[key] = payload
                    self.assertEqual(daemon.request("PUT", object_path(key), payload)[0], 201)

                retained_values = {
                    key: value for key, value in expected_values.items() if (root / key).exists()
                }
                self.assertEqual(len(retained_values), retained_value_count)
                self.assertEqual(daemon.snapshot()["stored_bytes"], retained_value_count * 52)
                self.assertEqual(daemon.snapshot()["disk_bytes_max"], disk_bytes_max)
                if label == "raised":
                    page = json.loads(daemon.request("GET", "/_inspect?slot=496")[1])["core"]
                    self.assertEqual(
                        [entry["slot"] for entry in page["entries"]], list(range(496, 512))
                    )
                    self.assertIsNone(page["next_slot"])

                daemon.stop(crash=True)
                daemon.start()
                for key, value in retained_values.items():
                    self.assertEqual(daemon.request("GET", object_path(key)), (200, value))
                daemon.stop()

    def test_recovery_discards_excess_value_when_byte_budget_shrinks(self) -> None:
        values = {"a" * 64: b"AAAA", "b" * 64: b"BBBB"}
        for key, body in values.items():
            self.assertEqual(self.daemon.request("PUT", object_path(key), body)[0], 201)
        self.assertEqual(self.daemon.snapshot()["stored_bytes"], 104)

        self.daemon.stop()
        self.daemon = start_daemon(self.resources, self.root, disk_bytes_max=52)

        # Directory order isn't promised. Either whole object fits, but not both.
        names = {path.name for path in self.root.iterdir()}
        self.assertIn(names, [{".kuna", key} for key in values])
        expected = {
            key: (200, body) if key in names else (404, b"") for key, body in values.items()
        }
        for key, response in expected.items():
            self.assertEqual(self.daemon.request("GET", object_path(key)), response)
        self.assertEqual(self.daemon.snapshot()["stored_bytes"], 52)

        self.daemon.stop()
        self.daemon = start_daemon(self.resources, self.root)
        for key, response in expected.items():
            self.assertEqual(self.daemon.request("GET", object_path(key)), response)
        self.assertEqual(self.daemon.snapshot()["stored_bytes"], 52)

    def test_invalid_startup_limits_preserve_storage_before_recovery_and_bind(self) -> None:
        unmarked = self.root / "unmarked"
        unmarked.mkdir()
        marked = self.root / "marked"
        marked.mkdir()
        (marked / ".kuna").write_bytes(b"")
        (marked / ".upload-1-1").write_bytes(b"private bytes must survive rejection")

        for root, options, diagnostic in [
            (unmarked, ["--entries-max", "0"], b"InvalidConfig"),
            (marked, ["--core-pool-bytes-max", "1"], b"Core pools require"),
        ]:
            with self.subTest(store=root.name):
                storage_before_startup = {path.name: path.read_bytes() for path in root.iterdir()}
                # The running daemon owns the port. Validation must report the limit, not a bind error.
                startup_rejection = subprocess.run(
                    [str(binary_path()), str(root), str(self.daemon.port), *options],
                    capture_output=True,
                    timeout=3,
                    check=False,
                )
                self.assertNotEqual(startup_rejection.returncode, 0)
                self.assertIn(diagnostic, startup_rejection.stderr)
                self.assertEqual(
                    {path.name: path.read_bytes() for path in root.iterdir()},
                    storage_before_startup,
                )
        self.assertEqual(self.daemon.request("GET", "/_inspect")[0], 200)

    def test_pressure_remains_bounded(self) -> None:
        self.daemon.stop()
        self.daemon = start_daemon(self.resources, self.root, disk_bytes_max=1024)
        key: str | None = None
        for index in range(24):
            key = hashlib.sha256(str(index).encode()).hexdigest()
            status, _ = self.daemon.request("PUT", object_path(key), b"x" * 700)
            self.assertEqual(status, 201)
            snapshot = self.daemon.snapshot()
            self.assertLessEqual(snapshot["reserved_bytes"] + snapshot["stored_bytes"], 1024)
        self.assertLessEqual(sum(path.stat().st_size for path in self.root.iterdir()), 1024)

        # A directory at the victim name makes unlink fail even for a privileged
        # test process. Core must keep the storage charge and report the I/O failure.
        assert key is not None
        victim = self.root / key
        preserved = self.root / "preserved-fixture"
        victim.rename(preserved)
        victim.mkdir()

        self.assertEqual(self.daemon.request("PUT", self.path, b"x" * 700)[0], 507)
        inspection = json.loads(self.daemon.request("GET", "/_inspect")[1])
        self.assertEqual(inspection["core"]["stored_bytes"], 748)
        self.assertEqual(inspection["core"]["reserved_bytes"], 0)
        self.assertEqual(inspection["io_failure_count"], 1)
        self.assertEqual(inspection["last_io_failure"], "Io")

        victim.rmdir()
        preserved.rename(victim)
        self.assertEqual(self.daemon.request("PUT", self.path, b"x" * 700)[0], 201)


class UnixServingTests(unittest.TestCase):
    def setUp(self) -> None:
        # Keep paths short enough for sockaddr_un on both supported native platforms.
        self.resources = FixtureResources()
        self.addCleanup(self.resources.close)
        self.work = self.resources.directory(prefix="kuna-unix-", parent=Path("/tmp"))
        self.store = self.work / "store"
        self.store.mkdir(mode=0o700)
        self.runtime = self.work / "run"
        self.runtime.mkdir(mode=0o700)
        self.endpoint = self.runtime / "http.sock"
        self.daemon = Daemon(self.store, unix_socket=self.endpoint)
        self.resources.callback(self.daemon.stop)

    def rejected_start(self, store: Path, endpoint: Path) -> None:
        result = subprocess.run(
            [str(binary_path()), str(store), "--unix-socket", str(endpoint)],
            capture_output=True,
            timeout=10,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(str(self.work).encode(), result.stdout + result.stderr)

    def test_unix_serving_preserves_complete_bytes_and_inspection(self) -> None:
        self.daemon.start()
        process = self.daemon.process
        if process is None:
            self.fail("startup lost its child")
        status, body = self.daemon.request("GET", "/_inspect")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["process_id"], process.pid)
        self.assertTrue(stat.S_ISSOCK(self.endpoint.stat().st_mode))
        self.assertEqual(stat.S_IMODE(self.endpoint.stat().st_mode), 0o660)
        path = object_path("a" * 64)
        for body in (b"old", b"replacement" * 8192):
            self.assertEqual(self.daemon.request("PUT", path, body)[0], 201)
            self.assertEqual(self.daemon.request("GET", path), (200, body))
            self.assertEqual((self.store / ("a" * 64)).read_bytes()[48:], body)
        self.assertEqual(self.daemon.request("GET", "/_inspect?slot=0")[0], 200)
        self.assertEqual(
            self.daemon.request_raw(b"GET /_inspect HTTP/1.1\r\nHost: localhost\r\n\r\n")[0],
            200,
        )
        if self.daemon.log is None:
            self.fail("missing daemon log")
        self.daemon.log.seek(0)
        startup = self.daemon.log.read()
        self.assertIn(b"listening unix ", startup)
        self.assertNotIn(str(self.work).encode(), startup)

        self.daemon.stop(remove_socket=True)
        self.assertIsNotNone(process.poll())
        self.assertFalse(self.endpoint.exists())

    def test_requested_socket_cleanup_preserves_a_different_file(self) -> None:
        self.daemon.start()
        self.daemon.stop()
        replacement = self.runtime / "other-file"
        replacement.write_bytes(b"separately owned")
        replacement.replace(self.endpoint)
        with self.assertRaisesRegex(RuntimeError, "endpoint was replaced"):
            self.daemon.stop(remove_socket=True)
        self.assertEqual(self.endpoint.read_bytes(), b"separately owned")

    def test_existing_and_stale_endpoints_are_never_replaced(self) -> None:
        self.daemon.start()
        original_inode = self.endpoint.stat().st_ino
        other_store = self.work / "other-store"
        other_store.mkdir(mode=0o700)
        self.rejected_start(other_store, self.endpoint)
        self.assertEqual(self.endpoint.stat().st_ino, original_inode)
        self.assertEqual(self.daemon.request("GET", "/_inspect")[0], 200)

        self.daemon.stop()
        self.rejected_start(other_store, self.endpoint)
        self.assertEqual(self.endpoint.stat().st_ino, original_inode)
        reserved = self.runtime / "reserved.sock"
        reserved.write_bytes(b"unrelated file")
        self.rejected_start(other_store, reserved)
        self.assertEqual(reserved.read_bytes(), b"unrelated file")
        alias = self.runtime / "alias.sock"
        alias.symlink_to(reserved)
        self.rejected_start(other_store, alias)
        self.assertTrue(alias.is_symlink())
        self.assertEqual(reserved.read_bytes(), b"unrelated file")

    def test_unix_mode_refuses_exposed_storage_and_runtime_directories(self) -> None:
        self.store.chmod(0o755)
        self.rejected_start(self.store, self.endpoint)
        self.assertFalse((self.store / ".kuna").exists())
        self.assertFalse(self.endpoint.exists())
        self.store.chmod(0o700)
        for mode in (0o755, 0o770):
            self.runtime.chmod(mode)
            self.rejected_start(self.store, self.endpoint)
            self.assertFalse(self.endpoint.exists())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--binary", type=Path)
    options, remaining = parser.parse_known_args()
    if options.binary is not None:
        os.environ["KUNA_BINARY"] = str(options.binary.resolve())
    unittest.main(argv=[__file__, *remaining])
