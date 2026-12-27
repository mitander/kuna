"""Unix peers for protected transport tests. Never log request bytes or credentials."""

import select
import socket
import threading
import time
from pathlib import Path
from typing import Literal

from kuna_tooling.resources import retire_thread

Mode = Literal["stall_headers", "lost_reply", "short_get", "cancel", "echo", "write_stall"]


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
    expected_lengths = [] if body is None else [str(len(body)).encode()]
    if lengths != expected_lengths:
        raise AssertionError("unexpected gateway content length")

    if interrupt:
        if len(received) < 2:
            raise ValueError("interruption needs a nonempty prefix and suffix")
        received = received[: len(received) // 2]
    backend.sendall(head + separator + received)


class Upstream:
    """Record bounded framing facts and join the sole serving thread before releasing storage."""

    def __init__(self, mode: Mode, *, unix_socket: Path) -> None:
        self.mode = mode
        self.unix_socket = unix_socket
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.stop = threading.Event()
        self.started = threading.Event()
        self.cancelled = threading.Event()
        self.attempts = 0
        self.has_authorization = False
        self.has_accept_encoding = False
        self.declared_body_bytes = 0
        self.received_body_bytes = 0
        self.close_seconds: float | None = None
        self.error: BaseException | None = None
        self.thread = threading.Thread(target=self.serve)
        self._start_issued = False
        try:
            self.listener.bind(str(unix_socket))
            self.listener.listen()
            self.listener.settimeout(0.1)
        except BaseException:
            self.listener.close()
            raise

    def start(self) -> None:
        """Issue serving only after the caller owns close, including an interrupted start."""
        if self._start_issued:
            raise RuntimeError("upstream serving start is already owned")
        self._start_issued = True
        self.thread.start()

    def serve(self) -> None:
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

                    request_head, _, initial_body = request_prefix.partition(b"\r\n\r\n")
                    lower_head = request_head.lower()
                    self.has_authorization |= any(
                        header in lower_head
                        for header in (b"\r\nauthorization:", b"\r\nproxy-authorization:")
                    )
                    self.has_accept_encoding |= b"\r\naccept-encoding:" in lower_head
                    for line in request_head.split(b"\r\n")[1:]:
                        name, _, value = line.partition(b":")
                        if name.lower() == b"content-length":
                            self.declared_body_bytes = int(value)
                    self.received_body_bytes = len(initial_body)

                    if self.mode == "write_stall":
                        self._observe_write_stall(peer)
                        continue
                    while self.received_body_bytes < self.declared_body_bytes:
                        part = peer.recv(
                            min(65536, self.declared_body_bytes - self.received_body_bytes)
                        )
                        if not part:
                            break
                        self.received_body_bytes += len(part)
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
        started = time.monotonic()
        self.started.set()
        # Darwin can miss the wakeup when a Unix peer closes with unread data. A fresh poll
        # observes POLLHUP. Keep the same deadline and require the actual kernel flag.
        while (remaining := 4 - (time.monotonic() - started)) > 0:
            wait_ms = max(1, int(remaining * 1000))
            if not hasattr(select, "POLLRDHUP"):
                wait_ms = min(wait_ms, 50)
            if any(event & flags for _, event in observer.poll(wait_ms)):
                self.close_seconds = time.monotonic() - started
                self.cancelled.set()
                return

    def close(self) -> None:
        self.stop.set()
        try:
            if self._start_issued:
                retire_thread(self.thread, timeout_seconds=5)
        finally:
            self.listener.close()
        if self.error is not None:
            raise RuntimeError("transport upstream observer failed") from self.error
