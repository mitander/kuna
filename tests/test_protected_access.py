"""Opt-in TLS/Unix access qualification using the maintained transport negative cases.

Run with explicit NGINX_BINARY and KUNA_BINARY. These tests use only owned loopback listeners and
private temporary storage. Distinct-account bypass checks require the separately authorized guest.
"""

import http.client
import json
import os
import ssl
import threading
import time
import unittest
from pathlib import Path

import transport_cases
from kuna_tooling.protected_access import BCRYPT_COST, CONFIG, ProtectedNginx
from kuna_tooling.server import Daemon, object_path
from kuna_tooling.trace_proxy import TraceProxy
from transport_backend_fixture import Upstream


@unittest.skipUnless(os.environ.get("NGINX_BINARY"), "explicit NGINX_BINARY required")
class ProtectedAccessTests(transport_cases.TransportCases):
    config_path = CONFIG
    proxy_binary_environment = "NGINX_BINARY"
    reader_mutation_status = 401
    downstream_keepalive = False
    temporary_directory_parent = "/tmp"

    def daemon(self) -> Daemon:
        store = self.root / "store"
        store.mkdir(mode=0o700)
        daemon = Daemon(store, unix_socket=self.root / "daemon.sock")
        self.addCleanup(daemon.stop)
        daemon.start()
        return daemon

    def upstream(self, mode: str) -> Upstream:
        if mode not in (
            "echo",
            "stall_headers",
            "lost_reply",
            "short_get",
            "cancel",
            "write_stall",
        ):
            raise ValueError("unknown upstream mode")
        endpoint = self.root / f"upstream-{len(list(self.root.glob('upstream-*.sock')))}.sock"
        upstream = Upstream(mode, unix_socket=endpoint)
        self.addCleanup(upstream.close)
        return upstream

    def proxy(self, upstream: Daemon | Upstream | TraceProxy | int) -> ProtectedNginx:
        endpoint = (
            self.root / f"absent-{upstream}.sock"
            if isinstance(upstream, int)
            else upstream.unix_socket
        )
        if endpoint is None:
            raise RuntimeError("protected tests require a Unix upstream")
        proxy = ProtectedNginx(Path(os.environ["NGINX_BINARY"]), endpoint)
        self.addCleanup(proxy.stop)
        proxy.start()
        self.observations.append(
            {"bcrypt_cost": BCRYPT_COST, "hash_generation_seconds": proxy.hash_seconds}
        )
        return proxy

    def trace(self, daemon: Daemon) -> TraceProxy:
        return TraceProxy(
            0,
            self.root / "trace.jsonl",
            unix_socket=self.root / "trace.sock",
            backend_socket=daemon.unix_socket,
        )

    def test_tls_trust_operator_paging_and_credential_stripping(self) -> None:
        daemon = self.daemon()
        proxy = self.proxy(daemon)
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
        started = time.monotonic()
        status, body = self.request(
            proxy, "GET", "/_inspect?slot=0", role="operator", operator=True
        )
        elapsed = time.monotonic() - started
        self.assertEqual(status, 200)
        capture = json.loads(body)
        self.assertEqual(capture["schema_version"], 4)
        for sensitive in [str(daemon.root), "c" * 64, payload.decode(), *proxy.sensitive_values()]:
            self.assertNotIn(sensitive.encode(), body)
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
        strip_proxy = self.proxy(upstream)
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

    def test_explicit_response_closure_on_both_listeners(self) -> None:
        daemon = self.daemon()
        proxy = self.proxy(daemon)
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
        proxy = self.proxy(upstream)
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
        self.addCleanup(client.join, 8)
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
        proxy = self.proxy(daemon)
        old_authorization = proxy.authorization("writer")
        self.assertEqual(self.request(proxy, "GET", "/")[0], 405)
        ports = proxy.port, proxy.operator_port
        proxy.stop()
        replacement = ProtectedNginx(Path(os.environ["NGINX_BINARY"]), proxy.upstream_socket)
        replacement.port, replacement.operator_port = ports
        self.addCleanup(replacement.stop)
        replacement.start()
        self.assertEqual(self.request(replacement, "GET", "/")[0], 405)
        self.assertEqual(
            self.request(
                replacement, "GET", "/", role=None, headers={"Authorization": old_authorization}
            )[0],
            401,
        )


if __name__ == "__main__":
    if not os.environ.get("NGINX_BINARY"):
        raise SystemExit("set NGINX_BINARY to the selected nginx executable")
    unittest.main()
