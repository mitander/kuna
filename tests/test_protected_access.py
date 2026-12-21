"""Qualify the nginx TLS/Unix route against owned cache and fault-observing upstreams.

Run with explicit NGINX_BINARY and KUNA_BINARY. These tests use only owned loopback listeners and
private temporary storage. Distinct-account bypass checks require the separately authorized guest.
"""

import hashlib
import http.client
import json
import os
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import unittest
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

from kuna_tooling.evidence_json import array, count, object_record, require
from kuna_tooling.http_wire import bounded_connection, request_with_deadline
from kuna_tooling.protected_access import BCRYPT_COST, CONFIG, VERIFIER_CONFIG, ProtectedNginx
from kuna_tooling.resources import FixtureResources, retire_thread
from kuna_tooling.server import Daemon, binary_path, object_path
from kuna_tooling.terminal import event, printable
from kuna_tooling.trace_proxy import InterruptPut, TraceProxy
from kuna_tooling.verify_evidence import TRANSPORT_CASES
from transport_backend_fixture import Mode, Upstream
from verification_fixture import DecisionGate, listener, readable


def _inspection_record(body: bytes, sensitive_values: list[str]) -> dict[str, object]:
    if any(value.encode() in body for value in sensitive_values):
        raise AssertionError("protected inspection contained sensitive data")

    # Retain every member name and value for this check, even if a duplicate key would later
    # be overwritten. Use one JSON spelling on both sides so equivalent escapes compare equal.
    members: object = json.loads(body, object_pairs_hook=list)
    normalized = json.dumps(members)
    if any(json.dumps(value)[1:-1] in normalized for value in sensitive_values):
        raise AssertionError("protected inspection contained sensitive data")
    return object_record(json.loads(body))


def observe_saturated_operator(
    inspect: Callable[[str | None, bool], tuple[int, bytes]],
    store: Path,
    sensitive_values: list[str],
    baseline_seconds: float,
) -> dict[str, object]:
    deadline = time.monotonic() + 2
    while True:
        started = time.monotonic()
        status, body = inspect("operator", True)
        saturated_seconds = time.monotonic() - started
        require(status == 200, "protected inspection failed")
        capture = _inspection_record(body, sensitive_values)
        credits = count(object_record(capture["engine"])["available"])
        if credits == 8:
            break
        require(time.monotonic() < deadline, "upload credits did not settle")

    require(saturated_seconds < 2, "protected observation exceeded qualification bound")
    require(capture["readiness"] == "saturated", "expected saturated operator view")
    core = object_record(capture["core"])
    reserved_bytes = count(core["reserved_bytes"])
    data_slots = sum(item is not None for item in array(capture["connections"]))
    operator_slots = count(object_record(capture["operator"])["connections_max"])
    require((reserved_bytes, data_slots, operator_slots) == (800, 16, 2), "wrong saturation state")

    def uploads() -> dict[str, bytes]:
        return {path.name: path.read_bytes() for path in store.glob(".upload-*")}

    physical_before = uploads()
    require(len(physical_before) == 16, "missing private uploads")
    for role in (None, "reader", "writer"):
        require(inspect(role, True)[0] == 401, "operator listener did not challenge")
    require(inspect("writer", False)[0] == 404, "inspection exposed on data listener")
    status, body = inspect("operator", True)
    require(status == 200, "second protected inspection failed")

    # Compare full snapshots in memory. Keep private bytes and arbitrary fields out of errors.
    require(_inspection_record(body, sensitive_values)["core"] == core, "operator changed core")
    require(uploads() == physical_before, "operator changed private uploads")
    return {
        "case": "saturated_operator",
        "data_slots": data_slots,
        "credits_available": credits,
        "reserved_bytes": reserved_bytes,
        "operator_connections_max": operator_slots,
        "baseline_seconds": baseline_seconds,
        "saturated_seconds": saturated_seconds,
        "response_bound_seconds": 2,
        "pressure_source": "owned direct Unix data peers",
        "authoritative_state_unchanged": True,
    }


def save_observations(test_id: str, observations: list[dict[str, object]]) -> None:
    if output := os.environ.get("KUNA_ACCESS_RESULTS"):
        directory = Path(output)
        directory.mkdir(parents=True, exist_ok=True)
        record = {
            "test": test_id,
            "config_sha256": hashlib.sha256(CONFIG.read_bytes()).hexdigest(),
            "verifier_config_sha256": hashlib.sha256(VERIFIER_CONFIG.read_bytes()).hexdigest(),
            "proxy_sha256": hashlib.sha256(
                Path(os.environ["NGINX_BINARY"]).read_bytes()
            ).hexdigest(),
            "kuna_sha256": hashlib.sha256(binary_path().read_bytes()).hexdigest(),
            "observations": observations,
        }
        # Keep Class.method.json leaf names within portable tar's 100-byte name field.
        leaf = ".".join(test_id.split(".")[-2:])
        (directory / f"{leaf}.json").write_text(json.dumps(record, indent=2) + "\n")


@unittest.skipUnless(os.environ.get("NGINX_BINARY"), "explicit NGINX_BINARY required")
class ProtectedAccessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.resources = FixtureResources()
        self.addCleanup(self.resources.close)
        self.root = self.resources.directory(prefix="kuna-transport-", parent=Path("/tmp"))
        self.observations: list[dict[str, object]] = []
        self.addCleanup(save_observations, self.id(), self.observations)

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
        upstream_socket = (
            self.root / f"upstream-{len(list(self.root.glob('upstream-*.sock')))}.sock"
        )
        upstream = Upstream(mode, unix_socket=upstream_socket)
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
        request_headers = dict(headers or {})
        if role is not None:
            request_headers["Authorization"] = proxy.authorization(role)
        connection = proxy.connection(operator=operator)
        try:
            if method == "PROPFIND":
                request_headers.setdefault("Depth", "0")
            connection.request(method, path, body=body, headers=request_headers)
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

        role_cases = [
            ("GET", path, None, False, 401),
            ("PUT", path, "reader", False, 401),
            ("GET", path, "operator", False, 401),
            ("PUT", path, "operator", False, 401),
            ("MKCOL", "/rust-ci/v1/", "reader", False, 401),
            ("MKCOL", "/rust-ci/v1/", "writer", False, 405),
            ("PROPFIND", "/rust-ci/v1/", "reader", False, 207),
            ("GET", "/_inspect", "writer", False, 404),
            ("GET", "/_inspect", "operator", True, 200),
            ("GET", "/_inspect", "writer", True, 401),
            ("GET", path, "operator", True, 404),
        ]
        for method, route, role, operator_listener, expected_status in role_cases:
            with self.subTest(method=method, target=route, role=role, operator=operator_listener):
                status, _ = self.request(
                    proxy,
                    method,
                    route,
                    b"refused" if method == "PUT" else None,
                    role=role,
                    operator=operator_listener,
                )
                self.assertEqual(status, expected_status)
                self.observations.append(
                    {
                        "method": method,
                        "route": route,
                        "role": role,
                        "operator": operator_listener,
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

    def gated_proxy(
        self, stack: ExitStack, endpoint: Path, operator: Path | None = None
    ) -> DecisionGate:
        proxy = ProtectedNginx(Path(os.environ["NGINX_BINARY"]), endpoint, operator_socket=operator)
        self.resources.callback(proxy.stop)
        gate = DecisionGate(stack, self.root, proxy)
        gate.start()
        return gate

    def test_upload_completes_while_another_decision_is_held(self) -> None:
        with ExitStack() as stack:
            endpoint = self.root / "backend.sock"
            backend = listener(stack, endpoint)
            gate = self.gated_proxy(stack, endpoint)
            proxy = gate.proxy
            if proxy.process is None or proxy.verifier is None:
                self.fail("missing nginx process")
            self.assertNotEqual(proxy.process.pid, proxy.verifier.pid)
            first = stack.enter_context(bounded_connection(proxy.connection(), 5))
            prefix, suffix = b"initial bytes", b"the remaining bytes" * 1024
            first.putrequest("PUT", object_path("a" * 64))
            first.putheader("Authorization", proxy.authorization("writer"))
            first.putheader("Content-Length", str(len(prefix) + len(suffix)))
            first.endheaders(prefix)
            gate.release(gate.hold("PUT", "writer"))

            upstream = stack.enter_context(backend.accept()[0])
            upstream.settimeout(2)
            body = stack.enter_context(upstream.makefile("rb"))
            self.assertTrue(
                body.readline().startswith(b"PUT " + object_path("a" * 64).encode() + b" ")
            )
            headers = http.client.parse_headers(body)
            self.assertNotIn("Authorization", headers)
            self.assertEqual(headers.get("Content-Length"), str(len(prefix) + len(suffix)))
            self.assertEqual(body.read(len(prefix)), prefix)

            second = stack.enter_context(bounded_connection(proxy.connection(), 5))
            second.request(
                "PUT",
                object_path("b" * 64),
                b"second",
                {
                    "Authorization": proxy.authorization("writer"),
                    "X-Kuna-Method": "GET",
                    "X-Unrelated": "not-for-verification",
                },
            )
            held = gate.hold("PUT", "writer")
            # Negative control: stopping the forwarding owner must suppress the same progress
            # observation. Resume it without releasing the second authentication.
            gateway = proxy.process
            gateway.send_signal(signal.SIGSTOP)
            try:
                deadline = time.monotonic() + 1
                while time.monotonic() < deadline:
                    pid, state = os.waitpid(gateway.pid, os.WUNTRACED | os.WNOHANG)
                    if pid:
                        self.assertTrue(os.WIFSTOPPED(state))
                        break
                else:
                    self.fail("gateway did not stop for the control")
                first.send(suffix)
                self.assertFalse(readable(upstream, 0.05))
            finally:
                gateway.send_signal(signal.SIGCONT)

            self.assertTrue(readable(upstream, 1), "forwarding waited for another decision")
            self.assertEqual(body.read(len(suffix)), suffix)
            reply = b"HTTP/1.1 201 Created\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            upstream.sendall(reply)
            with first.getresponse() as response:
                self.assertEqual((response.status, response.read()), (201, b""))
            self.assertFalse(
                readable(backend), "second request reached the backend before approval"
            )
            self.assertFalse(readable(held), "second decision timed out, closed or received a body")
            self.assertFalse(readable(gate.server), "unexpected verifier retry")

            gate.release(held)
            peer = stack.enter_context(backend.accept()[0])
            peer.settimeout(2)
            stream = stack.enter_context(peer.makefile("rb"))
            self.assertTrue(
                stream.readline().startswith(b"PUT " + object_path("b" * 64).encode() + b" ")
            )
            self.assertNotIn("Authorization", http.client.parse_headers(stream))
            self.assertEqual(stream.read(6), b"second")
            peer.sendall(reply)
            with second.getresponse() as response:
                self.assertEqual((response.status, response.read()), (201, b""))
            self.observations.append(
                {"completed_before_release": True, "body_bytes": len(prefix) + len(suffix)}
            )

    def test_auth_capacity_disconnect_timeout_and_operator_reservation(self) -> None:
        daemon = self.daemon()
        if daemon.unix_socket is None:
            self.fail("missing data endpoint")
        with ExitStack() as stack:
            gate = self.gated_proxy(stack, daemon.unix_socket, daemon.operator_socket)
            proxy = gate.proxy
            path = object_path("c" * 64)
            requests: list[http.client.HTTPConnection] = []
            checks: list[socket.socket] = []
            for _ in range(4):
                client = stack.enter_context(bounded_connection(proxy.connection(), 5))
                client.request(
                    "GET", path, headers={"Authorization": proxy.authorization("reader")}
                )
                requests.append(client)
                checks.append(gate.hold("GET", "reader"))
            # bounded_connection also holds a duplicate for its watchdog. Close alone would
            # leave the transport alive and never exercise a disconnect.
            dropped = requests[0].sock
            if dropped is None:
                self.fail("missing client transport")
            dropped.shutdown(socket.SHUT_RDWR)
            requests[0].close()
            self.assertEqual(self.request(proxy, "GET", path)[0], 500)
            self.assertFalse(readable(gate.server), "overload issued another cache decision")
            self.assertFalse(readable(checks[0]), "client abort released an outstanding decision")

            started = time.monotonic()
            with bounded_connection(proxy.connection(operator=True), 2) as operator:
                operator.request(
                    "GET", "/_inspect", headers={"Authorization": proxy.authorization("operator")}
                )
                check = gate.hold("GET", "operator", operator=True)
                self.assertEqual(
                    self.request(proxy, "GET", "/_inspect", role="operator", operator=True)[0], 500
                )
                self.assertFalse(readable(gate.server), "overload issued another operator decision")
                gate.release(check)
                with operator.getresponse() as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(
                        _inspection_record(response.read(), proxy.sensitive_values())["readiness"],
                        "ready",
                    )
            elapsed = time.monotonic() - started
            self.assertLessEqual(elapsed, 2)

            # A completed decision releases its slot even while other checks remain outstanding.
            gate.release(checks[1])
            self.assertEqual(requests[1].getresponse().status, 404)
            replacement = stack.enter_context(bounded_connection(proxy.connection(), 5))
            replacement.request(
                "GET", path, headers={"Authorization": proxy.authorization("reader")}
            )
            denial = gate.hold("GET", "reader")
            denial.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            self.assertEqual(replacement.getresponse().status, 403)
            for client in requests[2:]:
                self.assertEqual(client.getresponse().status, 500)
            for pending in (checks[0], checks[2], checks[3]):
                self.assertEqual(pending.recv(1), b"")
            self.assertFalse(readable(gate.server))
            self.observations.append(
                {"operator_seconds": elapsed, "cache_slots": 4, "operator_slots": 1}
            )

    def test_verifier_loss_fails_closed_before_backend_access(self) -> None:
        with ExitStack() as stack:
            endpoint = self.root / "backend.sock"
            backend = listener(stack, endpoint)
            proxy = self.proxy(endpoint)
            if proxy.verifier is None:
                self.fail("missing verifier")
            for operator, path, realm in ((False, "/", "cache"), (True, "/_inspect", "operator")):
                with bounded_connection(proxy.connection(operator=operator), 5) as client:
                    client.request("GET", path)
                    with client.getresponse() as response:
                        self.assertEqual(response.status, 401)
                        self.assertEqual(
                            response.getheader("WWW-Authenticate"), f'Basic realm="Kuna {realm}"'
                        )
            self.assertEqual(
                self.request(
                    proxy,
                    "PUT",
                    object_path("a" * 64),
                    b"denied",
                    role="reader",
                    headers={"X-Kuna-Method": "GET"},
                )[0],
                401,
            )
            proxy.verifier.terminate()
            self.assertEqual(proxy.verifier.wait(timeout=5), 0)
            self.assertEqual(self.request(proxy, "GET", "/verify")[0], 404)
            self.assertEqual(self.request(proxy, "GET", "/")[0], 500)
            self.assertEqual(
                self.request(proxy, "GET", "/_inspect", operator=True, role="operator")[0], 500
            )
            self.assertFalse(readable(backend))

    def test_proxy_body_limit_with_independent_upstream_byte_count(self) -> None:
        body_bytes_max = 67108864
        accepted_upstream = self.upstream("echo")
        accepted_proxy = self.proxy(accepted_upstream.unix_socket)
        self.assertEqual(
            self.request(accepted_proxy, "PUT", object_path("a" * 64), b"x" * body_bytes_max),
            (200, b"ok"),
        )
        self.assertEqual(accepted_upstream.received_body_bytes, body_bytes_max)

        upstream = self.upstream("lost_reply")
        proxy = self.proxy(upstream.unix_socket)
        # One explicit 64-MiB-plus-one allocation challenges the configured boundary. The raw
        # observer counts incoming bytes without retaining a second copy of this payload.
        offered_bytes = body_bytes_max + 1
        status, _ = self.request(proxy, "PUT", object_path("a" * 64), b"x" * offered_bytes)
        self.assertEqual(status, 413)
        # A known over-limit Content-Length may be refused before opening the upstream.
        # Otherwise the independent observer must still see no more than the accepted bound.
        if not upstream.started.wait(1):
            self.assertEqual(upstream.attempts, 0)
        self.assertLessEqual(upstream.received_body_bytes, body_bytes_max)
        self.observations.append(
            {
                "case": "body_limit",
                "status": status,
                "offered_bytes": offered_bytes,
                "upstream_bytes": upstream.received_body_bytes,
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
            self.assertFalse(upstream.has_accept_encoding)
            expected_body_bytes = 3 if method == "PUT" else 0
            self.assertEqual(upstream.declared_body_bytes, expected_body_bytes)
            self.assertEqual(upstream.received_body_bytes, expected_body_bytes)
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
        elapsed_seconds = time.monotonic() - started
        self.assertLessEqual(elapsed_seconds, 5)
        self.observations.append({"case": "absent", "seconds": elapsed_seconds})

        upstream = self.upstream("stall_headers")
        proxy = self.proxy(upstream.unix_socket)
        started = time.monotonic()
        status, _ = self.request(proxy, "GET", object_path("c" * 64))
        elapsed_seconds = time.monotonic() - started
        self.assertEqual(status, 504)
        self.assertLess(elapsed_seconds, 4)
        self.assertTrue(upstream.cancelled.wait(1))
        self.observations.append(
            {"case": "stalled_headers", "seconds": elapsed_seconds, "status": status}
        )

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
        elapsed_seconds = time.monotonic() - started
        self.assertLess(elapsed_seconds, 4)
        self.assertTrue(upstream.cancelled.wait(1))
        self.observations.append(
            {
                "case": "stalled_response_body",
                "seconds": elapsed_seconds,
                "complete_delivery": False,
            }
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

        trace.interrupt_next_put = InterruptPut()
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
        elapsed_seconds = time.monotonic() - started
        self.assertEqual(status, 200)
        capture = _inspection_record(
            body, [str(daemon.root), "c" * 64, payload.decode(), *proxy.sensitive_values()]
        )
        self.assertEqual(count(capture["schema_version"]), 4)
        for target in ("/_inspect?slot=0", "/_inspect?slot=0&alias=1", "/%5finspect", "/_ready"):
            self.assertEqual(self.request(proxy, "GET", target)[0], 404)
        for target in ("/_inspect/0", "/_inspect?slot=-1", "/_inspect?slot=0&alias=1"):
            self.assertEqual(
                self.request(proxy, "GET", target, role="operator", operator=True)[0], 404
            )
        self.observations.append(
            {
                "case": "protected_inspection",
                "observation_seconds": elapsed_seconds,
                "capture_bytes": len(body),
            }
        )

        upstream = self.upstream("echo")
        proxy_with_raw_upstream = self.proxy(upstream.unix_socket)
        self.assertEqual(
            self.request(
                proxy_with_raw_upstream,
                "GET",
                path,
                headers={"Proxy-Authorization": proxy_with_raw_upstream.authorization("operator")},
            ),
            (200, b"ok"),
        )
        self.assertFalse(upstream.has_authorization)
        self.assertFalse(upstream.has_accept_encoding)

    def test_saturated_operator_authentication_and_healthy_reuse(self) -> None:
        daemon = self.daemon()
        proxy = self.proxy(daemon.unix_socket, daemon.operator_socket)
        self.assertNotEqual(proxy.upstream_socket, proxy.operator_socket)
        started = time.monotonic()
        status, body = self.request(proxy, "GET", "/_inspect", role="operator", operator=True)
        baseline_seconds = time.monotonic() - started
        self.assertEqual(status, 200)
        baseline = _inspection_record(body, proxy.sensitive_values())
        self.assertTrue(baseline["readiness"] == "ready", "expected ready operator view")

        data_peers: list[socket.socket] = []
        try:
            # The trusted local fixture fills backend slots directly so proxy inactivity timers
            # cannot release the pressure before the control request. Operator observations still
            # traverse the real TLS/authentication/Unix route at bcrypt cost 12.
            for index in range(16):
                peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                data_peers.append(peer)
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

            def inspect(role: str | None, operator: bool) -> tuple[int, bytes]:
                return self.request(proxy, "GET", "/_inspect", role=role, operator=operator)

            self.observations.append(
                observe_saturated_operator(
                    inspect, daemon.root, proxy.sensitive_values(), baseline_seconds
                )
            )
        finally:
            for peer in data_peers:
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
        for role, operator_listener, method, route, payload, expected_status in cases:
            with self.subTest(role=role, method=method, operator=operator_listener):
                connection = proxy.connection(operator=operator_listener)
                try:
                    connection.connect()
                    stream = connection.sock
                    if stream is None:
                        raise RuntimeError("fixture TLS connection did not open")
                    headers = (
                        f"{method} {route} HTTP/1.1\r\n"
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
        offered_bytes = 8 * 1024 * 1024
        client_statuses: list[int] = []
        client_errors: list[str] = []

        def upload() -> None:
            connection = proxy.connection()
            try:
                connection.request(
                    "PUT",
                    object_path("d" * 64),
                    b"x" * offered_bytes,
                    headers={"Authorization": proxy.authorization("writer")},
                )
                client_statuses.append(connection.getresponse().status)
            except (OSError, http.client.HTTPException) as error:
                client_errors.append(type(error).__name__)
            finally:
                connection.close()

        upload_thread = threading.Thread(target=upload)
        self.resources.callback(lambda: retire_thread(upload_thread, timeout_seconds=8))
        upload_thread.start()
        self.assertTrue(upstream.started.wait(3))
        self.assertTrue(
            upstream.cancelled.wait(4), "proxy write inactivity must close the Unix peer"
        )
        upload_thread.join(8)

        self.assertFalse(upload_thread.is_alive())
        self.assertIsNotNone(upstream.close_seconds)
        assert upstream.close_seconds is not None
        self.assertGreater(upstream.close_seconds, 1.5)
        self.assertLess(upstream.close_seconds, 4)
        self.assertLess(upstream.received_body_bytes, offered_bytes)
        self.assertEqual(upstream.attempts, 1)
        self.assertTrue(
            client_statuses or client_errors, "client must report its transport outcome"
        )
        self.assertTrue(all(status in (502, 504) for status in client_statuses))
        self.observations.append(
            {
                "case": "upstream_write_inactivity",
                "upstream_close_seconds": upstream.close_seconds,
                "upstream_read_bytes": upstream.received_body_bytes,
                "client_statuses": client_statuses,
                "client_errors": client_errors,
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

    # unittest reports success only after the case's registered cleanups have returned.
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
    expected = {f"{__name__}.ProtectedAccessTests.{case}" for case in TRANSPORT_CASES}
    if set(completed) != expected or len(completed) != len(expected):
        event(sys.stdout, "failed", "protected inventory mismatch")
        for label, cases in (
            ("missing", expected - set(completed)),
            ("unexpected", set(completed) - expected),
            ("duplicate", {case for case in completed if completed.count(case) > 1}),
        ):
            for case in sorted(cases):
                print(f"  {label}: {printable(case)}")
        return 1
    return 0 if result.wasSuccessful() and not result.skipped else 1


if __name__ == "__main__":
    raise SystemExit(main())
