"""Observe proxy faults through backend bytes, trace records and handler retirement."""

import hashlib
import http.client
import json
import queue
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
        opened_proxies: list[TraceProxy] = []

        def construct(port: int, trace_path: Path) -> TraceProxy:
            proxy = TraceProxy(port, trace_path)
            opened_proxies.append(proxy)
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
                fixture = ClientFixture(Path(directory), Path(directory))
                resources.callback(fixture.close)
                with self.assertRaisesRegex(RuntimeError, "thread start failed"):
                    fixture.start_trace(12345)

        self.assertEqual(len(opened_proxies), 1)
        self.assertEqual(opened_proxies[0].socket.fileno(), -1)

    def test_raw_upstream_closes_listener_after_bind_or_thread_start_failure(self) -> None:
        for failure in ("bind", "thread"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                endpoint = Path(directory) / "upstream.sock"
                if failure == "bind":
                    endpoint.write_bytes(b"owned conflict")
                listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                with (
                    patch("transport_backend_fixture.socket.socket", return_value=listener),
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
                self.assertEqual(listener.fileno(), -1)

    def test_backend_start_error_after_real_start_still_retires_its_serving_thread(self) -> None:
        case = TraceProxyTests("test_records_transferred_bytes_without_credentials")
        result = unittest.TestResult()
        started_threads: list[threading.Thread] = []
        original_start = threading.Thread.start

        def start(thread: threading.Thread) -> None:
            original_start(thread)
            started_threads.append(thread)
            raise RuntimeError("backend startup reply lost")

        try:
            with patch.object(threading.Thread, "start", start):
                case.run(result)
            self.assertEqual(len(result.errors), 1)
            self.assertIn("backend startup reply lost", result.errors[0][1])
            self.assertEqual(len(started_threads), 1)
            self.assertFalse(started_threads[0].is_alive())
            self.assertEqual(case.backend.socket.fileno(), -1)
            self.assertFalse(case.root.exists())
        finally:
            if started_threads:
                case.backend.shutdown()
                for thread in started_threads:
                    retire_thread(thread, timeout_seconds=5)
            case.backend.server_close()
            case.resources.close()

    def test_client_retirement_failure_still_closes_proxy_listener_and_thread(self) -> None:
        started: queue.Queue[threading.Thread] = queue.Queue()
        serve_forever = TraceProxy.serve_forever

        def serve(proxy: TraceProxy) -> None:
            started.put(threading.current_thread())
            serve_forever(proxy)

        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.dict("os.environ", {"SCCACHE_BINARY": "/fixture/sccache"}),
                patch.object(TraceProxy, "serve_forever", serve),
            ):
                fixture = ClientFixture(Path(directory), Path(directory))
                fixture.start_trace(12345)
            try:
                serving_thread = started.get(timeout=5)
                proxy = fixture.proxy
                if proxy is None:
                    self.fail("trace fixture did not start its owned route")
                with (
                    patch.object(
                        fixture.session, "stop", side_effect=RuntimeError("client stop failed")
                    ),
                    self.assertRaisesRegex(RuntimeError, "client stop failed"),
                ):
                    fixture.close()
                self.assertEqual(proxy.socket.fileno(), -1)
                self.assertFalse(serving_thread.is_alive())
            finally:
                fixture.close()


class TraceProxyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.resources = FixtureResources()
        self.addCleanup(self.resources.close)
        self.root = self.resources.directory(prefix="kuna-trace-")

        self.backend = RecordingServer()
        backend_thread = threading.Thread(target=self.backend.serve_forever, daemon=True)

        def retire_backend() -> None:
            try:
                if backend_thread.ident is None:
                    raise RuntimeError("fixture backend thread startup is unresolved")
                self.backend.shutdown()
                retire_thread(backend_thread, timeout_seconds=5)
            finally:
                self.backend.server_close()

        self.resources.callback(retire_backend)
        backend_thread.start()

        with patch.dict("os.environ", {"SCCACHE_BINARY": "/fixture/sccache"}):
            fixture = ClientFixture(self.root, self.root)
        self.resources.callback(fixture.close)
        fixture.start_trace(self.backend.server_port)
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
        with patch.dict("os.environ", {"SCCACHE_BINARY": "/fixture/sccache"}):
            fixture = ClientFixture(root, evidence)
        self.resources.callback(fixture.close)
        fixture.start_trace(self.backend.server_port)
        proxy = fixture.proxy
        self.assertIsNotNone(proxy)
        if proxy is None:
            self.fail("trace fixture has no proxy")

        connection = http.client.HTTPConnection("127.0.0.1", proxy.server_port, timeout=5)
        try:
            connection.request("PUT", "/selected-backend", b"independent routing control")
            response = connection.getresponse()
            self.assertEqual(response.status, 201)
            response.read()
        finally:
            connection.close()

        self.assertTrue(self.backend.put_read_finished.wait(5))
        self.assertEqual(self.backend.received_put_body, b"independent routing control")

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

        self.assertTrue(self.backend.put_read_finished.wait(5))
        self.assertEqual(self.backend.received_put_body, b"complete bundle")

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
            response_body = response.read()
        finally:
            connection.close()

        expected_body = b"independent complete backend value" * 4
        self.assertEqual(response_body, expected_body)
        self.assertTrue(self.backend.received_get.is_set())

        event = self.recorded_event()
        self.assertEqual(event.get("status"), 200)
        self.assertEqual(event.get("response_bytes"), len(expected_body))
        self.assertEqual(event.get("response_sha256"), hashlib.sha256(expected_body).hexdigest())

    def test_interrupted_handler_start_keeps_the_started_thread_owned(self) -> None:
        handler_entered = threading.Event()
        release_handler = threading.Event()
        handler_threads: list[threading.Thread] = []
        original_start = threading.Thread.start

        def start(thread: threading.Thread) -> None:
            original_start(thread)
            raise KeyboardInterrupt()

        def read(handler: TraceHandler) -> tuple[bytes, TraceEvent] | None:
            handler_threads.append(threading.current_thread())
            handler_entered.set()
            release_handler.wait(5)
            handler.close_connection = True
            return None

        accepted_connection, client_connection = socket.socketpair()
        try:
            client_connection.sendall(b"GET /held HTTP/1.1\r\nHost: localhost\r\n\r\n")
            with patch.object(TraceHandler, "read_request", read):
                with (
                    patch.object(threading.Thread, "start", start),
                    self.assertRaises(KeyboardInterrupt),
                ):
                    self.proxy.process_request(accepted_connection, ("127.0.0.1", 0))
                self.assertTrue(handler_entered.wait(5))

                with (
                    patch("kuna_tooling.trace_proxy.RETIREMENT_SECONDS", 0.05),
                    self.assertRaisesRegex(RuntimeError, "thread did not retire"),
                ):
                    self.resources.close()
                self.assertTrue(handler_threads[0].is_alive())
                self.assertTrue(self.root.is_dir())
                release_handler.set()
                retire_thread(handler_threads[0], timeout_seconds=5)
            self.resources.close()
            self.assertFalse(self.root.exists())
        finally:
            release_handler.set()
            accepted_connection.close()
            client_connection.close()

    def test_live_partial_request_retains_roots_until_handler_retirement_and_retry(self) -> None:
        handler_entered = threading.Event()
        handler_threads: list[threading.Thread] = []
        original_read = TraceHandler.read_request

        def read(handler: TraceHandler) -> tuple[bytes, TraceEvent] | None:
            handler_threads.append(threading.current_thread())
            handler_entered.set()
            return original_read(handler)

        client_connection = socket.create_connection(
            ("127.0.0.1", self.proxy.server_port), timeout=5
        )
        try:
            with patch.object(TraceHandler, "read_request", read):
                client_connection.sendall(
                    b"PUT /held HTTP/1.1\r\nHost: localhost\r\nContent-Length: 128\r\n\r\nx"
                )
                self.assertTrue(handler_entered.wait(5))

                with (
                    patch("kuna_tooling.trace_proxy.RETIREMENT_SECONDS", 0.05),
                    self.assertRaisesRegex(RuntimeError, "thread did not retire"),
                ):
                    self.resources.close()
                self.assertTrue(handler_threads[0].is_alive())
                self.assertTrue(self.root.is_dir())
                self.assertEqual(self.proxy.socket.fileno(), -1)
                self.assertEqual(self.backend.socket.fileno(), -1)

                client_connection.sendall(b"x" * 127)
                response = http.client.HTTPResponse(client_connection)
                response.begin()
                self.assertEqual((response.status, response.read()), (502, b""))
                response.close()
            retire_thread(handler_threads[0], timeout_seconds=5)
            self.resources.close()
            self.assertFalse(self.root.exists())
        finally:
            client_connection.close()

    def test_interrupt_reaches_backend_as_partial_declared_body(self) -> None:
        self.proxy.should_interrupt_next_put = True
        connection = http.client.HTTPConnection("127.0.0.1", self.proxy.server_port, timeout=5)
        try:
            connection.request("PUT", "/prefix/a/b/c/abcdef", bytes(range(128)))
            with self.assertRaises(http.client.RemoteDisconnected):
                connection.getresponse()
        finally:
            connection.close()

        self.assertTrue(self.backend.put_read_finished.wait(5))
        self.assertEqual(self.backend.declared_put_body_bytes, 128)
        self.assertEqual(self.backend.received_put_body, bytes(range(64)))
        self.assertFalse(self.proxy.should_interrupt_next_put)

        event = self.recorded_event()
        self.assertEqual(event["request_bytes"], 128)
        assert "forwarded_bytes" in event and "status" in event
        self.assertEqual(event["forwarded_bytes"], 64)
        self.assertIsNone(event["status"])


if __name__ == "__main__":
    unittest.main()
