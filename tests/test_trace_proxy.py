"""Observe proxy faults through backend bytes, trace records and handler retirement."""

import hashlib
import http.client
import http.server
import json
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from kuna_tooling.client_fixture import ClientFixture
from kuna_tooling.trace_proxy import TraceEvent, TraceProxy


class RecordingBackend(http.server.BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_GET(self) -> None:
        server = self.server
        if not isinstance(server, RecordingServer):
            raise RuntimeError("recording handler requires its owning server")
        server.received_get.set()
        body = b"independent complete backend value" * 4
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_PUT(self) -> None:
        declared_body_bytes = int(self.headers["Content-Length"])
        server = self.server
        if not isinstance(server, RecordingServer):
            raise RuntimeError("recording handler requires its owning server")

        server.received = self.rfile.read(declared_body_bytes)
        server.finished.set()
        if len(server.received) < declared_body_bytes:
            return

        self.send_response(201)
        self.send_header("Content-Length", "0")
        self.end_headers()


class RecordingServer(http.server.ThreadingHTTPServer):
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), RecordingBackend)
        self.finished = threading.Event()
        self.received_get = threading.Event()
        self.received: bytes | None = None


class ProxyFaultScheduleTests(unittest.TestCase):
    def test_binding_failure_closes_the_socket_and_preserves_the_original_error(self) -> None:
        opened_sockets: list[socket.socket] = []

        def fail_bind(proxy: TraceProxy) -> None:
            opened_sockets.append(proxy.socket)
            raise OSError("injected bind failure")

        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(TraceProxy, "server_bind", autospec=True, side_effect=fail_bind),
                self.assertRaisesRegex(OSError, "injected bind failure"),
            ):
                TraceProxy(12345, Path(directory) / "http.jsonl")
        self.assertEqual(len(opened_sockets), 1)
        self.assertEqual(opened_sockets[0].fileno(), -1)

    def test_fault_waits_for_its_method_and_skips_the_startup_probe(self) -> None:
        # Fault selection itself owns no sockets; the native cases below exercise transport.
        proxy = TraceProxy.__new__(TraceProxy)
        proxy.lock = threading.Lock()
        proxy.fault = "stalled-get"
        proxy.fault_seen = threading.Event()

        self.assertIsNone(proxy.take_fault("GET", "/rust-ci/v1/.sccache_check"))
        self.assertIsNone(proxy.take_fault("HEAD", "/rust-ci/v1/a/b/c/key"))
        self.assertIsNone(proxy.take_fault("PUT", "/rust-ci/v1/a/b/c/key"))
        self.assertEqual(proxy.fault, "stalled-get")
        self.assertFalse(proxy.fault_seen.is_set())

        self.assertEqual(proxy.take_fault("GET", "/rust-ci/v1/a/b/c/key"), "stalled-get")
        self.assertIsNone(proxy.fault)
        self.assertTrue(proxy.fault_seen.is_set())
        self.assertIsNone(proxy.take_fault("GET", "/rust-ci/v1/a/b/c/key"))


class TraceProxyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

        self.backend = RecordingServer()
        self.addCleanup(self.backend.server_close)
        self.proxy = TraceProxy(self.backend.server_port, Path(self.directory.name) / "http.jsonl")
        self.addCleanup(self.proxy.server_close)

        for server in (self.backend, self.proxy):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(thread.join, timeout=5)
            self.addCleanup(server.shutdown)

    def recorded_event(self) -> TraceEvent:
        for _ in range(100):
            with self.proxy.lock:
                if self.proxy.records:
                    self.assertEqual(len(self.proxy.records), 1)
                    return self.proxy.records[0]
            time.sleep(0.01)
        self.fail("proxy did not record the request")

    def test_records_transferred_bytes_without_credentials(self) -> None:
        connection = http.client.HTTPConnection("127.0.0.1", self.proxy.server_port, timeout=5)
        try:
            connection.request(
                "PUT",
                "/prefix/a/b/c/abcdef",
                b"complete bundle",
                {"Authorization": "Bearer synthetic-test-value"},
            )
            response = connection.getresponse()
            self.assertEqual(response.status, 201)
            response.read()
        finally:
            connection.close()

        self.assertTrue(self.backend.finished.wait(5))
        self.assertEqual(self.backend.received, b"complete bundle")

        event = self.recorded_event()
        self.assertEqual(event["request_bytes"], 15)
        self.assertEqual(event["request_sha256"], hashlib.sha256(b"complete bundle").hexdigest())
        self.assertEqual(event["auth_scheme"], "Bearer")
        self.assertNotIn("synthetic-test-value", json.dumps(event))

    def test_records_complete_downloads_without_changing_the_value(self) -> None:
        connection = http.client.HTTPConnection("127.0.0.1", self.proxy.server_port, timeout=5)
        try:
            connection.request("GET", "/prefix/a/b/c/key")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            body = response.read()
        finally:
            connection.close()

        expected_body = b"independent complete backend value" * 4
        self.assertEqual(body, expected_body)
        self.assertTrue(self.backend.received_get.is_set())
        event = self.recorded_event()
        self.assertEqual(event.get("status"), 200)
        self.assertEqual(event.get("response_bytes"), len(expected_body))
        self.assertEqual(event.get("response_sha256"), hashlib.sha256(expected_body).hexdigest())

    def test_stalled_lookup_sends_nothing_until_cleanup_and_retires_its_handler(self) -> None:
        self.proxy.fault = "stalled-get"
        with socket.create_connection(
            ("127.0.0.1", self.proxy.server_port), timeout=5
        ) as connection:
            connection.sendall(b"GET /prefix/a/b/c/key HTTP/1.1\r\nHost: localhost\r\n\r\n")
            self.assertTrue(self.proxy.fault_seen.wait(5))
            self.assertFalse(self.backend.received_get.is_set())
            connection.settimeout(0.1)
            with self.assertRaises(TimeoutError):
                connection.recv(1)

            self.proxy.shutdown()
            self.proxy.server_close()
            connection.settimeout(5)
            self.assertEqual(connection.recv(1), b"")
        self.assertIsNotNone(self.proxy.stall_thread)
        if self.proxy.stall_thread is not None:
            self.assertFalse(self.proxy.stall_thread.is_alive())
        event = self.recorded_event()
        self.assertEqual(event.get("status"), None)
        self.assertEqual(event.get("forwarded_bytes"), 0)
        self.assertEqual(event.get("response_bytes"), 0)
        self.assertEqual(event.get("fault"), "stalled-get")
        self.assertFalse(self.backend.received_get.is_set())

    def test_interrupt_reaches_backend_as_partial_declared_body(self) -> None:
        self.proxy.should_interrupt_next_put = True
        connection = http.client.HTTPConnection("127.0.0.1", self.proxy.server_port, timeout=5)
        try:
            connection.request("PUT", "/prefix/a/b/c/abcdef", b"x" * 128)
            with self.assertRaises(http.client.RemoteDisconnected):
                connection.getresponse()
        finally:
            connection.close()

        self.assertTrue(self.backend.finished.wait(5))
        self.assertEqual(self.backend.received, b"x" * 64)
        self.assertFalse(self.proxy.should_interrupt_next_put)

        event = self.recorded_event()
        self.assertEqual(event["request_bytes"], 128)
        assert "forwarded_bytes" in event and "status" in event
        self.assertEqual(event["forwarded_bytes"], 64)
        self.assertIsNone(event["status"])

    def test_client_fixture_routes_to_the_backend_selected_before_proxy_startup(self) -> None:
        root = Path(self.directory.name) / "client"
        root.mkdir()
        evidence = root / "evidence"
        evidence.mkdir()
        with (
            patch.dict("os.environ", {"SCCACHE_BINARY": "/fixture/sccache"}),
            patch(
                "kuna_tooling.client_fixture.unused_port",
                side_effect=AssertionError("unexpected backend allocation"),
            ),
        ):
            fixture = ClientFixture(root, evidence, backend_port=self.backend.server_port)
        self.addCleanup(fixture.close)
        self.assertEqual(fixture.backend_port, self.backend.server_port)
        proxy = fixture.proxy
        self.assertIsNotNone(proxy)
        if proxy is None:
            self.fail("trace fixture has no proxy")
        self.assertEqual(proxy.backend_port, self.backend.server_port)

        connection = http.client.HTTPConnection("127.0.0.1", proxy.server_port, timeout=5)
        try:
            connection.request("PUT", "/selected-backend", b"independent routing control")
            response = connection.getresponse()
            self.assertEqual(response.status, 201)
            response.read()
        finally:
            connection.close()
        self.assertTrue(self.backend.finished.wait(5))
        self.assertEqual(self.backend.received, b"independent routing control")


if __name__ == "__main__":
    unittest.main()
