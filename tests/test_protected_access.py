"""Opt-in TLS/Unix access qualification using the maintained transport negative cases.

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

import transport_cases
from kuna_tooling.benchmark_workload import request_with_deadline
from kuna_tooling.protected_access import BCRYPT_COST, CONFIG, ProtectedNginx
from kuna_tooling.resources import retire_thread
from kuna_tooling.server import Daemon, object_path
from kuna_tooling.trace_proxy import TraceProxy
from transport_backend_fixture import Upstream


@unittest.skipUnless(os.environ.get("NGINX_BINARY"), "explicit NGINX_BINARY required")
class ProtectedAccessTests(transport_cases.TransportCases):
    config_path = CONFIG
    proxy_binary_environment = "NGINX_BINARY"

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
        self.resources.callback(upstream.close)
        upstream.start()
        return upstream

    def proxy(self, upstream: Daemon | Upstream | TraceProxy | int) -> ProtectedNginx:
        endpoint = (
            self.root / f"absent-{upstream}.sock"
            if isinstance(upstream, int)
            else upstream.unix_socket
        )
        if endpoint is None:
            raise RuntimeError("protected tests require a Unix upstream")
        proxy = ProtectedNginx(
            Path(os.environ["NGINX_BINARY"]),
            endpoint,
            operator_socket=upstream.operator_socket if isinstance(upstream, Daemon) else None,
        )
        self.resources.callback(proxy.stop)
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

    def test_saturated_operator_authentication_and_healthy_reuse(self) -> None:
        daemon = self.daemon()
        proxy = self.proxy(daemon)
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
        proxy = self.proxy(daemon)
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
    # Include inherited transport cases. A filtered unittest run is not qualification.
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
            sorted(expected - set(completed)),
            sorted(set(completed) - expected),
        )
        return 1
    return 0 if result.wasSuccessful() and not result.skipped else 1


if __name__ == "__main__":
    raise SystemExit(main())
