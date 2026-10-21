import hashlib
import http.client
import http.server
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from kuna_tooling.trace_proxy import TraceProxy


class RecordingBackend(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_args) -> None:
        pass

    def do_GET(self) -> None:
        body = b"independent complete backend value" * 4
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_PUT(self) -> None:
        declared_body_bytes = int(self.headers["Content-Length"])
        self.server.received = self.rfile.read(declared_body_bytes)
        self.server.finished.set()
        if len(self.server.received) < declared_body_bytes:
            return
        self.send_response(201)
        self.send_header("Content-Length", "0")
        self.end_headers()


class TraceProxyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.backend = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RecordingBackend)
        self.addCleanup(self.backend.server_close)
        self.backend.finished = threading.Event()
        self.backend.received = None
        self.proxy = TraceProxy(self.backend.server_port, Path(self.directory.name) / "http.jsonl")
        self.addCleanup(self.proxy.server_close)
        for server in (self.backend, self.proxy):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(thread.join, timeout=5)
            self.addCleanup(server.shutdown)

    def recorded_event(self) -> dict:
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

    def test_lost_reply_is_after_an_observed_complete_backend_publication(self) -> None:
        self.proxy.fault = "lost-put-reply"
        connection = http.client.HTTPConnection("127.0.0.1", self.proxy.server_port, timeout=5)
        try:
            connection.request("PUT", "/prefix/a/b/c/key", b"complete publication")
            with self.assertRaises(http.client.RemoteDisconnected):
                connection.getresponse()
        finally:
            connection.close()
        self.assertTrue(self.backend.finished.wait(5))
        self.assertEqual(self.backend.received, b"complete publication")
        event = self.recorded_event()
        self.assertEqual(event["status"], 201)
        self.assertIsNone(event["downstream_status"])
        self.assertTrue(self.proxy.fault_seen.is_set())
        self.assertIsNone(self.proxy.fault)

    def test_interrupted_get_has_a_complete_upstream_and_a_partial_downstream(self) -> None:
        self.proxy.fault = "interrupted-get"
        connection = http.client.HTTPConnection("127.0.0.1", self.proxy.server_port, timeout=5)
        try:
            connection.request("GET", "/prefix/a/b/c/key")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            with self.assertRaises(http.client.IncompleteRead) as interrupted:
                response.read()
        finally:
            connection.close()
        expected = b"independent complete backend value" * 4
        self.assertEqual(interrupted.exception.partial, expected[: len(expected) // 2])
        event = self.recorded_event()
        self.assertEqual(event["response_sha256"], hashlib.sha256(expected).hexdigest())
        self.assertEqual(event["response_bytes"], len(expected))
        self.assertEqual(event["forwarded_response_bytes"], len(expected) // 2)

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
        self.assertEqual(event["forwarded_bytes"], 64)
        self.assertIsNone(event["status"])


if __name__ == "__main__":
    unittest.main()
