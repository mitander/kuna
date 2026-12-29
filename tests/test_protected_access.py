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
from collections.abc import Callable, Generator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

from kuna_tooling.evidence_json import array, count, object_record, require
from kuna_tooling.http_wire import bounded_connection, request_with_deadline
from kuna_tooling.protected_access import CONFIG, VERIFIER_CONFIG, ProtectedNginx
from kuna_tooling.resources import FixtureResources, retire_thread
from kuna_tooling.server import Daemon, binary_path, object_path
from kuna_tooling.terminal import event, printable
from kuna_tooling.transport_peers import (
    DecisionGate,
    Mode,
    Upstream,
    forward_request,
    listener,
    readable,
)
from kuna_tooling.verify_evidence import TRANSPORT_CASES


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
) -> dict[str, float]:
    deadline = time.monotonic() + 2
    while True:
        started_at_seconds = time.monotonic()
        status, body = inspect("operator", True)
        saturated_seconds = time.monotonic() - started_at_seconds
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
        "data_slots": data_slots,
        "credits_available": credits,
        "reserved_bytes": reserved_bytes,
        "operator_connections_max": operator_slots,
        "baseline_seconds": baseline_seconds,
        "saturated_seconds": saturated_seconds,
        "response_bound_seconds": 2,
    }


def save_observations(test_id: str, measurements: dict[str, float]) -> None:
    if output := os.environ.get("KUNA_ACCESS_RESULTS"):
        directory = Path(output)
        directory.mkdir(parents=True, exist_ok=True)
        record: dict[str, object] = {
            "test": test_id,
            "config_sha256": hashlib.sha256(CONFIG.read_bytes()).hexdigest(),
            "verifier_config_sha256": hashlib.sha256(VERIFIER_CONFIG.read_bytes()).hexdigest(),
            "proxy_sha256": hashlib.sha256(
                Path(os.environ["NGINX_BINARY"]).read_bytes()
            ).hexdigest(),
            "kuna_sha256": hashlib.sha256(binary_path().read_bytes()).hexdigest(),
        }
        if measurements:
            record["measurements"] = measurements
        # Keep Class.method.json leaf names within portable tar's 100-byte name field.
        leaf = ".".join(test_id.split(".")[-2:])
        (directory / f"{leaf}.json").write_text(json.dumps(record, indent=2) + "\n")


def _request(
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
    if method == "PROPFIND":
        request_headers.setdefault("Depth", "0")
    with closing(proxy.connection(operator=operator)) as connection:
        connection.request(method, path, body, request_headers)
        with connection.getresponse() as response:
            return response.status, response.read()


def _writer_headers(proxy: ProtectedNginx, method: str, path: str) -> bytes:
    # Leave framing and the header terminator to each raw probe.
    return (
        f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
        f"Authorization: {proxy.authorization('writer')}\r\n"
    ).encode()


@unittest.skipUnless(os.environ.get("NGINX_BINARY"), "explicit NGINX_BINARY required")
class ProtectedAccessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.resources = FixtureResources()
        self.addCleanup(self.resources.close)
        self.root = self.resources.directory(prefix="kuna-transport-", parent=Path("/tmp"))
        self.upstream_count = 0
        self.measurements: dict[str, float] = {}
        self.addCleanup(save_observations, self.id(), self.measurements)

    def _daemon(self) -> Daemon:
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

    def _new_proxy(self, endpoint: Path | None, operator: Path | None = None) -> ProtectedNginx:
        if endpoint is None:
            raise RuntimeError("protected tests require a Unix upstream")
        proxy = ProtectedNginx(Path(os.environ["NGINX_BINARY"]), endpoint, operator_socket=operator)
        self.resources.callback(proxy.stop)
        return proxy

    def _protected_daemon(self) -> tuple[Daemon, ProtectedNginx]:
        daemon = self._daemon()
        proxy = self._new_proxy(daemon.unix_socket, daemon.operator_socket)
        proxy.start()
        return daemon, proxy

    def _raw_upstream(self, mode: Mode) -> tuple[Upstream, ProtectedNginx]:
        endpoint = self.root / f"upstream-{self.upstream_count}.sock"
        self.upstream_count += 1
        upstream = Upstream(self.resources, mode, unix_socket=endpoint)
        proxy = self._new_proxy(endpoint)
        proxy.start()
        return upstream, proxy

    def _wait_for_upload_cleanup(self, store: Path) -> None:
        deadline = time.monotonic() + 3
        while any(store.glob(".upload-*")):
            self.assertLess(time.monotonic(), deadline, "private uploads did not settle")
            time.sleep(0.01)

    def test_gateway_enforces_roles_and_preserves_complete_replacements(self) -> None:
        daemon, proxy = self._protected_daemon()
        path = object_path("a" * 64)
        for body in (b"first", b"replacement" * 16384):
            self.assertEqual(_request(proxy, "PUT", path, body)[0], 201)
            self.assertEqual(_request(proxy, "GET", path, role="reader"), (200, body))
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
        for method, route, role, operator, status_expected in role_cases:
            with self.subTest(method=method, target=route, role=role, operator=operator):
                payload = b"refused" if method == "PUT" else None
                status, _ = _request(proxy, method, route, payload, role=role, operator=operator)
                self.assertEqual(status, status_expected)

        for target in (
            "/%5finspect",
            "/rust-ci/v1/../_inspect",
            path + "?alias=1",
            path.replace("/a/", "/%61/", 1),
            "/rust-ci/v1//a",
            "/_ready",
        ):
            self.assertEqual(_request(proxy, "GET", target)[0], 404)
        wrong = {"Authorization": "Basic d3Jvbmc6d3Jvbmc="}
        self.assertEqual(_request(proxy, "GET", path, role=None, headers=wrong)[0], 401)
        self.assertEqual(_request(proxy, "PUT", "/rust-ci/v1/.sccache_check", b"probe")[0], 201)
        self.assertEqual(_request(proxy, "GET", "/rust-ci/v1/.sccache_check"), (200, b"probe"))

        # Unknown-length/chunked input is not silently buffered into a different cache contract.
        with proxy.connect() as peer, http.client.HTTPResponse(peer) as response:
            peer.sendall(
                _writer_headers(proxy, "PUT", path)
                + b"Transfer-Encoding: chunked\r\n\r\n3\r\nnew\r\n0\r\n\r\n"
            )
            response.begin()
            # Kuna may reject the framing before the proxy's upstream body write fails.
            self.assertIn(response.status, (400, 502))
        self.assertEqual(_request(proxy, "GET", path)[1], b"replacement" * 16384)
        self.assertEqual((daemon.root / ("a" * 64)).read_bytes()[48:], b"replacement" * 16384)
        self.assertNotEqual(_request(proxy, "GET", path, headers={"X-Large": "x" * 20000})[0], 200)

    def test_upload_completes_while_another_decision_is_held(self) -> None:
        with ExitStack() as stack:
            endpoint = self.root / "backend.sock"
            backend = listener(stack, endpoint)
            proxy = self._new_proxy(endpoint)
            gate = DecisionGate(stack, self.root, proxy)
            gate.start()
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

    def test_auth_keeps_cache_slots_on_disconnect_and_reserves_operator_slot(self) -> None:
        daemon = self._daemon()
        with ExitStack() as stack:
            proxy = self._new_proxy(daemon.unix_socket, daemon.operator_socket)
            gate = DecisionGate(stack, self.root, proxy)
            gate.start()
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
            self.assertEqual(_request(proxy, "GET", path)[0], 500)
            self.assertFalse(readable(gate.server), "overload issued another cache decision")
            self.assertFalse(readable(checks[0]), "client abort released an outstanding decision")

            started_at_seconds = time.monotonic()
            with bounded_connection(proxy.connection(operator=True), 2) as operator:
                operator.request(
                    "GET", "/_inspect", headers={"Authorization": proxy.authorization("operator")}
                )
                check = gate.hold("GET", "operator", operator=True)
                self.assertEqual(
                    _request(proxy, "GET", "/_inspect", role="operator", operator=True)[0], 500
                )
                self.assertFalse(readable(gate.server), "overload issued another operator decision")
                gate.release(check)
                with operator.getresponse() as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(
                        _inspection_record(response.read(), proxy.sensitive_values())["readiness"],
                        "ready",
                    )
            operator_seconds = time.monotonic() - started_at_seconds
            self.assertLessEqual(operator_seconds, 2)
            self.measurements["operator_seconds"] = operator_seconds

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

    def test_verifier_loss_fails_closed_before_backend_access(self) -> None:
        with ExitStack() as stack:
            endpoint = self.root / "backend.sock"
            backend = listener(stack, endpoint)
            proxy = self._new_proxy(endpoint)
            proxy.start()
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
            path = object_path("a" * 64)
            spoofed = {"X-Kuna-Method": "GET"}
            status, _ = _request(proxy, "PUT", path, b"denied", role="reader", headers=spoofed)
            self.assertEqual(status, 401)

            proxy.verifier.terminate()
            self.assertEqual(proxy.verifier.wait(timeout=5), 0)
            self.assertEqual(_request(proxy, "GET", "/verify")[0], 404)
            self.assertEqual(_request(proxy, "GET", "/")[0], 500)
            self.assertEqual(
                _request(proxy, "GET", "/_inspect", operator=True, role="operator")[0], 500
            )
            self.assertFalse(readable(backend))

    def test_proxy_limits_upload_bytes_reaching_upstream(self) -> None:
        body_bytes_max = 67108864
        accepted_upstream, accepted_proxy = self._raw_upstream("echo")
        self.assertEqual(
            _request(accepted_proxy, "PUT", object_path("a" * 64), b"x" * body_bytes_max),
            (200, b"ok"),
        )
        self.assertEqual(accepted_upstream.body_bytes_received, body_bytes_max)

        upstream, proxy = self._raw_upstream("lost_reply")
        # One explicit 64-MiB-plus-one allocation challenges the configured boundary. The raw
        # observer counts incoming bytes without retaining a second copy of this payload.
        offered_bytes = body_bytes_max + 1
        status, _ = _request(proxy, "PUT", object_path("a" * 64), b"x" * offered_bytes)
        self.assertEqual(status, 413)
        # A known over-limit Content-Length may be refused before opening the upstream.
        # Otherwise the independent observer must still see no more than the accepted bound.
        if not upstream.started.wait(1):
            self.assertEqual(upstream.attempts, 0)
        self.assertLessEqual(upstream.body_bytes_received, body_bytes_max)
        self.measurements["upstream_bytes"] = upstream.body_bytes_received

    def test_proxy_strips_credentials_and_never_retries_a_lost_reply(self) -> None:
        for method in ("GET", "PUT", "PROPFIND", "MKCOL"):
            upstream, proxy = self._raw_upstream("lost_reply")
            status, _ = _request(
                proxy, method, object_path("b" * 64), b"abc" if method == "PUT" else None
            )
            self.assertEqual(status, 502)
            self.assertTrue(upstream.started.wait(1))
            time.sleep(0.1)
            self.assertEqual(upstream.attempts, 1)
            self.assertFalse(upstream.has_authorization)
            self.assertFalse(upstream.has_accept_encoding)
            body_bytes_expected = 3 if method == "PUT" else 0
            self.assertEqual(upstream.body_bytes_declared, body_bytes_expected)
            self.assertEqual(upstream.body_bytes_received, body_bytes_expected)
            proxy.stop()
            upstream.close()

    def test_proxy_distinguishes_unavailable_stalled_and_truncated_upstreams(self) -> None:
        proxy = self._new_proxy(self.root / "absent.sock")
        proxy.start()
        started_at_seconds = time.monotonic()
        self.assertEqual(_request(proxy, "GET", object_path("c" * 64))[0], 502)
        elapsed_seconds = time.monotonic() - started_at_seconds
        self.assertLessEqual(elapsed_seconds, 5)
        self.measurements["absent_seconds"] = elapsed_seconds

        upstream, proxy = self._raw_upstream("stall_headers")
        started_at_seconds = time.monotonic()
        status, _ = _request(proxy, "GET", object_path("c" * 64))
        elapsed_seconds = time.monotonic() - started_at_seconds
        self.assertEqual(status, 504)
        self.assertLess(elapsed_seconds, 4)
        self.assertTrue(upstream.cancelled.wait(1))
        self.measurements["stalled_headers_seconds"] = elapsed_seconds

        upstream, proxy = self._raw_upstream("short_get")
        with self.assertRaises((http.client.IncompleteRead, http.client.RemoteDisconnected)):
            _request(proxy, "GET", object_path("c" * 64))

    def test_partial_downstream_upload_streams_and_cleans_up_without_traffic(self) -> None:
        daemon, proxy = self._protected_daemon()
        path = object_path("f" * 64)
        self.assertEqual(_request(proxy, "PUT", path, b"old complete value")[0], 201)

        with proxy.connect() as peer:
            peer.sendall(
                _writer_headers(proxy, "PUT", path) + b"Content-Length: 100000\r\n\r\npart"
            )
            deadline = time.monotonic() + 2
            while not list(daemon.root.glob(".upload-*")) and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(list(daemon.root.glob(".upload-*")), "body must stream before EOF")

        self._wait_for_upload_cleanup(daemon.root)
        self.assertEqual((daemon.root / ("f" * 64)).read_bytes()[48:], b"old complete value")
        self.assertEqual(_request(proxy, "GET", path), (200, b"old complete value"))

    def test_proxy_closes_responses_and_cancels_stalled_bodies(self) -> None:
        upstream, proxy = self._raw_upstream("echo")
        path = object_path("b" * 64)
        for _ in range(2):
            with proxy.connect() as peer, http.client.HTTPResponse(peer) as response:
                peer.sendall(_writer_headers(proxy, "GET", path) + b"\r\n")
                response.begin()
                self.assertTrue(response.will_close)
                self.assertEqual((response.status, response.read()), (200, b"ok"))
        self.assertEqual(upstream.attempts, 2)

        upstream, proxy = self._raw_upstream("cancel")
        started_at_seconds = time.monotonic()
        with self.assertRaises(http.client.IncompleteRead):
            _request(proxy, "GET", path)
        elapsed_seconds = time.monotonic() - started_at_seconds
        self.assertLess(elapsed_seconds, 4)
        self.assertTrue(upstream.cancelled.wait(1))
        self.measurements["stalled_response_body_seconds"] = elapsed_seconds

    def test_downstream_disconnect_closes_upstream(self) -> None:
        upstream, proxy = self._raw_upstream("cancel")
        with proxy.connect() as peer:
            peer.sendall(_writer_headers(proxy, "GET", object_path("d" * 64)) + b"\r\n")
            self.assertTrue(upstream.started.wait(3))
            self.assertIn(b"200", peer.recv(4096))
        started_at_seconds = time.monotonic()
        self.assertTrue(upstream.cancelled.wait(1), "downstream closure must propagate upstream")
        self.measurements["upstream_cancel_seconds"] = time.monotonic() - started_at_seconds

    def test_put_survives_reply_loss_but_not_upload_interruption(self) -> None:
        daemon = self._daemon()
        key = "e" * 64
        path = object_path(key)
        endpoint = self.root / "relay.sock"
        with ExitStack() as stack:
            server = listener(stack, endpoint)
            proxy = self._new_proxy(endpoint)
            proxy.start()

            # These requests fit in the socket buffers. Send first, run the relay on this
            # thread, then read the client response. Closing the gateway peer drops its reply.
            @contextmanager
            def relay(
                client: http.client.HTTPConnection, body: bytes | None, *, interrupt: bool = False
            ) -> Generator[tuple[socket.socket, socket.socket], None, None]:
                method = "GET" if body is None else "PUT"
                client.request(method, path, body, {"Authorization": proxy.authorization("writer")})
                with server.accept()[0] as gateway, socket.socket(socket.AF_UNIX) as backend:
                    gateway.settimeout(2)
                    backend.settimeout(2)
                    backend.connect(str(daemon.unix_socket))
                    forward_request(gateway, backend, path, body, interrupt=interrupt)
                    yield gateway, backend

            with closing(proxy.connection()) as client:
                with relay(client, b"incomplete" * 100, interrupt=True):
                    deadline = time.monotonic() + 1
                    while time.monotonic() < deadline:
                        uploads = [p.read_bytes()[48:] for p in daemon.root.glob(".upload-*")]
                        if uploads == [b"incomplete" * 50]:
                            break
                        time.sleep(0.01)
                    else:
                        self.fail("Kuna did not write the expected private prefix")
                with client.getresponse() as response:
                    self.assertEqual(response.status, 502)
            self.assertFalse(readable(server), "interrupted PUT retried")
            self._wait_for_upload_cleanup(daemon.root)
            self.assertFalse((daemon.root / key).exists())

            published = b"published despite lost reply"
            with closing(proxy.connection()) as client:
                with relay(client, published) as (_, backend):
                    with http.client.HTTPResponse(backend) as reply:
                        reply.begin()
                        self.assertEqual(reply.status, 201)
                with client.getresponse() as response:
                    self.assertEqual(response.status, 502)
            self.assertFalse(readable(server), "published PUT retried")
            self.assertEqual((daemon.root / key).read_bytes()[48:], published)

            with closing(proxy.connection()) as client:
                with relay(client, None) as (gateway, backend), backend.makefile("rb") as stream:
                    reply_bytes = stream.read(8193)
                    self.assertLessEqual(len(reply_bytes), 8192)
                    gateway.sendall(reply_bytes)
                with client.getresponse() as response:
                    self.assertEqual((response.status, response.read()), (200, published))
            self.assertFalse(readable(server), "unexpected gateway retry")

    def test_gateway_requires_tls_and_restricts_inspection_to_operators(self) -> None:
        daemon, proxy = self._protected_daemon()
        with closing(http.client.HTTPSConnection("127.0.0.1", proxy.port, timeout=5)) as untrusted:
            with self.assertRaises(ssl.SSLCertVerificationError):
                untrusted.request("GET", "/")
        with closing(http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=5)) as plaintext:
            plaintext.request("GET", "/")
            self.assertEqual(plaintext.getresponse().status, 400)

        path = object_path("c" * 64)
        payload = b"private fixture payload"
        self.assertEqual(_request(proxy, "PUT", path, payload)[0], 201)
        received = request_with_deadline(
            proxy.connection(), "GET", path, None, {"Authorization": proxy.authorization("reader")}
        )
        self.assertEqual(received, (200, len(payload), hashlib.sha256(payload).digest()))

        status, body = _request(proxy, "GET", "/_inspect?slot=0", role="operator", operator=True)
        self.assertEqual(status, 200)
        capture = _inspection_record(
            body, [str(daemon.root), "c" * 64, payload.decode(), *proxy.sensitive_values()]
        )
        self.assertEqual(count(capture["schema_version"]), 4)
        for target in ("/_inspect?slot=0", "/_inspect?slot=0&alias=1", "/%5finspect", "/_ready"):
            self.assertEqual(_request(proxy, "GET", target)[0], 404)
        for target in ("/_inspect/0", "/_inspect?slot=-1", "/_inspect?slot=0&alias=1"):
            self.assertEqual(_request(proxy, "GET", target, role="operator", operator=True)[0], 404)

        upstream, raw_proxy = self._raw_upstream("echo")
        headers = {"Proxy-Authorization": raw_proxy.authorization("operator")}
        self.assertEqual(_request(raw_proxy, "GET", path, headers=headers), (200, b"ok"))
        self.assertFalse(upstream.has_authorization)
        self.assertFalse(upstream.has_accept_encoding)

    def test_operator_access_remains_authenticated_during_data_saturation(self) -> None:
        daemon, proxy = self._protected_daemon()
        self.assertNotEqual(proxy.upstream_socket, proxy.operator_socket)
        started_at_seconds = time.monotonic()
        status, body = _request(proxy, "GET", "/_inspect", role="operator", operator=True)
        baseline_seconds = time.monotonic() - started_at_seconds
        self.assertEqual(status, 200)
        baseline = _inspection_record(body, proxy.sensitive_values())
        self.assertTrue(baseline["readiness"] == "ready", "expected ready operator view")

        data_peers: list[socket.socket] = []
        try:
            # The trusted local fixture fills backend slots directly so proxy inactivity timers
            # cannot release the pressure before the control request. Operator observations still
            # traverse the real TLS/authentication/Unix route at bcrypt cost 12.
            for index in range(16):
                peer = socket.socket(socket.AF_UNIX)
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
                return _request(proxy, "GET", "/_inspect", role=role, operator=operator)

            saturation = observe_saturated_operator(
                inspect, daemon.root, proxy.sensitive_values(), baseline_seconds
            )
            self.measurements.update(saturation)
        finally:
            for peer in data_peers:
                peer.close()

        self._wait_for_upload_cleanup(daemon.root)
        path = object_path("b" * 64)
        self.assertEqual(_request(proxy, "PUT", path, b"healthy")[0], 201)
        self.assertEqual(_request(proxy, "GET", path), (200, b"healthy"))
        self.assertEqual((daemon.root / ("b" * 64)).read_bytes()[48:], b"healthy")

    def test_listeners_close_connections_after_each_response(self) -> None:
        _, proxy = self._protected_daemon()
        path = object_path("e" * 64)
        cases = (
            ("writer", False, "PUT", path, b"complete value", 201),
            ("reader", False, "GET", path, b"", 200),
            ("reader", False, "PROPFIND", "/rust-ci/v1/e/e/e/", b"", 207),
            ("reader", False, "PUT", path, b"forbidden replacement", 401),
            (None, False, "GET", path, b"", 401),
            ("operator", True, "GET", "/_inspect", b"", 200),
        )
        for role, operator, method, route, payload, status_expected in cases:
            with (
                self.subTest(role=role, method=method, operator=operator),
                closing(proxy.connection(operator=operator)) as connection,
            ):
                connection.connect()
                peer = connection.sock
                if peer is None:
                    self.fail("fixture TLS connection did not open")
                headers = (
                    f"{method} {route} HTTP/1.1\r\nHost: localhost\r\n"
                    "Connection: keep-alive\r\nDepth: 0\r\n"
                    f"Content-Length: {len(payload)}\r\n"
                )
                if role is not None:
                    headers += f"Authorization: {proxy.authorization(role)}\r\n"
                peer.sendall(headers.encode() + b"\r\n" + payload)

                # getresponse() could close the socket before we observe nginx's actual EOF.
                with http.client.HTTPResponse(peer) as response:
                    response.begin()
                    self.assertEqual(response.status, status_expected)
                    self.assertEqual(response.getheader("Connection"), "close")
                    response.read()
                peer.settimeout(1)
                self.assertEqual(peer.recv(1), b"")

    def test_stalled_upstream_writes_close_without_consuming_the_full_body(self) -> None:
        upstream, proxy = self._raw_upstream("write_stall")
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
        retire_thread(upload_thread, timeout_seconds=8)

        if upstream.close_seconds is None:
            self.fail("missing Unix peer closure time")
        self.assertGreater(upstream.close_seconds, 1.5)
        self.assertLess(upstream.close_seconds, 4)
        self.assertLess(upstream.body_bytes_received, offered_bytes)
        self.assertEqual(upstream.attempts, 1)
        self.assertTrue(
            client_statuses or client_errors, "client must report its transport outcome"
        )
        self.assertTrue(all(status in (502, 504) for status in client_statuses))
        self.measurements["upstream_close_seconds"] = upstream.close_seconds
        self.measurements["upstream_read_bytes"] = upstream.body_bytes_received

    def test_rotation_rejects_previous_credentials_at_the_same_endpoints(self) -> None:
        _, proxy = self._protected_daemon()
        authorization_old = proxy.authorization("writer")
        self.assertEqual(_request(proxy, "GET", "/")[0], 405)
        ports = proxy.port, proxy.operator_port
        proxy.stop()

        replacement = self._new_proxy(proxy.upstream_socket, proxy.operator_socket)
        replacement.port, replacement.operator_port = ports
        replacement.start()

        self.assertEqual(_request(replacement, "GET", "/")[0], 405)
        previous = {"Authorization": authorization_old}
        self.assertEqual(_request(replacement, "GET", "/", role=None, headers=previous)[0], 401)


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
