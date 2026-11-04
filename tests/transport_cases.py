"""Shared wire/resource observations for proxy experiments and protected access qualification.

Concrete suites select the executable and composition. These cases observe the actual upstream,
complete stored bytes and socket retirement rather than implementing cache or authorization policy.
"""

import hashlib
import http.client
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from abc import ABC, abstractmethod
from contextlib import ExitStack
from pathlib import Path
from typing import Protocol

from kuna_tooling.server import Daemon, binary_path, object_path, unused_port
from kuna_tooling.trace_proxy import TraceProxy
from transport_backend_fixture import Upstream


class ProxyEndpoint(Protocol):
    port: int
    operator_port: int

    def authorization(self, role: str) -> str: ...
    def connection(self, *, operator: bool = False) -> http.client.HTTPConnection: ...
    def connect(self) -> socket.socket: ...
    def stop(self) -> None: ...


class TransportCases(unittest.TestCase, ABC):
    config_path: Path
    proxy_binary_environment: str
    reader_mutation_status = 403
    downstream_keepalive = True
    temporary_directory_parent: str | None = None

    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory(
            prefix="kuna-transport-", dir=self.temporary_directory_parent
        )
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.observations: list[dict[str, object]] = []
        self.addCleanup(self.save_observations)

    def save_observations(self) -> None:
        if output := os.environ.get("KUNA_ACCESS_RESULTS") or os.environ.get("KUNA_CADDY_RESULTS"):
            directory = Path(output)
            directory.mkdir(parents=True, exist_ok=True)
            record = {
                "test": self.id(),
                "config_sha256": hashlib.sha256(self.config_path.read_bytes()).hexdigest(),
                "proxy_sha256": hashlib.sha256(
                    Path(os.environ[self.proxy_binary_environment]).read_bytes()
                ).hexdigest(),
                "kuna_sha256": hashlib.sha256(binary_path().read_bytes()).hexdigest(),
                "observations": self.observations,
            }
            # Keep Class.method.json leaf names within portable tar's 100-byte name field.
            # Longer diagnostic names can pass locally but prevent retrieval of the whole run.
            (directory / (type(self).__name__ + "." + self._testMethodName + ".json")).write_text(
                json.dumps(record, indent=2) + "\n"
            )

    @abstractmethod
    def proxy(self, upstream: Daemon | Upstream | TraceProxy | int) -> ProxyEndpoint:
        """Start an owned proxy for this suite's selected upstream transport."""
        raise NotImplementedError

    def daemon(self) -> Daemon:
        store = self.root / "store"
        store.mkdir()
        daemon = Daemon(store)
        self.addCleanup(daemon.stop)
        daemon.start()
        return daemon

    def upstream(self, mode: str) -> Upstream:
        # Deliberate finite fixture selection, not an arbitrary handler callback.
        if mode not in ("echo", "stall_headers", "lost_reply", "short_get", "cancel"):
            raise ValueError("unknown upstream mode")
        upstream = Upstream(mode)
        self.addCleanup(upstream.close)
        return upstream

    def trace(self, daemon: Daemon) -> TraceProxy:
        return TraceProxy(daemon.port, self.root / "trace.jsonl")

    def request(
        self,
        proxy: ProxyEndpoint,
        method: str,
        path: str,
        body: bytes | None = None,
        *,
        role: str | None = "writer",
        operator: bool = False,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes]:
        selected = dict(headers or {})
        if role is not None:
            selected["Authorization"] = proxy.authorization(role)
        connection = proxy.connection(operator=operator)
        try:
            if method == "PROPFIND":
                selected.setdefault("Depth", "0")
            connection.request(method, path, body=body, headers=selected)
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def test_complete_bytes_roles_routes_framing_and_replacement(self) -> None:
        daemon = self.daemon()
        proxy = self.proxy(daemon)
        path = object_path("a" * 64)
        for body in (b"first", b"replacement" * 16384):
            self.assertEqual(self.request(proxy, "PUT", path, body)[0], 201)
            self.assertEqual(self.request(proxy, "GET", path, role="reader"), (200, body))
            self.assertEqual((daemon.root / ("a" * 64)).read_bytes()[48:], body)
        matrix = [
            ("GET", path, None, False, 401),
            ("PUT", path, "reader", False, self.reader_mutation_status),
            ("MKCOL", "/rust-ci/v1/", "reader", False, self.reader_mutation_status),
            ("MKCOL", "/rust-ci/v1/", "writer", False, 405),
            ("PROPFIND", "/rust-ci/v1/", "reader", False, 207),
            ("GET", "/_inspect", "writer", False, 404),
            ("GET", "/_inspect", "operator", True, 200),
            ("GET", "/_inspect", "writer", True, 401),
            ("GET", path, "operator", True, 404),
        ]
        for method, target, role, operator, expected in matrix:
            with self.subTest(method=method, target=target, role=role, operator=operator):
                status, _ = self.request(proxy, method, target, role=role, operator=operator)
                self.assertEqual(status, expected)
                self.observations.append(
                    {
                        "method": method,
                        "route": target,
                        "role": role,
                        "operator": operator,
                        "status": status,
                    }
                )
        for target in (
            "/%5finspect",
            "/rust-ci/v1/../_inspect",
            path + "?alias=1",
            path.replace("/a/", "/%61/", 1),
            "/rust-ci/v1//a",
            "/_ready",
        ):
            self.assertEqual(self.request(proxy, "GET", target)[0], 404)
        self.assertEqual(
            self.request(
                proxy, "GET", path, role=None, headers={"Authorization": "Basic d3Jvbmc6d3Jvbmc="}
            )[0],
            401,
        )
        self.assertEqual(self.request(proxy, "PUT", "/rust-ci/v1/.sccache_check", b"probe")[0], 201)
        self.assertEqual(self.request(proxy, "GET", "/rust-ci/v1/.sccache_check"), (200, b"probe"))

        # Unknown-length/chunked input is not silently buffered into a different cache contract.
        with proxy.connect() as peer:
            peer.sendall(
                (
                    f"PUT {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                    f"Authorization: {proxy.authorization('writer')}\r\n"
                    "Transfer-Encoding: chunked\r\n\r\n3\r\nnew\r\n0\r\n\r\n"
                ).encode()
            )
            response = http.client.HTTPResponse(peer)
            response.begin()
            # Kuna may return its framing rejection before the proxy's upstream body write fails.
            # Depending on transport ordering the proxy exposes 400 or 502, never publication.
            self.assertIn(response.status, (400, 502))
            self.observations.append({"case": "chunked", "status": response.status})
            response.close()
        self.assertEqual(self.request(proxy, "GET", path)[1], b"replacement" * 16384)
        self.assertEqual((daemon.root / ("a" * 64)).read_bytes()[48:], b"replacement" * 16384)
        self.assertNotEqual(
            self.request(proxy, "GET", path, headers={"X-Large": "x" * 20000})[0], 200
        )

    def test_proxy_body_limit_with_independent_upstream_byte_count(self) -> None:
        accepted = self.upstream("echo")
        accepted_proxy = self.proxy(accepted)
        self.assertEqual(
            self.request(accepted_proxy, "PUT", object_path("a" * 64), b"x" * 67108864),
            (200, b"ok"),
        )
        self.assertEqual(accepted.received_bytes, 67108864)
        upstream = self.upstream("lost_reply")
        proxy = self.proxy(upstream)
        # One explicit 64-MiB-plus-one allocation challenges the configured boundary. The raw
        # observer counts incoming bytes without retaining a second copy of this payload.
        status, _ = self.request(proxy, "PUT", object_path("a" * 64), b"x" * 67108865)
        self.assertEqual(status, 413)
        # A known over-limit Content-Length may be refused before opening the upstream.
        # Otherwise the independent observer must still see no more than the accepted bound.
        if not upstream.started.wait(1):
            self.assertEqual(upstream.attempts, 0)
        self.assertLessEqual(upstream.received_bytes, 67108864)
        self.observations.append(
            {
                "case": "body_limit",
                "status": status,
                "offered_bytes": 67108865,
                "upstream_bytes": upstream.received_bytes,
            }
        )

    def test_upstream_headers_keepalive_and_lost_reply_are_not_retried(self) -> None:
        for method in ("GET", "PUT", "PROPFIND", "MKCOL"):
            upstream = self.upstream("lost_reply")
            proxy = self.proxy(upstream)
            status, _ = self.request(
                proxy, method, object_path("b" * 64), b"abc" if method == "PUT" else None
            )
            self.assertEqual(status, 502)
            self.assertTrue(upstream.started.wait(1))
            time.sleep(0.1)
            self.assertEqual(upstream.attempts, 1)
            self.assertFalse(upstream.has_authorization)
            self.assertFalse(upstream.has_compression)
            self.assertEqual(upstream.declared_bytes, 3 if method == "PUT" else 0)
            self.assertEqual(upstream.received_bytes, 3 if method == "PUT" else 0)
            self.observations.append(
                {
                    "method": method,
                    "attempts": upstream.attempts,
                    "status": status,
                    "authorization_forwarded": False,
                }
            )
            proxy.stop()
            upstream.close()

    def test_absent_stalled_and_incomplete_upstream_have_distinct_outcomes(self) -> None:
        proxy = self.proxy(unused_port())
        started = time.monotonic()
        self.assertEqual(self.request(proxy, "GET", object_path("c" * 64))[0], 502)
        self.observations.append({"case": "absent", "seconds": time.monotonic() - started})
        upstream = self.upstream("stall_headers")
        proxy = self.proxy(upstream)
        started = time.monotonic()
        status, _ = self.request(proxy, "GET", object_path("c" * 64))
        elapsed = time.monotonic() - started
        self.assertEqual(status, 504)
        self.assertLess(elapsed, 4)
        self.assertTrue(upstream.cancelled.wait(1))
        self.observations.append({"case": "stalled_headers", "seconds": elapsed, "status": status})
        upstream = self.upstream("short_get")
        proxy = self.proxy(upstream)
        with self.assertRaises((http.client.IncompleteRead, http.client.RemoteDisconnected)):
            self.request(proxy, "GET", object_path("c" * 64))
        self.observations.append({"case": "short_get", "complete_delivery": False})

    def test_partial_downstream_upload_streams_and_cleans_up_without_traffic(self) -> None:
        daemon = self.daemon()
        proxy = self.proxy(daemon)
        path = object_path("f" * 64)
        self.assertEqual(self.request(proxy, "PUT", path, b"old complete value")[0], 201)
        with proxy.connect() as peer:
            peer.sendall(
                (
                    f"PUT {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                    f"Authorization: {proxy.authorization('writer')}\r\n"
                    "Content-Length: 100000\r\n\r\npart"
                ).encode()
            )
            deadline = time.monotonic() + 2
            while not list(daemon.root.glob(".upload-*")) and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(list(daemon.root.glob(".upload-*")), "body must stream before EOF")
        deadline = time.monotonic() + 3
        while list(daemon.root.glob(".upload-*")) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(list(daemon.root.glob(".upload-*")), [])
        self.assertEqual((daemon.root / ("f" * 64)).read_bytes()[48:], b"old complete value")
        self.assertEqual(self.request(proxy, "GET", path), (200, b"old complete value"))
        self.observations.append(
            {
                "case": "downstream_partial_put",
                "streamed_before_eof": True,
                "private_file_removed_without_traffic": True,
                "old_value_preserved": True,
            }
        )

    def test_keepalive_and_stalled_response_body(self) -> None:
        upstream = self.upstream("echo")
        proxy = self.proxy(upstream)
        # HTTPConnection can silently reconnect. Reuse one raw socket only when the selected
        # profile allows it, otherwise open the next connection explicitly after server closure.
        with ExitStack() as peers:
            peer = peers.enter_context(proxy.connect())
            for request_index in range(2):
                if request_index and not self.downstream_keepalive:
                    peer = peers.enter_context(proxy.connect())
                peer.sendall(
                    (
                        f"GET {object_path('b' * 64)} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                        f"Authorization: {proxy.authorization('writer')}\r\n\r\n"
                    ).encode()
                )
                response = http.client.HTTPResponse(peer)
                try:
                    response.begin()
                    self.assertEqual(response.will_close, not self.downstream_keepalive)
                    self.assertEqual((response.status, response.read()), (200, b"ok"))
                finally:
                    response.close()
        self.assertEqual(upstream.attempts, 2)
        self.observations.append(
            {
                "case": "downstream_keepalive",
                "reuse_allowed": self.downstream_keepalive,
                "upstream_connections": 2,
            }
        )
        upstream = self.upstream("cancel")
        proxy = self.proxy(upstream)
        started = time.monotonic()
        with self.assertRaises(http.client.IncompleteRead):
            self.request(proxy, "GET", object_path("b" * 64))
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 4)
        self.assertTrue(upstream.cancelled.wait(1))
        self.observations.append(
            {"case": "stalled_response_body", "seconds": elapsed, "complete_delivery": False}
        )

    def test_downstream_disconnect_closes_upstream(self) -> None:
        upstream = self.upstream("cancel")
        proxy = self.proxy(upstream)
        with proxy.connect() as peer:
            peer.sendall(
                (
                    f"GET {object_path('d' * 64)} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                    f"Authorization: {proxy.authorization('writer')}\r\n\r\n"
                ).encode()
            )
            self.assertTrue(upstream.started.wait(3))
            self.assertIn(b"200", peer.recv(4096))
        started = time.monotonic()
        cancelled = upstream.cancelled.wait(1)
        self.assertTrue(cancelled, "downstream closure must propagate upstream")
        self.observations.append(
            {
                "upstream_closed_within_one_second": cancelled,
                "observation_seconds": time.monotonic() - started,
            }
        )

    def test_interrupted_upload_and_lost_publication_reply_preserve_physical_truth(self) -> None:
        daemon = self.daemon()
        trace = self.trace(daemon)
        self.addCleanup(trace.server_close)
        thread = threading.Thread(target=trace.serve_forever)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(trace.shutdown)
        proxy = self.proxy(trace)
        path = object_path("e" * 64)
        trace.should_interrupt_next_put = True
        self.assertEqual(self.request(proxy, "PUT", path, b"incomplete" * 100)[0], 502)
        deadline = time.monotonic() + 3
        while list(daemon.root.glob(".upload-*")) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(list(daemon.root.glob(".upload-*")), [])
        self.assertFalse((daemon.root / ("e" * 64)).exists())
        trace.should_drop_next_put_reply = True
        self.assertEqual(self.request(proxy, "PUT", path, b"published despite lost reply")[0], 502)
        self.assertEqual(
            (daemon.root / ("e" * 64)).read_bytes()[48:], b"published despite lost reply"
        )
        self.assertEqual(self.request(proxy, "GET", path), (200, b"published despite lost reply"))
        with trace.lock:
            puts = [event for event in trace.records if event["method"] == "PUT"]
            self.assertEqual(len(puts), 2)
            self.assertEqual(puts[1].get("status"), 201)
            self.assertEqual(puts[1].get("fault"), "lost_put_reply")
            self.assertTrue(all(event["auth_scheme"] == "" for event in trace.records))
        self.observations.append(
            {
                "case": "lost_publication_reply",
                "client_status": 502,
                "physical_body_verified": True,
                "put_attempts": 1,
            }
        )
