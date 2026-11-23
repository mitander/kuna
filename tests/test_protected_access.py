"""Qualify the nginx TLS/Unix route against owned cache and fault-observing upstreams.

Run with explicit NGINX_BINARY and KUNA_BINARY. These tests use only owned loopback listeners and
private temporary storage. Distinct-account bypass checks require the separately authorized guest.
"""

import hashlib
import http.client
import json
import os
import socket
import ssl
import subprocess
import threading
import time
import unittest
from pathlib import Path

from kuna_tooling.http_wire import request_with_deadline
from kuna_tooling.protected_access import BCRYPT_COST, CONFIG, ProtectedNginx
from kuna_tooling.resources import FixtureResources, retire_thread
from kuna_tooling.server import Daemon, binary_path, object_path
from kuna_tooling.trace_proxy import TraceProxy
from transport_backend_fixture import Mode, Upstream


def check_inspection_redaction(body: bytes, sensitive_values: list[str]) -> None:
    if any(value.encode() in body for value in sensitive_values):
        raise AssertionError("protected inspection contained sensitive data")


@unittest.skipUnless(os.environ.get("NGINX_BINARY"), "explicit NGINX_BINARY required")
class ProtectedAccessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.resources = FixtureResources()
        self.addCleanup(self.resources.close)
        self.root = self.resources.directory(prefix="kuna-transport-", parent=Path("/tmp"))
        self.observations: list[dict[str, object]] = []
        self.addCleanup(self.save_observations)

    def save_observations(self) -> None:
        if output := os.environ.get("KUNA_ACCESS_RESULTS"):
            directory = Path(output)
            directory.mkdir(parents=True, exist_ok=True)
            record = {
                "test": self.id(),
                "config_sha256": hashlib.sha256(CONFIG.read_bytes()).hexdigest(),
                "proxy_sha256": hashlib.sha256(
                    Path(os.environ["NGINX_BINARY"]).read_bytes()
                ).hexdigest(),
                "kuna_sha256": hashlib.sha256(binary_path().read_bytes()).hexdigest(),
                "observations": self.observations,
            }
            # Keep Class.method.json leaf names within portable tar's 100-byte name field.
            # Longer diagnostic names can pass locally but prevent retrieval of the whole run.
            (directory / (type(self).__name__ + "." + self._testMethodName + ".json")).write_text(
                json.dumps(record, indent=2) + "\n"
            )

    def daemon(self) -> Daemon:
        store = self.root / "store"
        store.mkdir(mode=0o700)
        daemon = Daemon(
            store,
            unix_socket=self.root / "daemon.sock",
            operator_socket=self.root / "operator.sock",
        )
        self.resources.callback(daemon.stop)
        daemon.start()
        return daemon

    def upstream(self, mode: Mode) -> Upstream:
        endpoint = self.root / f"upstream-{len(list(self.root.glob('upstream-*.sock')))}.sock"
        upstream = Upstream(mode, unix_socket=endpoint)
        self.resources.callback(upstream.close)
        upstream.start()
        return upstream

    def proxy(self, endpoint: Path | None, operator_socket: Path | None = None) -> ProtectedNginx:
        if endpoint is None:
            raise RuntimeError("protected tests require a Unix upstream")
        proxy = ProtectedNginx(
            Path(os.environ["NGINX_BINARY"]),
            endpoint,
            operator_socket=operator_socket,
        )
        self.resources.callback(proxy.stop)
        proxy.start()
        self.observations.append(
            {"bcrypt_cost": BCRYPT_COST, "hash_generation_seconds": proxy.hash_seconds}
        )
        return proxy

    def request(
        self,
        proxy: ProtectedNginx,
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
        proxy = self.proxy(daemon.unix_socket, daemon.operator_socket)
        path = object_path("a" * 64)
        for body in (b"first", b"replacement" * 16384):
            self.assertEqual(self.request(proxy, "PUT", path, body)[0], 201)
            self.assertEqual(self.request(proxy, "GET", path, role="reader"), (200, body))
            self.assertEqual((daemon.root / ("a" * 64)).read_bytes()[48:], body)
        matrix = [
            ("GET", path, None, False, 401),
            ("PUT", path, "reader", False, 401),
            ("MKCOL", "/rust-ci/v1/", "reader", False, 401),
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
        accepted_proxy = self.proxy(accepted.unix_socket)
        self.assertEqual(
            self.request(accepted_proxy, "PUT", object_path("a" * 64), b"x" * 67108864),
            (200, b"ok"),
        )
        self.assertEqual(accepted.received_bytes, 67108864)
        upstream = self.upstream("lost_reply")
        proxy = self.proxy(upstream.unix_socket)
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
            proxy = self.proxy(upstream.unix_socket)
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
        proxy = self.proxy(self.root / "absent.sock")
        started = time.monotonic()
        self.assertEqual(self.request(proxy, "GET", object_path("c" * 64))[0], 502)
        elapsed = time.monotonic() - started
        self.assertLessEqual(elapsed, 5)
        self.observations.append({"case": "absent", "seconds": elapsed})
        upstream = self.upstream("stall_headers")
        proxy = self.proxy(upstream.unix_socket)
        started = time.monotonic()
        status, _ = self.request(proxy, "GET", object_path("c" * 64))
        elapsed = time.monotonic() - started
        self.assertEqual(status, 504)
        self.assertLess(elapsed, 4)
        self.assertTrue(upstream.cancelled.wait(1))
        self.observations.append({"case": "stalled_headers", "seconds": elapsed, "status": status})
        upstream = self.upstream("short_get")
        proxy = self.proxy(upstream.unix_socket)
        with self.assertRaises((http.client.IncompleteRead, http.client.RemoteDisconnected)):
            self.request(proxy, "GET", object_path("c" * 64))
        self.observations.append({"case": "short_get", "complete_delivery": False})

    def test_partial_downstream_upload_streams_and_cleans_up_without_traffic(self) -> None:
        daemon = self.daemon()
        proxy = self.proxy(daemon.unix_socket, daemon.operator_socket)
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

    def test_downstream_closure_and_stalled_response_body(self) -> None:
        upstream = self.upstream("echo")
        proxy = self.proxy(upstream.unix_socket)
        # HTTPConnection can silently reconnect. Open each raw connection explicitly because the
        # protected profile closes responses. The TLS suite separately observes physical peer EOF.
        for _ in range(2):
            with proxy.connect() as peer:
                peer.sendall(
                    (
                        f"GET {object_path('b' * 64)} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                        f"Authorization: {proxy.authorization('writer')}\r\n\r\n"
                    ).encode()
                )
                response = http.client.HTTPResponse(peer)
                try:
                    response.begin()
                    self.assertTrue(response.will_close)
                    self.assertEqual((response.status, response.read()), (200, b"ok"))
                finally:
                    response.close()
        self.assertEqual(upstream.attempts, 2)
        self.observations.append(
            {
                "case": "downstream_keepalive",
                "reuse_allowed": False,
                "upstream_connections": 2,
            }
        )
        upstream = self.upstream("cancel")
        proxy = self.proxy(upstream.unix_socket)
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
        proxy = self.proxy(upstream.unix_socket)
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
        trace = TraceProxy(
            0,
            self.root / "trace.jsonl",
            unix_socket=self.root / "trace.sock",
            backend_socket=daemon.unix_socket,
        )
        self.resources.callback(trace.stop)
        trace.start()
        proxy = self.proxy(trace.unix_socket)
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

    def test_tls_trust_operator_paging_and_credential_stripping(self) -> None:
        daemon = self.daemon()
        proxy = self.proxy(daemon.unix_socket, daemon.operator_socket)
        untrusted = http.client.HTTPSConnection("127.0.0.1", proxy.port, timeout=5)
        try:
            with self.assertRaises(ssl.SSLCertVerificationError):
                untrusted.request("GET", "/")
        finally:
            untrusted.close()
        plaintext = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=5)
        try:
            plaintext.request("GET", "/")
            self.assertEqual(plaintext.getresponse().status, 400)
        finally:
            plaintext.close()

        path = object_path("c" * 64)
        payload = b"private fixture payload"
        self.assertEqual(self.request(proxy, "PUT", path, payload)[0], 201)
        received = request_with_deadline(
            proxy.connection(), "GET", path, None, {"Authorization": proxy.authorization("reader")}
        )
        self.assertEqual(received, (200, len(payload), hashlib.sha256(payload).digest()))
        started = time.monotonic()
        status, body = self.request(
            proxy, "GET", "/_inspect?slot=0", role="operator", operator=True
        )
        elapsed = time.monotonic() - started
        self.assertEqual(status, 200)
        check_inspection_redaction(
            body, [str(daemon.root), "c" * 64, payload.decode(), *proxy.sensitive_values()]
        )
        capture = json.loads(body)
        self.assertEqual(capture["schema_version"], 4)
        for target in ("/_inspect?slot=0", "/_inspect?slot=0&alias=1", "/%5finspect", "/_ready"):
            self.assertEqual(self.request(proxy, "GET", target)[0], 404)
        for target in ("/_inspect/0", "/_inspect?slot=-1", "/_inspect?slot=0&alias=1"):
            self.assertEqual(
                self.request(proxy, "GET", target, role="operator", operator=True)[0], 404
            )
        self.observations.append(
            {
                "case": "protected_inspection",
                "observation_seconds": elapsed,
                "capture_bytes": len(body),
            }
        )

        upstream = self.upstream("echo")
        strip_proxy = self.proxy(upstream.unix_socket)
        self.assertEqual(
            self.request(
                strip_proxy,
                "GET",
                path,
                headers={"Proxy-Authorization": strip_proxy.authorization("operator")},
            ),
            (200, b"ok"),
        )
        self.assertFalse(upstream.has_authorization)
        self.assertFalse(upstream.has_compression)

    def test_saturated_operator_authentication_and_healthy_reuse(self) -> None:
        daemon = self.daemon()
        proxy = self.proxy(daemon.unix_socket, daemon.operator_socket)
        self.assertNotEqual(proxy.upstream_socket, proxy.operator_socket)
        started = time.monotonic()
        status, body = self.request(proxy, "GET", "/_inspect", role="operator", operator=True)
        baseline_seconds = time.monotonic() - started
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["readiness"], "ready")
        held: list[socket.socket] = []
        try:
            # The trusted local fixture fills backend slots directly so proxy inactivity timers
            # cannot release the pressure before the control request. Operator observations still
            # traverse the real TLS/authentication/Unix route at bcrypt cost 12.
            for index in range(16):
                peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                held.append(peer)
                peer.settimeout(1)
                peer.connect(str(daemon.unix_socket))
                peer.sendall(
                    (
                        f"PUT {object_path(f'{index:064x}')} HTTP/1.1\r\n"
                        "Host: localhost\r\nContent-Length: 2\r\n\r\nx"
                    ).encode()
                )
                deadline = time.monotonic() + 1
                while True:
                    files = list(daemon.root.glob(".upload-*"))
                    if len(files) == index + 1 and all(path.stat().st_size == 49 for path in files):
                        break
                    self.assertLess(time.monotonic(), deadline, "uploads did not reach owned files")
                    time.sleep(0.002)
            deadline = time.monotonic() + 2
            while True:
                started = time.monotonic()
                status, body = self.request(
                    proxy, "GET", "/_inspect", role="operator", operator=True
                )
                saturated_seconds = time.monotonic() - started
                self.assertEqual(status, 200)
                capture = json.loads(body)
                if capture["engine"]["available"] == 8:
                    break
                self.assertLess(time.monotonic(), deadline)
            self.assertLess(
                saturated_seconds, 2, "protected observation exceeded qualification bound"
            )
            self.assertEqual(capture["readiness"], "saturated")
            self.assertEqual(capture["core"]["reserved_bytes"], 800)
            self.assertEqual(sum(item is not None for item in capture["connections"]), 16)
            self.assertEqual(capture["operator"]["connections_max"], 2)
            physical_before = {
                path.name: path.read_bytes() for path in daemon.root.glob(".upload-*")
            }
            self.assertEqual(len(physical_before), 16)
            for role in (None, "reader", "writer"):
                self.assertEqual(
                    self.request(proxy, "GET", "/_inspect", role=role, operator=True)[0], 401
                )
            self.assertEqual(self.request(proxy, "GET", "/_inspect")[0], 404)
            status, body = self.request(proxy, "GET", "/_inspect", role="operator", operator=True)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["core"], capture["core"])
            self.assertEqual(
                {path.name: path.read_bytes() for path in daemon.root.glob(".upload-*")},
                physical_before,
            )
            self.observations.append(
                {
                    "case": "saturated_operator",
                    "data_slots": 16,
                    "credits_available": 8,
                    "baseline_seconds": baseline_seconds,
                    "saturated_seconds": saturated_seconds,
                    "response_bound_seconds": 2,
                    "capture": capture,
                    "pressure_source": "owned direct Unix data peers",
                    "authoritative_state_unchanged": True,
                }
            )
        finally:
            for peer in held:
                peer.close()
        deadline = time.monotonic() + 3
        while list(daemon.root.glob(".upload-*")):
            self.assertLess(time.monotonic(), deadline, "private uploads did not settle")
            time.sleep(0.01)
        path = object_path("b" * 64)
        self.assertEqual(self.request(proxy, "PUT", path, b"healthy")[0], 201)
        self.assertEqual(self.request(proxy, "GET", path), (200, b"healthy"))
        self.assertEqual((daemon.root / ("b" * 64)).read_bytes()[48:], b"healthy")

    def test_explicit_response_closure_on_both_listeners(self) -> None:
        daemon = self.daemon()
        proxy = self.proxy(daemon.unix_socket, daemon.operator_socket)
        path = object_path("e" * 64)
        cases = (
            ("writer", False, "PUT", path, b"complete value", 201),
            ("reader", False, "GET", path, b"", 200),
            ("reader", False, "PROPFIND", "/rust-ci/v1/e/e/e/", b"", 207),
            ("reader", False, "PUT", path, b"forbidden replacement", 401),
            (None, False, "GET", path, b"", 401),
            ("operator", True, "GET", "/_inspect", b"", 200),
        )
        for role, operator, method, target, payload, expected_status in cases:
            with self.subTest(role=role, method=method, operator=operator):
                connection = proxy.connection(operator=operator)
                try:
                    connection.connect()
                    stream = connection.sock
                    if stream is None:
                        raise RuntimeError("fixture TLS connection did not open")
                    headers = (
                        f"{method} {target} HTTP/1.1\r\n"
                        "Host: localhost\r\n"
                        "Connection: keep-alive\r\n"
                        "Depth: 0\r\n"
                        f"Content-Length: {len(payload)}\r\n"
                    )
                    if role is not None:
                        headers += f"Authorization: {proxy.authorization(role)}\r\n"
                    stream.sendall(headers.encode() + b"\r\n" + payload)
                    # HTTPConnection.getresponse would close its own socket when it sees the
                    # response header. Keep this raw TLS peer open to observe nginx's actual EOF.
                    response = http.client.HTTPResponse(stream)
                    try:
                        response.begin()
                        self.assertEqual(response.status, expected_status)
                        self.assertEqual(response.getheader("Connection"), "close")
                        response.read()
                    finally:
                        response.close()
                    stream.settimeout(1)
                    self.assertEqual(stream.recv(1), b"")
                finally:
                    connection.close()
        self.observations.append(
            {"case": "explicit_downstream_closure", "responses": len(cases), "peer_eof": True}
        )

    def test_stalled_upstream_writes_close_without_consuming_the_full_body(self) -> None:
        upstream = self.upstream("write_stall")
        proxy = self.proxy(upstream.unix_socket)
        statuses: list[int] = []
        errors: list[str] = []

        def upload() -> None:
            connection = proxy.connection()
            try:
                connection.request(
                    "PUT",
                    object_path("d" * 64),
                    b"x" * (8 * 1024 * 1024),
                    headers={"Authorization": proxy.authorization("writer")},
                )
                statuses.append(connection.getresponse().status)
            except (OSError, http.client.HTTPException) as error:
                errors.append(type(error).__name__)
            finally:
                connection.close()

        client = threading.Thread(target=upload)
        self.resources.callback(lambda: retire_thread(client, timeout_seconds=8))
        client.start()
        self.assertTrue(upstream.started.wait(3))
        self.assertTrue(
            upstream.cancelled.wait(4), "proxy write inactivity must close the Unix peer"
        )
        client.join(8)
        self.assertFalse(client.is_alive())
        self.assertIsNotNone(upstream.close_seconds)
        assert upstream.close_seconds is not None
        self.assertGreater(upstream.close_seconds, 1.5)
        self.assertLess(upstream.close_seconds, 4)
        self.assertLess(upstream.received_bytes, 8 * 1024 * 1024)
        self.assertEqual(upstream.attempts, 1)
        self.assertTrue(statuses or errors, "client must report its transport outcome")
        self.assertTrue(all(status in (502, 504) for status in statuses))
        self.observations.append(
            {
                "case": "upstream_write_inactivity",
                "upstream_close_seconds": upstream.close_seconds,
                "upstream_read_bytes": upstream.received_bytes,
                "client_statuses": statuses,
                "client_errors": errors,
                "publication": "not established by the client outcome",
            }
        )

    def test_rotation_rejects_previous_credentials_at_the_same_endpoints(self) -> None:
        daemon = self.daemon()
        proxy = self.proxy(daemon.unix_socket, daemon.operator_socket)
        old_authorization = proxy.authorization("writer")
        self.assertEqual(self.request(proxy, "GET", "/")[0], 405)
        ports = proxy.port, proxy.operator_port
        proxy.stop()
        replacement = ProtectedNginx(
            Path(os.environ["NGINX_BINARY"]),
            proxy.upstream_socket,
            operator_socket=proxy.operator_socket,
        )
        replacement.port, replacement.operator_port = ports
        self.resources.callback(replacement.stop)
        replacement.start()
        self.assertEqual(self.request(replacement, "GET", "/")[0], 405)
        self.assertEqual(
            self.request(
                replacement, "GET", "/", role=None, headers={"Authorization": old_authorization}
            )[0],
            401,
        )


def main() -> int:
    for name in ("NGINX_BINARY", "HTPASSWD_BINARY", "OPENSSL_BINARY"):
        value = os.environ.get(name)
        if not value or not Path(value).is_absolute() or not os.access(value, os.X_OK):
            raise RuntimeError(f"set {name} to an explicitly provisioned executable")
    version = subprocess.run(
        [os.environ["OPENSSL_BINARY"], "version"],
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    ).stdout
    if not version.startswith("OpenSSL 3."):
        raise RuntimeError("protected qualification requires OpenSSL 3")
    # Keep the qualifying inventory independent of unittest discovery.
    required = {
        "test_complete_bytes_roles_routes_framing_and_replacement",
        "test_proxy_body_limit_with_independent_upstream_byte_count",
        "test_upstream_headers_keepalive_and_lost_reply_are_not_retried",
        "test_absent_stalled_and_incomplete_upstream_have_distinct_outcomes",
        "test_partial_downstream_upload_streams_and_cleans_up_without_traffic",
        "test_downstream_closure_and_stalled_response_body",
        "test_downstream_disconnect_closes_upstream",
        "test_interrupted_upload_and_lost_publication_reply_preserve_physical_truth",
        "test_tls_trust_operator_paging_and_credential_stripping",
        "test_saturated_operator_authentication_and_healthy_reuse",
        "test_explicit_response_closure_on_both_listeners",
        "test_stalled_upstream_writes_close_without_consuming_the_full_body",
        "test_rotation_rejects_previous_credentials_at_the_same_endpoints",
    }
    completed: list[str] = []

    class Result(unittest.TextTestResult):
        def addSuccess(self, test: unittest.TestCase) -> None:
            completed.append(test.id())
            super().addSuccess(test)

    class Runner(unittest.TextTestRunner):
        def _makeResult(self) -> Result:
            return Result(self.stream, self.descriptions, self.verbosity)

    runner = Runner(verbosity=2)
    result = unittest.main(exit=False, testRunner=runner).result
    expected = {f"{__name__}.ProtectedAccessTests.{case}" for case in required}
    if set(completed) != expected or len(completed) != len(expected):
        print(
            "protected inventory mismatch:",
            "missing",
            sorted(expected - set(completed)),
            "unexpected",
            sorted(set(completed) - expected),
            "duplicate",
            sorted({case for case in completed if completed.count(case) > 1}),
        )
        return 1
    return 0 if result.wasSuccessful() and not result.skipped else 1


if __name__ == "__main__":
    raise SystemExit(main())
