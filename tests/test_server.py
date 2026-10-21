"""Check the supplied Kuna binary over real sockets, using test-owned temporary storage."""

import argparse
import hashlib
import http.client
import json
import os
import socket
import subprocess
import tempfile
import time
import unittest
import xml.etree.ElementTree as xml
from pathlib import Path

BINARY = None


def binary_path() -> Path:
    if BINARY is not None:
        return BINARY
    if explicit := os.environ.get("KUNA_BINARY"):
        return Path(explicit).resolve()

    root = Path(__file__).resolve().parents[1]
    artifact = root / ".build/binary-path"
    if not artifact.is_file():
        raise RuntimeError("run cargo xtask ci first, or supply --binary /absolute/path/to/kuna")
    path = Path(artifact.read_text().strip())
    return (root / path).resolve()


def object_path(key: str) -> str:
    return f"/rust-ci/v1/{key[0]}/{key[1]}/{key[2]}/{key}"


def unused_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


class Daemon:
    def __init__(
        self,
        root: Path,
        disk_bytes_max: int = 1024 * 1024 * 1024,
        *,
        entries_max: int | None = None,
        startup_attempts: int = 100,
    ):
        self.root = root
        self.disk_bytes_max = disk_bytes_max
        self.entries_max = entries_max
        self.startup_attempts = startup_attempts
        self.port = unused_port()
        self.process = None
        self.log = None

    def start(self) -> None:
        self.log = tempfile.TemporaryFile()
        arguments = [str(binary_path()), str(self.root), str(self.port), str(self.disk_bytes_max)]
        if self.entries_max is not None:
            arguments.extend(("--entries-max", str(self.entries_max)))
        self.process = subprocess.Popen(arguments, stdout=self.log, stderr=subprocess.STDOUT)
        for _ in range(self.startup_attempts):
            if self.process.poll() is not None:
                self.log.seek(0)
                raise RuntimeError(self.log.read().decode(errors="replace"))
            try:
                self.request("GET", "/_inspect")
                return
            except OSError:
                time.sleep(0.01)
        raise RuntimeError("Kuna did not listen")

    def stop(self, *, crash: bool = False) -> None:
        if self.process is not None:
            if crash:
                self.process.kill()
            else:
                self.process.terminate()
            self.process.wait(timeout=10)
            self.process = None
        if self.log is not None:
            self.log.close()
            self.log = None

    def request(
        self, method: str, path: str, body: bytes | None = None, headers: dict | None = None
    ) -> tuple[int, bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def request_raw(self, request: bytes) -> tuple[int, bytes]:
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as connection:
            connection.sendall(request)
            response = http.client.HTTPResponse(connection)
            try:
                response.begin()
                return response.status, response.read()
            finally:
                response.close()

    def snapshot(self) -> dict:
        status, body = self.request("GET", "/_inspect")
        if status != 200:
            raise RuntimeError(f"inspection returned {status}")
        return json.loads(body)["core"]


class NativeServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory(prefix="kuna-native-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.daemon = Daemon(self.root)
        self.addCleanup(lambda: self.daemon.stop())
        self.daemon.start()
        self.key = hashlib.sha256(b"compiler inputs, not payload").hexdigest()
        self.path = object_path(self.key)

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
        self.daemon.stop(crash=True)
        self.daemon.start()
        self.assertEqual(self.daemon.request("GET", self.path)[0], 404)

        # A small receive window holds the verified reader before it can finish.
        # Change only this test-owned file to force a read EOF after the response headers.
        payload_bytes = 8 * 1024 * 1024
        self.assertEqual(self.daemon.request("PUT", self.path, b"x" * payload_bytes)[0], 201)
        with socket.create_connection(("127.0.0.1", self.daemon.port), timeout=15) as client:
            client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 16384)
            client.sendall(f"GET {self.path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
            response = http.client.HTTPResponse(client)
            try:
                response.begin()
                self.assertEqual(response.status, 200)
                capture = json.loads(self.daemon.request("GET", "/_inspect")[1])
                readers = [
                    active for active in capture["connections"] if active and active["reader"]
                ]
                self.assertEqual(len(readers), 1)
                self.assertEqual(readers[0]["phase"], "send")
                self.assertLess(readers[0]["transferred_bytes"], payload_bytes)
                with (self.root / self.key).open("r+b") as stored:
                    stored.truncate(48)
                client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
                with self.assertRaises(http.client.IncompleteRead):
                    response.read()
                failure = json.loads(self.daemon.request("GET", "/_inspect")[1])
                self.assertGreater(failure["io_failure_count"], capture["io_failure_count"])
                self.assertEqual(failure["last_io_failure"], "UnexpectedEof")
            finally:
                response.close()

    def test_same_key_uploads_conflict_until_publication(self) -> None:
        old = b"old complete value"
        replacement = b"replacement" * 16384
        self.assertEqual(self.daemon.request("PUT", self.path, old)[0], 201)
        with socket.create_connection(("127.0.0.1", self.daemon.port), timeout=5) as first:
            first.sendall(
                f"PUT {self.path} HTTP/1.1\r\nHost: localhost\r\nContent-Length: {len(replacement)}\r\n\r\n".encode()
            )
            first.sendall(replacement[:1])
            deadline = time.monotonic() + 2
            while self.daemon.snapshot()["reserved_bytes"] == 0:
                if time.monotonic() >= deadline:
                    self.fail("the first replacement was not admitted")
                time.sleep(0.01)
            self.assertEqual(self.daemon.request("PUT", self.path, b"conflicting value")[0], 409)
            self.assertEqual(self.daemon.request("GET", self.path), (200, old))
            first.sendall(replacement[1:])
            response = http.client.HTTPResponse(first)
            try:
                response.begin()
                self.assertEqual(response.status, 201)
                response.read()
            finally:
                response.close()
        self.assertEqual(self.daemon.request("GET", self.path), (200, replacement))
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
        private = self.root / ".upload-123-456"
        private.write_bytes(b"interrupted private bytes")
        self.daemon.start()
        self.assertEqual(self.daemon.request("GET", self.path), (200, payload))
        self.assertFalse(private.exists())

        locked = subprocess.run(
            [str(binary_path()), str(self.root), str(unused_port())],
            capture_output=True,
            timeout=3,
            check=False,
        )
        self.assertNotEqual(locked.returncode, 0)
        self.assertEqual(self.daemon.request("GET", self.path), (200, payload))
        self.daemon.stop()
        (self.root / ".upload-42-7").write_bytes(b"another interrupted private upload")
        unknown = self.root / ".upload-notes"
        unknown.write_bytes(b"unrecognized user data")
        for owned in (True, False):
            if not owned:
                (self.root / ".kuna").unlink()
            rejected = subprocess.run(
                [str(binary_path()), str(self.root), str(unused_port())],
                capture_output=True,
                timeout=3,
                check=False,
            )
            self.assertNotEqual(rejected.returncode, 0)
            self.assertEqual(unknown.read_bytes(), b"unrecognized user data")

    def test_bounded_buffers_and_redacted_steady_inspection(self) -> None:
        initial = json.loads(self.daemon.request("GET", "/_inspect")[1])
        payload = b"opaque payload marker" * 8192
        for _ in range(8):
            self.assertEqual(self.daemon.request("PUT", self.path, payload)[0], 201)
            self.assertEqual(self.daemon.request("GET", self.path), (200, payload))
        status, body = self.daemon.request(
            "GET", "/_inspect", headers={"Authorization": "Basic private-credential-marker"}
        )
        self.assertEqual(status, 200)
        final = json.loads(body)
        for field in ("application_allocations", "application_allocated_bytes"):
            self.assertEqual(final[field], initial[field], field)
        for secret in (
            b"private-credential-marker",
            b"opaque payload marker",
            self.key.encode(),
            str(self.root).encode(),
        ):
            self.assertNotIn(secret, body)
        self.assertEqual(final["file_io_concurrency_max"], 1)
        self.assertEqual(final["file_io_queue_depth"], 0)

    def test_interrupted_replacement_preserves_old_and_releases_reservation(self) -> None:
        self.assertEqual(self.daemon.request("PUT", self.path, b"old")[0], 201)
        with socket.create_connection(("127.0.0.1", self.daemon.port), timeout=5) as client:
            client.sendall(
                f"PUT {self.path} HTTP/1.1\r\nHost: localhost\r\nContent-Length: 1000\r\n\r\npartial".encode()
            )
        for _ in range(300):
            capture = self.daemon.snapshot()
            if (
                capture["reserved_bytes"] == 0
                and capture["stored_bytes"] == 51
                and not list(self.root.glob(".upload-*"))
            ):
                break
            time.sleep(0.01)
        self.assertEqual(capture["reserved_bytes"], 0)
        self.assertEqual(capture["stored_bytes"], 51)
        self.assertEqual(self.daemon.request("GET", self.path), (200, b"old"))
        self.assertEqual(list(self.root.glob(".upload-*")), [])

    def test_probe_round_trip_and_read_only_discovery(self) -> None:
        probe = "/rust-ci/v1/.sccache_check"
        self.assertEqual(self.daemon.request("PUT", probe, b"Hello, World!")[0], 201)
        self.assertEqual(self.daemon.request("GET", probe), (200, b"Hello, World!"))
        before_discovery = self.daemon.snapshot()
        status, body = self.daemon.request(
            "PROPFIND", "/rust-ci/v1/", b"<allprop/>", {"Depth": "0"}
        )
        self.assertEqual(status, 207)
        properties = xml.fromstring(body)
        self.assertEqual(properties.tag, "{DAV:}multistatus")
        self.assertEqual(properties.findtext("./{DAV:}response/{DAV:}href"), "/rust-ci/v1/")
        self.assertEqual(
            properties.findtext("./{DAV:}response/{DAV:}propstat/{DAV:}status"), "HTTP/1.1 200 OK"
        )
        self.assertEqual(
            properties.findtext(".//{DAV:}getlastmodified"), "Thu, 01 Jan 1970 00:00:00 GMT"
        )
        self.assertIsNotNone(properties.find(".//{DAV:}resourcetype/{DAV:}collection"))
        self.assertEqual(self.daemon.request("MKCOL", "/rust-ci/v1/")[0], 405)
        self.assertEqual(self.daemon.snapshot(), before_discovery)

    def test_malformed_framing_oversize_and_traversal(self) -> None:
        requests = [
            b"PUT / HTTP/1.1\r\nContent-Length: 1\r\nContent-Length: 2\r\n\r\nx",
            b"PUT / HTTP/1.1\r\nContent-Length: 1\r\nTransfer-Encoding: chunked\r\n\r\nx",
            b"PROPFIND / HTTP/1.1\r\nDepth: infinity\r\n\r\n",
        ]
        for request in requests:
            self.assertEqual(self.daemon.request_raw(request)[0], 400)
        self.assertEqual(self.daemon.request("GET", "/../../etc/passwd")[0], 404)
        oversized = f"PUT {self.path} HTTP/1.1\r\nContent-Length: 67108865\r\n\r\n".encode()
        self.assertEqual(self.daemon.request_raw(oversized)[0], 413)
        self.assertEqual(self.daemon.snapshot()["reserved_bytes"], 0)

    def test_entry_and_byte_limits_are_independent_and_survive_restart(self) -> None:
        self.daemon.stop()
        for label, entries_max, capacity_bytes, operations, retained_count in [
            ("entries", 2, 4096, 5, 2),
            ("bytes", 512, 104, 5, 2),
            ("raised", 512, 1048576, 300, 300),
        ]:
            with self.subTest(label=label):
                root = self.root / label
                root.mkdir()
                self.daemon = Daemon(root, capacity_bytes, entries_max=entries_max)
                self.daemon.start()
                expected = {}
                for index in range(operations):
                    key = hashlib.sha256(f"configured-{index}".encode()).hexdigest()
                    payload = index.to_bytes(4, "little")
                    expected[key] = payload
                    self.assertEqual(self.daemon.request("PUT", object_path(key), payload)[0], 201)
                retained = {key: value for key, value in expected.items() if (root / key).exists()}
                self.assertEqual(len(retained), retained_count)
                self.assertEqual(self.daemon.snapshot()["stored_bytes"], retained_count * 52)
                self.assertEqual(self.daemon.snapshot()["disk_bytes_max"], capacity_bytes)
                if label == "raised":
                    page = json.loads(self.daemon.request("GET", "/_inspect?slot=496")[1])["core"]
                    self.assertEqual(
                        [entry["slot"] for entry in page["entries"]], list(range(496, 512))
                    )
                    self.assertIsNone(page["next_slot"])
                self.daemon.stop(crash=True)
                self.daemon.start()
                for key, value in retained.items():
                    self.assertEqual(self.daemon.request("GET", object_path(key)), (200, value))
                self.daemon.stop()

    def test_invalid_startup_limits_preserve_storage_before_recovery_and_bind(self) -> None:
        for owned in (False, True):
            root = self.root / f"invalid-{owned}"
            root.mkdir()
            if owned:
                (root / ".kuna").write_bytes(b"")
                (root / ".upload-1-1").write_bytes(b"private bytes must survive rejection")
            before = {path.name: path.read_bytes() for path in root.iterdir()}
            for options, diagnostic in [
                (["--entries-max", "0"], b"InvalidConfig"),
                (["--disk-bytes-max", "47"], b"InvalidConfig"),
                (["--entries-max", "4294967296"], b"InvalidConfig"),
                (["--entries-max", "4294967295"], b"Core pools require"),
                (["--core-pool-bytes-max", "1"], b"Core pools require"),
                (["--core-pool-bytes-max", "0"], b"positive"),
                (["--entries-max", "4", "--entries-max", "8"], b"repeated"),
            ]:
                with self.subTest(owned=owned, options=options):
                    # The port is already bound. Invalid settings must fail before binding,
                    # creating a marker or letting recovery unlink the test-owned private file.
                    rejected = subprocess.run(
                        [str(binary_path()), str(root), str(self.daemon.port), *options],
                        capture_output=True,
                        timeout=3,
                        check=False,
                    )
                    self.assertNotEqual(rejected.returncode, 0)
                    self.assertIn(diagnostic, rejected.stderr)
                    self.assertEqual(
                        {path.name: path.read_bytes() for path in root.iterdir()}, before
                    )
        self.assertEqual(self.daemon.request("GET", "/_inspect")[0], 200)

    def test_pressure_remains_bounded(self) -> None:
        self.daemon.stop()
        self.daemon = Daemon(self.root, disk_bytes_max=1024)
        self.daemon.start()
        for index in range(24):
            key = hashlib.sha256(str(index).encode()).hexdigest()
            status, _ = self.daemon.request("PUT", object_path(key), b"x" * 700)
            self.assertEqual(status, 201)
            capture = self.daemon.snapshot()
            self.assertLessEqual(capture["reserved_bytes"] + capture["stored_bytes"], 1024)
        self.assertLessEqual(sum(path.stat().st_size for path in self.root.iterdir()), 1024)

        # A directory at the victim name makes unlink fail even for a privileged
        # test process. Core must keep the storage charge and report the I/O failure.
        victim = self.root / key
        preserved = self.root / "preserved-fixture"
        victim.rename(preserved)
        victim.mkdir()
        self.assertEqual(self.daemon.request("PUT", self.path, b"x" * 700)[0], 507)
        capture = json.loads(self.daemon.request("GET", "/_inspect")[1])
        self.assertEqual(capture["core"]["stored_bytes"], 748)
        self.assertEqual(capture["core"]["reserved_bytes"], 0)
        self.assertEqual(capture["io_failure_count"], 1)
        self.assertEqual(capture["last_io_failure"], "Io")
        victim.rmdir()
        preserved.rename(victim)
        self.assertEqual(self.daemon.request("PUT", self.path, b"x" * 700)[0], 201)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--binary", type=Path)
    options, remaining = parser.parse_known_args()
    if options.binary is not None:
        BINARY = options.binary.resolve()
    unittest.main(argv=[__file__, *remaining])
