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
from kuna_tooling.resources import FixtureResources, retire_thread
from kuna_tooling.trace_proxy import TraceEvent, TraceHandler, TraceProxy
from trace_backend_fixture import RecordingServer
from transport_backend_fixture import Upstream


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

    def test_client_start_retires_listener_if_serving_thread_cannot_start(self) -> None:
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
                    "kuna_tooling.trace_proxy.threading.Thread.start",
                    side_effect=RuntimeError("thread start failed"),
                ),
                self.assertRaisesRegex(RuntimeError, "startup is unresolved"),
                FixtureResources() as resources,
            ):
                fixture = ClientFixture(Path(directory), Path(directory), backend_port=12345)
                resources.callback(fixture.close)
                with self.assertRaisesRegex(RuntimeError, "thread start failed"):
                    fixture.start()
        self.assertEqual(len(opened), 1)
        self.assertEqual(opened[0].socket.fileno(), -1)

    def test_raw_upstream_closes_listener_after_bind_or_thread_start_failure(self) -> None:
        for failure in ("bind", "thread"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                endpoint = Path(directory) / "upstream.sock"
                if failure == "bind":
                    endpoint.write_bytes(b"owned conflict")
                opened = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                with (
                    patch("transport_backend_fixture.socket.socket", return_value=opened),
                    patch(
                        "transport_backend_fixture.threading.Thread.start",
                        side_effect=RuntimeError("thread start failed"),
                    ),
                    self.assertRaises((OSError, RuntimeError)),
                    FixtureResources() as resources,
                ):
                    upstream = Upstream("echo", unix_socket=endpoint)
                    resources.callback(upstream.close)
                    upstream.start()
                self.assertEqual(opened.fileno(), -1)

    def test_backend_start_error_after_real_start_still_retires_its_serving_thread(self) -> None:
        case = TraceProxyTests("test_records_transferred_bytes_without_credentials")
        result = unittest.TestResult()
        started: list[threading.Thread] = []
        original_start = threading.Thread.start

        def start(thread: threading.Thread) -> None:
            original_start(thread)
            started.append(thread)
            raise RuntimeError("backend startup reply lost")

        try:
            with patch.object(threading.Thread, "start", start):
                case.run(result)
            self.assertEqual(len(result.errors), 1)
            self.assertIn("backend startup reply lost", result.errors[0][1])
            self.assertEqual(len(started), 1)
            self.assertFalse(started[0].is_alive())
            self.assertEqual(case.backend.socket.fileno(), -1)
            self.assertFalse(case.root.exists())
        finally:
            if started:
                case.backend.shutdown()
                for thread in started:
                    retire_thread(thread, timeout_seconds=5)
            case.backend.server_close()
            case.resources.close()

    def test_backend_retirement_failure_still_closes_proxy_listener_and_thread(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict("os.environ", {"SCCACHE_BINARY": "/fixture/sccache"}):
                fixture = ClientFixture(Path(directory), Path(directory), backend_port=12345)
                fixture.start()
            try:
                proxy = fixture.proxy
                if proxy is None:
                    self.fail("trace fixture did not start its owned route")
                with (
                    patch.object(
                        fixture, "stop_backend", side_effect=RuntimeError("backend stop failed")
                    ),
                    self.assertRaisesRegex(RuntimeError, "backend stop failed"),
                ):
                    fixture.close()
                self.assertEqual(proxy.socket.fileno(), -1)
            finally:
                fixture.close()


class TraceProxyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.resources = FixtureResources()
        self.addCleanup(self.resources.close)
        self.root = self.resources.directory(prefix="kuna-trace-")

        self.backend = RecordingServer()
        thread = threading.Thread(target=self.backend.serve_forever, daemon=True)

        def retire_backend() -> None:
            try:
                if thread.ident is None:
                    raise RuntimeError("fixture backend thread startup is unresolved")
                self.backend.shutdown()
                retire_thread(thread, timeout_seconds=5)
            finally:
                self.backend.server_close()

        self.resources.callback(retire_backend)
        thread.start()
        with patch.dict("os.environ", {"SCCACHE_BINARY": "/fixture/sccache"}):
            fixture = ClientFixture(self.root, self.root, backend_port=self.backend.server_port)
        self.resources.callback(fixture.close)
        fixture.start()
        if fixture.proxy is None:
            self.fail("client fixture did not start its trace route")
        self.proxy = fixture.proxy

    def recorded_event(self) -> TraceEvent:
        for _ in range(100):
            with self.proxy.lock:
                if self.proxy.records:
                    self.assertEqual(len(self.proxy.records), 1)
                    return self.proxy.records[0]
            time.sleep(0.01)
        self.fail("proxy did not record the request")

    def test_client_fixture_routes_to_the_backend_selected_before_proxy_startup(self) -> None:
        root = self.root / "client"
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
        self.resources.callback(fixture.close)
        fixture.start()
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

    def test_interrupted_handler_start_keeps_the_started_thread_owned(self) -> None:
        entered = threading.Event()
        release = threading.Event()
        handlers: list[threading.Thread] = []
        original_start = threading.Thread.start

        def start(thread: threading.Thread) -> None:
            original_start(thread)
            raise KeyboardInterrupt()

        def read(_handler: TraceHandler) -> tuple[bytes, TraceEvent] | None:
            handlers.append(threading.current_thread())
            entered.set()
            release.wait(5)
            _handler.close_connection = True
            return None

        accepted, peer = socket.socketpair()
        try:
            peer.sendall(b"GET /held HTTP/1.1\r\nHost: localhost\r\n\r\n")
            with patch.object(TraceHandler, "read_request", read):
                with (
                    patch.object(threading.Thread, "start", start),
                    self.assertRaises(KeyboardInterrupt),
                ):
                    self.proxy.process_request(accepted, ("127.0.0.1", 0))
                self.assertTrue(entered.wait(5))
                with (
                    patch("kuna_tooling.trace_proxy.RETIREMENT_SECONDS", 0.05),
                    self.assertRaisesRegex(RuntimeError, "thread did not retire"),
                ):
                    self.resources.close()
                self.assertTrue(handlers[0].is_alive())
                self.assertTrue(self.root.is_dir())
                release.set()
                retire_thread(handlers[0], timeout_seconds=5)
            self.resources.close()
            self.assertFalse(self.root.exists())
        finally:
            release.set()
            accepted.close()
            peer.close()

    def test_live_partial_request_retains_roots_until_handler_retirement_and_retry(self) -> None:
        entered = threading.Event()
        handlers: list[threading.Thread] = []
        original_read = TraceHandler.read_request

        def read(handler: TraceHandler) -> tuple[bytes, TraceEvent] | None:
            handlers.append(threading.current_thread())
            entered.set()
            return original_read(handler)

        peer = socket.create_connection(("127.0.0.1", self.proxy.server_port), timeout=5)
        try:
            with patch.object(TraceHandler, "read_request", read):
                peer.sendall(
                    b"PUT /held HTTP/1.1\r\nHost: localhost\r\nContent-Length: 128\r\n\r\nx"
                )
                self.assertTrue(entered.wait(5))
                with (
                    patch("kuna_tooling.trace_proxy.RETIREMENT_SECONDS", 0.05),
                    self.assertRaisesRegex(RuntimeError, "thread did not retire"),
                ):
                    self.resources.close()
                self.assertTrue(handlers[0].is_alive())
                self.assertTrue(self.root.is_dir())
                self.assertEqual(self.proxy.socket.fileno(), -1)
                self.assertEqual(self.backend.socket.fileno(), -1)

                peer.sendall(b"x" * 127)
                response = http.client.HTTPResponse(peer)
                response.begin()
                self.assertEqual((response.status, response.read()), (502, b""))
                response.close()
            retire_thread(handlers[0], timeout_seconds=5)
            self.resources.close()
            self.assertFalse(self.root.exists())
        finally:
            peer.close()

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
