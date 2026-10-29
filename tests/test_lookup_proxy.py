"""Observe proxy faults through backend bytes, trace records and handler retirement."""

import http.client
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from kuna_tooling.lookup_proxy import LookupProxy
from kuna_tooling.trace_proxy import TraceEvent
from trace_backend_fixture import RecordingServer


class LookupProxyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

        self.backend = RecordingServer()
        self.addCleanup(self.backend.server_close)
        self.proxy = LookupProxy(self.backend.server_port, Path(self.directory.name) / "http.jsonl")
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

    def test_binding_failure_closes_the_socket_before_any_stall_exists(self) -> None:
        opened_sockets: list[socket.socket] = []

        def fail_bind(proxy: LookupProxy) -> None:
            opened_sockets.append(proxy.socket)
            raise OSError("injected lookup bind failure")

        with (
            patch.object(LookupProxy, "server_bind", autospec=True, side_effect=fail_bind),
            self.assertRaisesRegex(OSError, "injected lookup bind failure"),
        ):
            LookupProxy(12345, Path(self.directory.name) / "failed.jsonl")
        self.assertEqual(len(opened_sockets), 1)
        self.assertEqual(opened_sockets[0].fileno(), -1)

    def test_fast_error_observes_refused_upstream_not_a_synthetic_response(self) -> None:
        with socket.socket() as refused:
            refused.bind(("127.0.0.1", 0))
            self.proxy.backend_port = refused.getsockname()[1]
        connection = http.client.HTTPConnection("127.0.0.1", self.proxy.server_port, timeout=5)
        try:
            connection.request("GET", "/rust-ci/v1/a/b/c/" + "a" * 64)
            response = connection.getresponse()
            self.assertEqual(response.status, 502)
            self.assertEqual(response.read(), b"")
        finally:
            connection.close()

        self.assertFalse(self.backend.received_get.is_set())
        event = self.recorded_event()
        self.assertEqual(event.get("error"), "ConnectionRefusedError")
        self.assertEqual(event.get("response_bytes"), 0)
        self.assertNotIn("fault", event)

    def test_fault_waits_for_its_method_and_skips_the_startup_probe(self) -> None:
        # Fault selection itself owns no sockets; the native cases below exercise transport.
        proxy = LookupProxy.__new__(LookupProxy)
        proxy.lock = threading.Lock()
        proxy.is_stall_armed = True
        proxy.should_stall_all_gets = False
        proxy.stall_threads = []
        proxy.stall_seen = threading.Event()

        self.assertFalse(proxy.take_stall("GET", "/rust-ci/v1/.sccache_check"))
        self.assertFalse(proxy.take_stall("HEAD", "/rust-ci/v1/a/b/c/key"))
        self.assertFalse(proxy.take_stall("PUT", "/rust-ci/v1/a/b/c/key"))
        self.assertTrue(proxy.is_stall_armed)
        self.assertFalse(proxy.stall_seen.is_set())

        self.assertTrue(proxy.take_stall("GET", "/rust-ci/v1/a/b/c/key"))
        self.assertFalse(proxy.is_stall_armed)
        self.assertTrue(proxy.stall_seen.is_set())
        self.assertFalse(proxy.take_stall("GET", "/rust-ci/v1/a/b/c/key"))

    def test_repeated_fault_holds_concurrent_gets_and_retires_every_handler(self) -> None:
        self.proxy.should_stall_all_gets = True
        connections: list[socket.socket] = []
        try:
            for key in (b"a", b"b", b"c"):
                connection = socket.create_connection(
                    ("127.0.0.1", self.proxy.server_port), timeout=5
                )
                connections.append(connection)
                connection.sendall(b"GET /prefix/" + key + b" HTTP/1.1\r\nHost: localhost\r\n\r\n")
            deadline = time.monotonic() + 5
            while len(self.proxy.stall_threads) != 3:
                if time.monotonic() >= deadline:
                    self.fail("concurrent GETs did not all reach the fault")
                time.sleep(0.01)
            for connection in connections:
                connection.settimeout(0.05)
                with self.assertRaises(TimeoutError):
                    connection.recv(1)
            self.assertFalse(self.backend.received_get.is_set())
            self.proxy.should_stall_all_gets = False
            self.proxy.shutdown()
            self.proxy.server_close()
            self.assertEqual(len(self.proxy.records), 3)
            self.assertTrue(all(not thread.is_alive() for thread in self.proxy.stall_threads))
            for event in self.proxy.records:
                self.assertIsNone(event.get("status"))
                self.assertEqual(event.get("response_bytes"), 0)
                self.assertEqual(event.get("forwarded_bytes"), 0)
        finally:
            for connection in connections:
                connection.close()

    def test_stalled_lookup_sends_nothing_until_cleanup_and_retires_its_handler(self) -> None:
        self.proxy.is_stall_armed = True
        with socket.create_connection(
            ("127.0.0.1", self.proxy.server_port), timeout=5
        ) as connection:
            connection.sendall(b"GET /prefix/a/b/c/key HTTP/1.1\r\nHost: localhost\r\n\r\n")
            self.assertTrue(self.proxy.stall_seen.wait(5))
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


if __name__ == "__main__":
    unittest.main()
