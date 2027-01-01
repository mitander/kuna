"""Check the supplied Kuna binary over real sockets, using test-owned temporary storage."""

import argparse
import hashlib
import http.client
import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import xml.etree.ElementTree as xml
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, redirect_stderr
from pathlib import Path
from unittest.mock import ANY, patch

from ci_replay import publish, restore
from kuna_tooling.evidence_files import EvidenceFiles
from kuna_tooling.evidence_json import count
from kuna_tooling.http_wire import (
    ResponseObservation,
    bounded_connection,
    request_connection,
    request_with_deadline,
)
from kuna_tooling.resources import FixtureResources
from kuna_tooling.server import (
    Daemon,
    binary_path,
    object_path,
    start_daemon,
    unused_port,
)
from test_access_permissions import render_proxy_profile


class RequestDeadlineTests(unittest.TestCase):
    def test_request_deadline_includes_connect_time(self) -> None:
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

    def test_request_deadline_uses_completion_time_not_watchdog_delivery(self) -> None:
        for fire_after_sample in (False, True):
            with self.subTest(fire_after_sample=fire_after_sample):
                result = self._request_with_delayed_watchdog(
                    body_at_seconds=104, body=b"x", fire_after_sample=fire_after_sample
                )
                self.assertEqual(result, (200, 1, hashlib.sha256(b"x").digest()))
        with self.assertRaisesRegex(TimeoutError, "^absolute request deadline expired$"):
            self._request_with_delayed_watchdog(body_at_seconds=106, body=b"x")
        with self.assertRaises(http.client.IncompleteRead):
            self._request_with_delayed_watchdog(body_at_seconds=106, body=b"")

    def _request_with_delayed_watchdog(
        self, *, body_at_seconds: int, body: bytes, fire_after_sample: bool = False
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
                sampled_at_seconds = body_at_seconds
                clock.monotonic.return_value = 105
                clock.monotonic.side_effect = None
                alarm.call_args.args[1]()
                return sampled_at_seconds

            def supply_response() -> http.client.HTTPResponse:
                peer = resources.enter_context(listener.accept()[0])
                peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\n\r\n")
                response = getresponse()
                clock.monotonic.return_value = body_at_seconds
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

    def test_request_deadline_never_resets_on_header_or_body_progress(self) -> None:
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
            patch("kuna_tooling.http_wire.threading.Timer", spec_set=True) as alarm,
        ):
            clock.monotonic.return_value = 100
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
                    alarm.return_value.start.assert_called()
                    peer = resources.enter_context(listener.accept()[0])
                    peer.sendall(prefix)
                elif len(received) == len(prefix):
                    clock.monotonic.return_value = 109
                    peer.sendall(b"x")
                elif len(received) == len(prefix) + 1 and not saw_eof:
                    self.assertEqual(client.sock is None, response_owns_socket)
                    sock.setblocking(False)
                    with self.assertRaises(BlockingIOError):
                        sock.recv(1, socket.MSG_PEEK)

                    # Progress must leave the original watchdog active at its deadline.
                    clock.monotonic.return_value = 110
                    alarm.assert_called_once_with(10, ANY)
                    alarm.return_value.start.assert_called_once_with()
                    alarm.return_value.cancel.assert_not_called()
                    alarm.call_args.args[1]()

                count = recv_into(sock, buffer)
                received.extend(buffer[:count])
                if count == 0:
                    saw_eof = True
                return count

            with (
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

    @unittest.skipUnless(sys.platform == "linux", "Linux Unix socket diagnostics")
    def test_shutdown_capture_rejects_replaced_name_before_stop(self) -> None:
        config = Path(__file__).resolve().parents[1] / "config"
        with tempfile.TemporaryDirectory() as work, socket.socket(socket.AF_UNIX) as listener:
            path = Path(work) / "data.sock"
            listener.bind(str(path))
            listener.listen()
            number = os.fstat(listener.fileno()).st_ino
            probe = [
                sys.executable,
                "-ESB",
                "-c",
                "import check_stopped as c, sys; p = c.Path(sys.argv[2]); c.check_binding(int(sys.argv[1]), p, p.lstat())",
                str(number),
                str(path),
            ]
            subprocess.run(probe, cwd=config, timeout=5, check=True)
            path.unlink()
            with socket.socket(socket.AF_UNIX) as replacement:
                replacement.bind(str(path))
            before = path.lstat()
            refused = subprocess.run(probe, cwd=config, timeout=5, capture_output=True)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn(b"listener does not match pinned name", refused.stderr)
            self.assertEqual(path.lstat(), before)

    def test_check_config_never_recovers_or_binds(self) -> None:
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            store = root / "store"
            store.mkdir(mode=0o700)
            (store / ".kuna").touch()
            private = store / ".upload-1-1"
            private.write_bytes(b"not yet published")
            endpoint = root / "data.sock"
            arguments = [binary_path(), "--check-config", store, "--unix-socket", endpoint]
            for limit, message in [("67108864", b"valid arguments:"), ("1", b"Core pools require")]:
                result = subprocess.run(
                    [*arguments, "--core-pool-bytes-max", limit], capture_output=True, timeout=5
                )
                self.assertEqual(result.returncode == 0, limit != "1")
                self.assertIn(message, result.stdout + result.stderr)
                self.assertEqual(private.read_bytes(), b"not yet published")
                self.assertFalse(os.path.lexists(endpoint))

    def test_manual_profile_checks_trial_and_separate_cold_settings(self) -> None:
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            templates = root / "source/config"
            shutil.copytree(Path(__file__).resolve().parents[1] / "config", templates)
            (root / "bin").mkdir()
            (root / "bin/kuna").symlink_to(binary_path().resolve())
            units = root / "etc/systemd/system"
            units.mkdir(parents=True)
            for name in ("kuna.service", "kuna-verifier.service", "kuna-proxy.service"):
                shutil.copyfile(templates / name, units / name)
            proxy = Path("/etc/kuna/proxy")
            staged = root / "etc/kuna/proxy"
            (staged / "verifier").mkdir(parents=True)
            for template, output in (
                ("protected.nginx.conf", "nginx.conf"),
                ("verifier.conf", "verifier/nginx.conf"),
            ):
                (staged / output).write_text(
                    render_proxy_profile(
                        templates / template,
                        certificate=proxy / "tls.pem",
                        key=proxy / "tls.key",
                        endpoint=Path("/run/kuna/data.sock"),
                        operator_endpoint=Path("/run/kuna/operator.sock"),
                        cache_port=18443,
                        operator_port=19443,
                        account_paths={
                            "CACHE_ACCOUNTS": proxy / "cache.htpasswd",
                            "WRITER_ACCOUNTS": proxy / "writers.htpasswd",
                            "OPERATOR_ACCOUNTS": proxy / "operators.htpasswd",
                        },
                    )
                )
            args = ["python3", "-ISB", str(templates / "check_config.py"), "--root", work]
            capacity = root / "etc/kuna/capacity.env"
            trial = b"KUNA_ENTRIES_MAX=256\nKUNA_DISK_BYTES_MAX=1073741824\nKUNA_CORE_POOL_BYTES_MAX=67108864\n"
            for settings, reason in (
                (None, b"capacity.env"),
                ((templates / "capacity.env.example").read_bytes(), b"replace the placeholder"),
                (trial.splitlines(keepends=True)[0], b"missing KUNA_DISK_BYTES_MAX"),
                (trial.replace(b"256", b"do-not-disclose"), b"KUNA_ENTRIES_MAX"),
                (trial.replace(b"256", b"0"), b"InvalidConfig"),
                (trial.replace(b"1073741824", b"47"), b"InvalidConfig"),
                (trial.replace(b"67108864", b"1"), b"Core pools require"),
                (trial + trial, b"duplicate"),
                (trial, b"entries_max=256 disk_bytes_max=1073741824"),
            ):
                if settings is not None:
                    capacity.write_bytes(settings)
                result = subprocess.run(args, cwd=work, capture_output=True, timeout=5)
                self.assertIn(reason, result.stdout + result.stderr)
                self.assertNotIn(b"do-not-disclose", result.stdout + result.stderr)
                self.assertEqual(result.returncode == 0, settings == trial)

            cold = [*args, "--store", "/var/lib/kuna-next", "--capacity", "/etc/kuna/next.env"]
            (capacity.parent / "next.env").write_bytes(trial.replace(b"256", b"32"))
            backend = units / "kuna.service"
            original = backend.read_text()
            for count in (1, 3):
                backend.write_text(
                    original.replace("/var/lib/kuna", "/var/lib/kuna-next", count).replace(
                        "capacity.env", "next.env"
                    )
                )
                result = subprocess.run(cold, capture_output=True, timeout=5)
                self.assertEqual(result.returncode == 0, count == 3)
                self.assertIn(
                    b"entries_max=32" if count == 3 else b"ReadWritePaths",
                    result.stdout + result.stderr,
                )
            self.assertEqual(capacity.read_bytes(), trial)
            (staged / "verifier/nginx.conf").write_bytes(b"@@CHECK_SOCKET@@ do-not-disclose")
            result = subprocess.run(cold, capture_output=True, timeout=5)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"nginx placeholders", result.stderr)
            self.assertNotIn(b"do-not-disclose", result.stdout + result.stderr)
            self.assertFalse((root / "var").exists())
            self.assertFalse((root / "run").exists())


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

    def test_quick_start_stores_and_returns_the_documented_bytes(self) -> None:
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
    def test_reproduction_binds_artifact_digest_and_requested_history(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="kuna-replay-artifact-")
        self.addCleanup(directory.cleanup)
        executable = Path(directory.name) / "kuna"
        shutil.copyfile(binary_path(), executable)
        executable.chmod(0o500)
        executable_sha256_expected = hashlib.sha256(executable.read_bytes()).hexdigest()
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
        self.assertEqual(record["executable_file_sha256"], executable_sha256_expected)
        self.assertEqual(record["executable_file_assumption"], "unchanged_since_launch")
        self.assertEqual(
            hashlib.sha256(executable.read_bytes()).hexdigest(), executable_sha256_expected
        )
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


def rejected_start(root: Path, *arguments: str) -> subprocess.CompletedProcess[bytes]:
    result = subprocess.run([binary_path(), root, *arguments], capture_output=True, timeout=5)
    if not result.returncode:
        raise AssertionError(f"unexpected startup success: {arguments}")
    return result


def store_files(root: Path, expected: set[str]) -> dict[str, bytes]:
    names = {path.name for path in root.iterdir()}
    if names != expected:
        raise AssertionError(
            f"missing files: {expected - names}, unexpected files: {names - expected}"
        )
    files = EvidenceFiles(root)
    return {name: files.read(name) for name in names}


def wait_for(condition: Callable[[], bool], failure: str) -> None:
    deadline = time.monotonic() + 2
    while not condition():
        if time.monotonic() >= deadline:
            raise AssertionError(failure)
        time.sleep(0.005)


class FixtureReadinessTests(unittest.TestCase):
    def test_readiness_failure_retains_roots_until_child_is_reaped(self) -> None:
        for transport in ("tcp", "unix"):
            with self.subTest(transport=transport), FixtureResources() as resources:
                root = resources.directory(prefix="kuna-start-", parent=Path("/tmp"))
                endpoint = root / "http.sock" if transport == "unix" else None
                daemon = Daemon(root, unix_socket=endpoint)
                resources.callback(daemon.stop)
                replies: list[int] = []

                def reject_inspection(
                    method: str, path: str, owner: Daemon = daemon, seen: list[int] = replies
                ) -> tuple[int, bytes]:
                    status, body = Daemon.request(owner, method, path)
                    self.assertEqual(status, 200)
                    seen.append(json.loads(body)["process_id"])
                    return 500, b"broken inspection"

                with (
                    patch.object(daemon, "request", reject_inspection),
                    self.assertRaisesRegex(RuntimeError, "inspection returned 500"),
                ):
                    daemon.start()

                process, log = daemon.process, daemon.log
                if process is None or log is None:
                    self.fail("failed startup lost its child or log")
                self.assertEqual(replies, [process.pid])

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


class _ServerCase(unittest.TestCase):
    """Start a fresh server and give each test one object key in its own store."""

    def setUp(self) -> None:
        self.resources = FixtureResources()
        self.addCleanup(self.resources.close)
        self.root = self.resources.directory(prefix="kuna-native-")
        self.daemon = start_daemon(self.resources, self.root)

        self.key = hashlib.sha256(b"compiler inputs, not payload").hexdigest()
        self.path = object_path(self.key)

    @contextmanager
    def _partial_put(self, length: int, prefix: bytes) -> Generator[socket.socket, None, None]:
        with socket.create_connection(("127.0.0.1", self.daemon.port), timeout=5) as peer:
            head = (
                f"PUT {self.path} HTTP/1.1\r\nHost: localhost\r\nContent-Length: {length}\r\n\r\n"
            )
            peer.sendall(head.encode() + prefix)
            wait_for(lambda: any(self.root.glob(".upload-*")), "private upload not created")
            yield peer


class ReplayHandoffTests(_ServerCase):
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


class PublicationTests(_ServerCase):
    def test_replacement_survives_restart_but_corrupt_values_are_discarded(self) -> None:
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
        wait_for(lambda: self.daemon.snapshot()["stored_bytes"] == 0, "corrupt value still charged")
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
        with self._held_get() as response:
            failures_before = self._assert_streaming_reader(body_bytes)
            with (self.root / self.key).open("r+b") as stored:
                stored.truncate(48)
            with self.assertRaises(http.client.IncompleteRead):
                response.read()

        status, body = self.daemon.request("GET", "/_inspect")
        self.assertEqual(status, 200)
        inspection = json.loads(body)
        self.assertGreater(inspection["io_failure_count"], failures_before)
        self.assertEqual(inspection["last_io_failure"], "UnexpectedEof")

    def test_open_get_finishes_old_value_after_same_length_replacement(self) -> None:
        body_bytes = 16 * 1024 * 1024
        value_old = b"A" * body_bytes
        value_new = b"B" * body_bytes
        self.assertEqual(self.daemon.request("PUT", self.path, value_old)[0], 201)
        with self._held_get() as response:
            self.assertEqual(self.daemon.request("PUT", self.path, value_new)[0], 201)
            self.assertEqual(self.daemon.request("GET", self.path), (200, value_new))
            self._assert_streaming_reader(body_bytes)
            self.assertEqual(response.read(), value_old)

    @contextmanager
    def _held_get(self) -> Generator[http.client.HTTPResponse, None, None]:
        with socket.socket() as connection:
            # Negotiate before connecting so TCP can't absorb the whole body.
            connection.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)
            connection.settimeout(15)
            connection.connect(("127.0.0.1", self.daemon.port))
            connection.sendall(f"GET {self.path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
            with http.client.HTTPResponse(connection) as response:
                response.begin()
                self.assertEqual(response.status, 200)
                yield response

    def _assert_streaming_reader(self, body_bytes: int) -> int:
        status, body = self.daemon.request("GET", "/_inspect")
        self.assertEqual(status, 200)
        inspection = json.loads(body)
        readers = [row for row in inspection["connections"] if row and row["reader"]]
        self.assertEqual(len(readers), 1)
        self.assertEqual(readers[0]["phase"], "send")
        self.assertLess(readers[0]["transferred_bytes"], body_bytes)
        return count(inspection["io_failure_count"])

    def test_publication_failure_releases_charge_and_allows_retry(self) -> None:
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

        wait_for(lambda: self.daemon.snapshot()["stored_bytes"] == 0, "garbage still charged")
        self.assertTrue(destination.is_dir())
        self.assertEqual({path.name for path in self.root.iterdir()}, {".kuna", self.key})

        destination.rmdir()
        self.assertEqual(self.daemon.request("PUT", self.path, b"healthy retry")[0], 201)
        self.assertEqual(self.daemon.request("GET", self.path), (200, b"healthy retry"))
        # The literal charge is a 48-byte envelope plus the 13-byte value.
        self.assertEqual(self.daemon.snapshot()["stored_bytes"], 61)

    def test_same_key_uploads_conflict_until_publication(self) -> None:
        self.assertEqual(self.daemon.request("PUT", self.path, b"old")[0], 201)
        replacement = b"replacement" * 16384
        with self._partial_put(len(replacement), replacement[:1]) as peer:
            self.assertEqual(self.daemon.snapshot()["reserved_bytes"], len(replacement) + 48)
            self.assertEqual(self.daemon.request("PUT", self.path, b"conflict")[0], 409)
            self.assertEqual(self.daemon.request("GET", self.path), (200, b"old"))
            peer.sendall(replacement[1:])
            with http.client.HTTPResponse(peer) as response:
                response.begin()
                self.assertEqual((response.status, response.read()), (201, b""))

        self.assertEqual(self.daemon.request("GET", self.path), (200, replacement))
        self.assertEqual(self.daemon.request("PUT", self.path, b"settled replacement")[0], 201)
        self.assertEqual(self.daemon.request("GET", self.path), (200, b"settled replacement"))


class RecoveryTests(_ServerCase):
    def test_recovery_accepts_valid_envelopes_and_refuses_unowned_storage(self) -> None:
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

        rejected_start(self.root, str(unused_port()))
        self.assertEqual(self.daemon.request("GET", self.path), (200, payload))

        self.daemon.stop()
        private_upload_path = self.root / ".upload-42-7"
        private_upload_path.write_bytes(b"another interrupted private upload")
        unknown_upload_path = self.root / ".upload-notes"
        unknown_upload_path.write_bytes(b"unrecognized user data")

        def assert_not_owned() -> None:
            self.assertIn(
                b"DirectoryNotOwned", rejected_start(self.root, str(unused_port())).stderr
            )

        assert_not_owned()
        self.assertEqual(
            EvidenceFiles(self.root).read(unknown_upload_path.name), b"unrecognized user data"
        )

        # Marked recovery may have removed the private upload before finding the unknown name.
        (self.root / ".kuna").unlink()
        private_upload_path.write_bytes(b"not ours to remove")
        recognized = {self.key: envelope + payload, private_upload_path.name: b"not ours to remove"}
        assert_not_owned()
        expected = {**recognized, unknown_upload_path.name: b"unrecognized user data"}
        self.assertEqual(store_files(self.root, set(expected)), expected)

        # Familiar names alone don't authorize recovery either.
        unknown_upload_path.unlink()
        assert_not_owned()
        self.assertEqual(store_files(self.root, set(recognized)), recognized)

    def test_startup_rejects_invalid_limits_before_recovery_and_bind(self) -> None:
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
                before = store_files(root, {".kuna", ".upload-1-1"} if root == marked else set())
                # The running daemon owns the port. Validation must report the limit, not a bind error.
                self.assertIn(
                    diagnostic, rejected_start(root, str(self.daemon.port), *options).stderr
                )
                self.assertEqual(store_files(root, set(before)), before)
        self.assertEqual(self.daemon.request("GET", "/_inspect")[0], 200)


class InspectionTests(_ServerCase):
    def test_inspection_redacts_secrets_and_reports_bounded_allocations(self) -> None:
        process = self.daemon.process
        if process is None:
            self.fail("startup lost its child")
        inspection_before = json.loads(self.daemon.settled_inspection())
        self.assertEqual(inspection_before["process_id"], process.pid)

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
        inspection_after = json.loads(body)
        # std's pinned bounded channel lazily creates one thread-local wait context per worker.
        # Charge the allowance once across all concurrent uploads, replacements and reads.
        for field, limit in (("application_allocations", 4), ("application_allocated_bytes", 256)):
            before = count(inspection_before[field])
            after = count(inspection_after[field])
            self.assertGreater(before, 0, f"startup allocations missing: {field}")
            self.assertGreaterEqual(after, before, field)
            self.assertLessEqual(after - before, limit, field)
        for secret in (
            b"private-credential-marker",
            b"opaque payload marker",
            self.key.encode(),
            str(self.root).encode(),
        ):
            self.assertNotIn(secret, body)

        self.assertEqual(inspection_after["file_io_concurrency_max"], 4)
        self.assertEqual(inspection_after["file_io_queue_depth"], 0)


class UploadCancellationTests(_ServerCase):
    def test_upload_cancellation_cleans_up_without_request_traffic(self) -> None:
        for entries_max in (256, 16384):
            with self.subTest(entries_max=entries_max):
                self.daemon.stop()
                self.daemon.entries_max = entries_max
                self.daemon.start()
                with self._partial_put(100, b"part"):
                    pass

                # No inspection or other request may accelerate this wait.
                wait_for(lambda: not any(self.root.glob(".upload-*")), "idle cleanup stalled")

                self.assertEqual(self.daemon.snapshot()["stored_bytes"], 0)
                self.assertEqual(self.daemon.snapshot()["reserved_bytes"], 0)
                self.assertEqual(self.daemon.request("PUT", self.path, b"healthy suffix")[0], 201)
                self.assertEqual(self.daemon.request("GET", self.path), (200, b"healthy suffix"))
                self.daemon.stop()
                (self.root / self.key).unlink()

    def test_replacement_interruption_preserves_value_and_releases_reservation(self) -> None:
        self.assertEqual(self.daemon.request("PUT", self.path, b"old")[0], 201)
        with self._partial_put(1000, b"partial"):
            self.assertEqual(self.daemon.snapshot()["reserved_bytes"], 1048)
            self.assertTrue(any(path.is_file() for path in self.root.glob(".upload-*")))

        def settled() -> bool:
            core = self.daemon.snapshot()
            return (core["reserved_bytes"], core["stored_bytes"]) == (0, 51) and not any(
                self.root.glob(".upload-*")
            )

        wait_for(settled, "interrupted replacement still charged or present")
        self.assertEqual(self.daemon.request("GET", self.path), (200, b"old"))

    def test_interrupted_replacement_leaves_a_miss_with_one_entry_slot(self) -> None:
        self.daemon.stop()
        self.daemon.entries_max = 1
        self.daemon.start()
        self.assertEqual(self.daemon.request("PUT", self.path, b"old"), (201, b""))
        self.assertEqual(self.daemon.request("GET", self.path), (200, b"old"))

        # Receiving the GET response doesn't mean the reader has released its pin.
        self.daemon.settled_inspection()
        with self._partial_put(1000, b"partial"):
            core = self.daemon.snapshot()
            self.assertEqual((core["reserved_bytes"], core["stored_bytes"]), (1048, 0))
            self.assertEqual(self.daemon.request("GET", self.path), (404, b""))

        def settled() -> bool:
            core = self.daemon.snapshot()
            return (core["reserved_bytes"], core["stored_bytes"]) == (0, 0)

        wait_for(settled, "interrupted replacement still charged")
        self.assertEqual({path.name for path in self.root.iterdir()}, {".kuna"})
        self.assertEqual(self.daemon.request("GET", self.path), (404, b""))
        self.assertEqual(self.daemon.request("PUT", self.path, b"retry"), (201, b""))
        self.assertEqual(self.daemon.request("GET", self.path), (200, b"retry"))


class ProtocolTests(_ServerCase):
    def test_webdav_supports_probe_round_trips_and_read_only_discovery(self) -> None:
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

    def test_server_rejects_malformed_framing_oversized_uploads_and_traversal(self) -> None:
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

    def test_object_round_trips_at_maximum_size(self) -> None:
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
        files_before = store_files(self.root, {".kuna", self.key})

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
        for request, status_expected in requests:
            with self.subTest(status_expected=status_expected):
                self.assertEqual(self.daemon.request_raw(request), (status_expected, b""))
                self.assertEqual(self.daemon.snapshot(), before)
                self.assertEqual(store_files(self.root, set(files_before)), files_before)

        self.assertEqual(self.daemon.request("GET", self.path), (200, b"retained"))
        self.assertEqual(self.daemon.request("PUT", self.path, b"healthy retry")[0], 201)
        self.assertEqual(self.daemon.request("GET", self.path), (200, b"healthy retry"))


class StorageLimitTests(unittest.TestCase):
    key = "c" * 64
    path = object_path(key)

    def start(self, disk_bytes_max: int, entries_max: int | None = None) -> Daemon:
        resources = FixtureResources()
        self.addCleanup(resources.close)
        root = resources.directory(prefix="kuna-limit-")
        return start_daemon(resources, root, disk_bytes_max=disk_bytes_max, entries_max=entries_max)

    def assert_inventory(
        self, daemon: Daemon, values: dict[str, bytes], stored_bytes: int, *missing: str
    ) -> None:
        names = {".kuna", *values}
        core = daemon.snapshot()
        self.assertEqual((core["stored_bytes"], core["reserved_bytes"]), (stored_bytes, 0))
        files = store_files(daemon.root, names)
        self.assertEqual(sum(len(files[key]) for key in values), stored_bytes)
        for key, value in values.items():
            self.assertEqual(files[key][48:], value)
            self.assertEqual(daemon.request("GET", object_path(key)), (200, value))
        for key in missing:
            self.assertEqual(daemon.request("GET", object_path(key)), (404, b""))

        # A restart could hide a charge lost when the last reader closed.
        after = json.loads(daemon.settled_inspection())["core"]
        self.assertEqual((after["stored_bytes"], after["reserved_bytes"]), (stored_bytes, 0))
        self.assertEqual(store_files(daemon.root, names), files)

    def test_upload_exceeding_disk_budget_skips_eviction(self) -> None:
        daemon = self.start(104, 4)
        first, second = "a" * 64, "b" * 64
        retained = {first: b"aaaa", second: b"bbbb"}
        for key, payload in retained.items():
            self.assertEqual(daemon.request("PUT", object_path(key), payload)[0], 201)

        # Two (4 + 48)-byte charges fill 104 bytes.
        core_before = json.loads(daemon.request("GET", "/_inspect")[1])["core"]
        self.assertEqual((core_before["stored_bytes"], core_before["reserved_bytes"]), (104, 0))
        files_before = store_files(daemon.root, {".kuna", *retained})
        for path in (self.path, object_path(first), self.path):
            # A 57-byte body needs 105 bytes, even for a replacement. Send only the head
            # so rejection cannot depend on receiving or creating a private body first.
            self.assertEqual(
                daemon.request_raw(f"PUT {path} HTTP/1.1\r\nContent-Length: 57\r\n\r\n".encode()),
                (507, b"upload rejected\n"),
            )
        oversized = f"PUT {self.path} HTTP/1.1\r\nContent-Length: 67108865\r\n\r\n".encode()
        self.assertEqual(daemon.request_raw(oversized)[0], 413)

        core_after = json.loads(daemon.request("GET", "/_inspect")[1])["core"]
        for field in ("stored_bytes", "reserved_bytes", "entries", "uploads", "readers"):
            self.assertEqual(core_after[field], core_before[field], field)
        self.assertEqual(
            core_after["admission_rejection_count"], core_before["admission_rejection_count"] + 4
        )
        self.assertEqual(core_after["last_admission_failure"], "Oversize")
        self.assertEqual(store_files(daemon.root, set(files_before)), files_before)
        self.assert_inventory(daemon, retained, 104)
        self.assertEqual(daemon.request("PUT", self.path, b"cccc")[0], 201)
        self.assert_inventory(daemon, {second: b"bbbb", self.key: b"cccc"}, 104, first)

    def test_pressure_preserves_a_recent_value_after_replacement(self) -> None:
        daemon = self.start(196, 4)
        # Four one-byte values fit. Replacing A frees its first slot for D.
        for key, body in (("a", b"A"), ("b", b"B"), ("c", b"C"), ("a", b"x"), ("d", b"D")):
            self.assertEqual(daemon.request("PUT", object_path(key * 64), body)[0], 201)
        self.assertEqual(daemon.request("GET", object_path("d" * 64)), (200, b"D"))

        # Reading B must not refresh its age. Let the close release its pin before eviction.
        oldest = object_path("b" * 64)
        self.assertEqual(daemon.request("GET", oldest), (200, b"B"))
        daemon.settled_inspection()
        self.assertEqual(daemon.request("PUT", object_path("e" * 64), b"E")[0], 201)
        self.assertEqual(daemon.request("GET", oldest), (404, b""))
        self.assert_inventory(
            daemon, {"a" * 64: b"x", "c" * 64: b"C", "d" * 64: b"D", "e" * 64: b"E"}, 196
        )

    def test_pressure_admission_reclaims_the_three_oldest_values(self) -> None:
        daemon = self.start(524672, 32)
        small = [(hashlib.sha256(bytes([i])).hexdigest(), bytes([i]) * 65536) for i in range(8)]
        for key, value in small:
            self.assertEqual(daemon.request("PUT", object_path(key), value)[0], 201)

        # Eight 65,584-byte charges fill the store. The new 196,656-byte charge needs three victims.
        self.assertEqual(daemon.snapshot()["stored_bytes"], 524672)
        payload = b"large" * 39321 + b"end"
        self.assertEqual(daemon.request("PUT", self.path, payload)[0], 201)
        self.assert_inventory(
            daemon, {**dict(small[3:]), self.key: payload}, 524576, *dict(small[:3])
        )

    def test_upload_charge_includes_envelope_even_for_empty_bodies(self) -> None:
        for disk_bytes_max, payload in ((104, b"x" * 56), (48, b"")):
            with self.subTest(disk_bytes_max=disk_bytes_max):
                daemon = self.start(disk_bytes_max, 4)
                self.assertEqual(daemon.request("PUT", self.path, payload)[0], 201)
                self.assert_inventory(daemon, {self.key: payload}, disk_bytes_max)
                self.assertEqual(daemon.request("PUT", self.path, payload + b"x")[0], 507)
                self.assert_inventory(daemon, {self.key: payload}, disk_bytes_max)
                daemon.stop()

    def test_entry_and_byte_limits_are_independent_and_survive_restart(self) -> None:
        for label, entries_max, disk_bytes_max, write_count, retained_count in [
            ("entries", 2, 4096, 5, 2),
            ("bytes", 512, 104, 5, 2),
            ("raised", 512, 1048576, 300, 300),
        ]:
            with self.subTest(label=label):
                daemon = self.start(disk_bytes_max, entries_max)
                values = [
                    (
                        hashlib.sha256(f"configured-{i}".encode()).hexdigest(),
                        i.to_bytes(4, "little"),
                    )
                    for i in range(write_count)
                ]
                for key, payload in values:
                    self.assertEqual(daemon.request("PUT", object_path(key), payload)[0], 201)
                expected = dict(values[-retained_count:])
                self.assertEqual(daemon.snapshot()["disk_bytes_max"], disk_bytes_max)
                self.assert_inventory(daemon, expected, retained_count * 52)
                if label == "raised":
                    page = json.loads(daemon.request("GET", "/_inspect?slot=496")[1])["core"]
                    self.assertEqual(
                        [entry["slot"] for entry in page["entries"]], list(range(496, 512))
                    )
                    self.assertIsNone(page["next_slot"])

                daemon.stop(crash=True)
                daemon.start()
                self.assert_inventory(daemon, expected, retained_count * 52)
                daemon.stop()

    def test_pressure_evicts_recovered_values_before_new_publications(self) -> None:
        daemon = self.start(104, 2)
        recovered = {"a" * 64: b"AAAA", "b" * 64: b"BBBB"}
        for key, body in recovered.items():
            self.assertEqual(daemon.request("PUT", object_path(key), body)[0], 201)
        daemon.stop(crash=True)
        daemon.start()
        self.assert_inventory(daemon, recovered, 104)

        # Either recovered file can go first. Both must go before C.
        self.assertEqual(daemon.request("PUT", self.path, b"CCCC")[0], 201)
        (kept,) = [key for key in recovered if (daemon.root / key).exists()]
        (missing,) = recovered.keys() - {kept}
        self.assert_inventory(daemon, {kept: recovered[kept], self.key: b"CCCC"}, 104, missing)

        last = "d" * 64
        self.assertEqual(daemon.request("PUT", object_path(last), b"DDDD")[0], 201)
        self.assert_inventory(daemon, {self.key: b"CCCC", last: b"DDDD"}, 104, *recovered)

    def test_recovery_discards_excess_value_when_byte_budget_shrinks(self) -> None:
        daemon = self.start(104)
        values = {"a" * 64: b"AAAA", "b" * 64: b"BBBB"}
        for key, body in values.items():
            self.assertEqual(daemon.request("PUT", object_path(key), body)[0], 201)
        self.assertEqual(daemon.snapshot()["stored_bytes"], 104)

        # Recovery doesn't promise directory order. Widening the budget can't restore the loser.
        daemon.stop()
        daemon.disk_bytes_max = 52
        daemon.start()
        (kept,) = [key for key in values if (daemon.root / key).exists()]
        (missing,) = values.keys() - {kept}
        self.assert_inventory(daemon, {kept: values[kept]}, 52, missing)
        daemon.stop()
        daemon.disk_bytes_max = 104
        daemon.start()
        self.assert_inventory(daemon, {kept: values[kept]}, 52, missing)

    def test_eviction_preserves_storage_charge_on_unlink_failure(self) -> None:
        daemon = self.start(1024)
        keys = [hashlib.sha256(str(i).encode()).hexdigest() for i in range(24)]
        for key in keys:
            self.assertEqual(daemon.request("PUT", object_path(key), b"x" * 700)[0], 201)
            snapshot = daemon.snapshot()
            self.assertEqual((snapshot["reserved_bytes"], snapshot["stored_bytes"]), (0, 748))
        self.assertLessEqual(sum(path.stat().st_size for path in daemon.root.iterdir()), 1024)

        # A directory at the victim name makes unlink fail even for a privileged
        # test process. Core must keep the storage charge and report the I/O failure.
        victim = daemon.root / keys[-1]
        preserved = daemon.root / "preserved-fixture"
        victim.rename(preserved)
        victim.mkdir()

        self.assertEqual(daemon.request("PUT", self.path, b"x" * 700)[0], 507)
        inspection = json.loads(daemon.request("GET", "/_inspect")[1])
        self.assertEqual(inspection["core"]["stored_bytes"], 748)
        self.assertEqual(inspection["core"]["reserved_bytes"], 0)
        self.assertEqual(inspection["io_failure_count"], 1)
        self.assertEqual(inspection["last_io_failure"], "Io")

        victim.rmdir()
        preserved.rename(victim)
        self.assertEqual(daemon.request("PUT", self.path, b"y" * 700)[0], 201)
        self.assert_inventory(daemon, {self.key: b"y" * 700}, 748)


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
        result = rejected_start(store, "--unix-socket", str(endpoint))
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

    def test_socket_cleanup_preserves_replacement_file(self) -> None:
        self.daemon.start()
        self.daemon.stop()
        replacement = self.runtime / "other-file"
        replacement.write_bytes(b"separately owned")
        replacement.replace(self.endpoint)
        with self.assertRaisesRegex(RuntimeError, "endpoint was replaced"):
            self.daemon.stop(remove_socket=True)
        self.assertEqual(self.endpoint.read_bytes(), b"separately owned")

    def test_unix_startup_preserves_existing_and_stale_endpoints(self) -> None:
        self.daemon.start()
        inode_before = self.endpoint.stat().st_ino
        other_store = self.work / "other-store"
        other_store.mkdir(mode=0o700)
        self.rejected_start(other_store, self.endpoint)
        self.assertEqual(self.endpoint.stat().st_ino, inode_before)
        self.assertEqual(self.daemon.request("GET", "/_inspect")[0], 200)

        self.daemon.stop()
        self.rejected_start(other_store, self.endpoint)
        self.assertEqual(self.endpoint.stat().st_ino, inode_before)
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
