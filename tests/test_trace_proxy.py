"""Observe proxy faults through backend bytes, trace records and handler retirement."""

import hashlib
import http.client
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
from trace_backend_fixture import RecordingServer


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

    def test_client_constructor_retires_listener_if_serving_thread_cannot_start(self) -> None:
        opened: list[TraceProxy] = []

        def construct(port: int, trace_path: Path) -> TraceProxy:
            proxy = TraceProxy(port, trace_path)
            opened.append(proxy)
            return proxy

        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.dict("os.environ", {"SCCACHE_BINARY": "/fixture/sccache"}),
                patch("kuna_tooling.client_fixture.TraceProxy", side_effect=construct),
                patch(
                    "kuna_tooling.client_fixture.threading.Thread.start",
                    side_effect=RuntimeError("thread start failed"),
                ),
                self.assertRaisesRegex(RuntimeError, "thread start failed"),
            ):
                ClientFixture(Path(directory), Path(directory), backend_port=12345)
        self.assertEqual(len(opened), 1)
        self.assertEqual(opened[0].socket.fileno(), -1)

    def test_backend_retirement_failure_still_closes_proxy_listener_and_thread(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict("os.environ", {"SCCACHE_BINARY": "/fixture/sccache"}):
                fixture = ClientFixture(Path(directory), Path(directory), backend_port=12345)
            try:
                proxy, thread = fixture.proxy, fixture.proxy_thread
                if proxy is None or thread is None:
                    self.fail("trace fixture did not start its owned route")
                with (
                    patch.object(
                        fixture, "stop_backend", side_effect=RuntimeError("backend stop failed")
                    ),
                    self.assertRaisesRegex(RuntimeError, "backend stop failed"),
                ):
                    fixture.close()
                self.assertEqual(proxy.socket.fileno(), -1)
                self.assertFalse(thread.is_alive())
            finally:
                fixture.close()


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


if __name__ == "__main__":
    unittest.main()
