"""Control the gateway's Unix peers without changing either nginx process.

DecisionGate holds a verifier request until the test releases it. Upstream serves the data
socket on its own thread. Never log request bytes or credentials from either peer.
"""

import select
import socket
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from typing import Literal

from kuna_tooling.protected_access import ProtectedNginx
from kuna_tooling.resources import FixtureResources, retire_thread

Mode = Literal["stall_headers", "lost_reply", "short_get", "cancel", "echo", "write_stall"]


def listener(stack: ExitStack, path: Path) -> socket.socket:
    server = stack.enter_context(socket.socket(socket.AF_UNIX))
    server.bind(str(path))
    server.listen(8)
    server.settimeout(5)
    return server


def readable(peer: socket.socket, timeout_seconds: float = 0) -> bool:
    return bool(select.select([peer], [], [], timeout_seconds)[0])


class DecisionGate:
    """Accept only the expected auth metadata and relay decisions on explicit release."""

    def __init__(self, stack: ExitStack, root: Path, proxy: ProtectedNginx) -> None:
        self.stack = stack
        self.proxy = proxy
        self.path = root / "gate.sock"
        self.server = listener(stack, self.path)
        self.pending: dict[socket.socket, bytes] = {}

    def endpoint(self) -> Path:
        if self.proxy.directory is None:
            raise RuntimeError("no verifier prefix")
        return self.proxy.directory / "verifier/check.sock"

    def start(self) -> None:
        ready: Future[None] | None = None

        def challenge() -> None:
            self.release(self.hold("GET", None))

        def route(config: str) -> str:
            nonlocal ready
            address = f"unix:{self.endpoint()}"
            if config.count(address) != 2:
                raise RuntimeError("expected both auth upstreams")

            # Don't spend the relay's accept timeout generating keys or starting the verifier.
            ready = startup.submit(challenge)
            return config.replace(address, f"unix:{self.path}")

        with ThreadPoolExecutor(1) as startup:
            self.proxy.start(configure_gateway=route)
            if ready is None:
                raise RuntimeError("gateway did not configure the decision relay")
            ready.result()

    def hold(self, method: str, role: str | None, *, operator: bool = False) -> socket.socket:
        peer = self.stack.enter_context(self.server.accept()[0])
        peer.settimeout(3)
        wire = b""
        while b"\r\n\r\n" not in wire:
            chunk = peer.recv(8192)
            if not chunk or len(wire) + len(chunk) > 8192:
                raise AssertionError("incomplete or oversized verifier request")
            wire += chunk
        head, _, body = wire.partition(b"\r\n\r\n")
        first, *headers = head.split(b"\r\n")
        expected = {
            b"connection: close",
            b"host: operator_checks" if operator else b"host: cache_checks",
        }
        if not operator:
            expected.add(b"x-kuna-method: " + method.encode())
        if role is not None:
            expected.add(b"authorization: " + self.proxy.authorization(role).encode())
        actual: list[bytes] = []
        for header in headers:
            name, sep, value = header.partition(b":")
            actual.append(name.lower() + sep + value)
        route = b"/operator" if operator else b"/cache"
        # Never put headers, credentials or body bytes in an assertion message.
        if (
            first != b"GET " + route + b" HTTP/1.1"
            or body
            or len(actual) != len(expected)
            or set(actual) != expected
            or readable(peer)
        ):
            raise AssertionError("unexpected verifier route, headers, framing or payload")
        self.pending[peer] = wire
        return peer

    def release(self, peer: socket.socket) -> None:
        with socket.socket(socket.AF_UNIX) as verifier:
            verifier.settimeout(2)
            verifier.connect(str(self.endpoint()))
            verifier.sendall(self.pending.pop(peer))
            while data := verifier.recv(8192):
                peer.sendall(data)
        peer.close()


def forward_request(
    gateway: socket.socket,
    backend: socket.socket,
    path: str,
    body: bytes | None,
    *,
    interrupt: bool = False,
) -> None:
    """Forward one small fixture request verbatim, optionally cutting the PUT body in half."""
    method = "GET" if body is None else "PUT"
    expected = body or b""
    wire = b""
    while True:
        part = gateway.recv(8192)
        if not part or len(wire) + len(part) > 8192:
            raise AssertionError("incomplete or oversized gateway request")
        wire += part
        head, separator, received = wire.partition(b"\r\n\r\n")
        if separator and len(received) >= len(expected):
            break

    first, *headers = head.split(b"\r\n")
    if first != f"{method} {path} HTTP/1.1".encode() or received != expected:
        raise AssertionError("unexpected gateway request or body")
    lengths: list[bytes] = []
    for header in headers:
        name, _, value = header.partition(b":")
        name = name.strip().lower()
        if name in (b"authorization", b"proxy-authorization"):
            raise AssertionError("gateway forwarded credentials")
        if name == b"transfer-encoding":
            raise AssertionError("unexpected transfer encoding")
        if name == b"content-length":
            lengths.append(value.strip())
    lengths_expected = [] if body is None else [str(len(body)).encode()]
    if lengths != lengths_expected:
        raise AssertionError("unexpected gateway content length")

    if interrupt:
        if len(received) < 2:
            raise ValueError("interruption needs a nonempty prefix and suffix")
        received = received[: len(received) // 2]
    backend.sendall(head + separator + received)


class Upstream:
    """Record bounded framing facts and join the sole serving thread before releasing storage."""

    def __init__(self, resources: FixtureResources, mode: Mode, *, unix_socket: Path) -> None:
        self.mode = mode
        self.stop = threading.Event()
        self.started = threading.Event()
        self.cancelled = threading.Event()
        self.attempts = 0
        self.has_authorization = False
        self.has_accept_encoding = False
        self.body_bytes_declared = 0
        self.body_bytes_received = 0
        self.close_seconds: float | None = None
        self.error: BaseException | None = None
        self.thread = threading.Thread(target=self._serve)
        self.listener = socket.socket(socket.AF_UNIX)
        try:
            self.listener.bind(str(unix_socket))
            self.listener.listen()
            self.listener.settimeout(0.1)
            resources.callback(self.close)
        except BaseException:
            self.listener.close()
            raise

        # An interrupted start still owes a join. An unconfirmed join retains the root.
        self.thread.start()

    def _serve(self) -> None:
        try:
            while not self.stop.is_set():
                try:
                    peer, _ = self.listener.accept()
                except TimeoutError:
                    continue
                with peer:
                    peer.settimeout(4)
                    self.attempts += 1

                    request_prefix = b""
                    while b"\r\n\r\n" not in request_prefix and len(request_prefix) < 16384:
                        part = peer.recv(4096)
                        if not part:
                            break
                        request_prefix += part

                    request_head, _, body_prefix = request_prefix.partition(b"\r\n\r\n")
                    for line in request_head.split(b"\r\n")[1:]:
                        name, _, value = line.lower().partition(b":")
                        if name in (b"authorization", b"proxy-authorization"):
                            self.has_authorization = True
                        elif name == b"accept-encoding":
                            self.has_accept_encoding = True
                        elif name == b"content-length":
                            self.body_bytes_declared = int(value)
                    self.body_bytes_received = len(body_prefix)

                    if self.mode == "write_stall":
                        self._observe_write_stall(peer)
                        continue
                    while self.body_bytes_received < self.body_bytes_declared:
                        part = peer.recv(
                            min(65536, self.body_bytes_declared - self.body_bytes_received)
                        )
                        if not part:
                            break
                        self.body_bytes_received += len(part)
                    self.started.set()

                    if self.mode == "lost_reply":
                        continue
                    if self.mode == "short_get":
                        peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nprefix")
                        continue
                    if self.mode == "echo":
                        peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                        continue
                    if self.mode == "cancel":
                        peer.sendall(
                            b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n" + b"a" * 8192
                        )

                    deadline = time.monotonic() + 3
                    peer.settimeout(0.1)
                    while not self.stop.is_set() and time.monotonic() < deadline:
                        try:
                            if not peer.recv(1):
                                self.cancelled.set()
                                break
                        except TimeoutError:
                            continue
                        except ConnectionResetError:
                            self.cancelled.set()
                            break
        except BaseException as error:
            self.error = error

    def _observe_write_stall(self, peer: socket.socket) -> None:
        # Do not drain queued body bytes: doing so would let the proxy keep writing
        # and renew its timeout. Poll closure independently of readable body data.
        flags = select.POLLHUP | select.POLLERR | getattr(select, "POLLRDHUP", 0)
        observer = select.poll()
        observer.register(peer, flags)
        started_at_seconds = time.monotonic()
        self.started.set()
        # Darwin can miss the wakeup when a Unix peer closes with unread data. A fresh poll
        # observes POLLHUP. Keep the same deadline and require the actual kernel flag.
        while (remaining_seconds := 4 - (time.monotonic() - started_at_seconds)) > 0:
            wait_ms = max(1, int(remaining_seconds * 1000))
            if not hasattr(select, "POLLRDHUP"):
                wait_ms = min(wait_ms, 50)
            if any(event & flags for _, event in observer.poll(wait_ms)):
                self.close_seconds = time.monotonic() - started_at_seconds
                self.cancelled.set()
                return

    def close(self) -> None:
        self.stop.set()
        try:
            retire_thread(self.thread, timeout_seconds=5)
        finally:
            self.listener.close()
        if self.error is not None:
            raise RuntimeError("transport upstream observer failed") from self.error
