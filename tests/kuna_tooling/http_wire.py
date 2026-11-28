"""Observe complete streamed HTTP responses and bound whole requests on owned loopback sockets."""

import hashlib
import http.client
import os
import socket
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from typing import NamedTuple

READ_CHUNK_BYTES = 64 * 1024


class ResponseObservation(NamedTuple):
    status: int
    body_bytes: int
    body_sha256: bytes


def request_connection(
    connection: http.client.HTTPConnection,
    method: str,
    path: str,
    body: bytes | None,
    headers: dict[str, str] | None = None,
) -> ResponseObservation:
    """Consume and close one connection, hashing a streamed response without retaining its body."""
    try:
        connection.request(method, path, body, headers or {})
        response = connection.getresponse()

        response_body_bytes = 0
        response_body_digest = hashlib.sha256()
        while body_chunk := response.read(READ_CHUNK_BYTES):
            response_body_bytes += len(body_chunk)
            response_body_digest.update(body_chunk)
        if response.length not in (None, 0):
            raise http.client.IncompleteRead(b"", response.length)
        return ResponseObservation(
            response.status, response_body_bytes, response_body_digest.digest()
        )
    finally:
        connection.close()


def request_with_deadline(
    connection: http.client.HTTPConnection,
    method: str,
    path: str,
    body: bytes | None,
    headers: dict[str, str] | None = None,
    *,
    timeout_seconds: float = 5,
) -> ResponseObservation:
    """Bound a numeric-loopback HTTP(S) request, including slow headers and trickled bodies.

    TCP connection and TLS handshake each get at most half the remaining budget. Once connected,
    an owned duplicate can shut down the transport even after HTTPResponse takes over the socket.
    The watchdog retires before its descriptor closes. This cancels client waiting, not server I/O.
    """
    with bounded_connection(connection, timeout_seconds):
        return request_connection(connection, method, path, body, headers)


@contextmanager
def bounded_connection(
    connection: http.client.HTTPConnection, timeout_seconds: float
) -> Generator[http.client.HTTPConnection, None, None]:
    """Retain the deadline across split header, prefix and body observations."""
    if connection.host != "127.0.0.1" or timeout_seconds <= 0:
        raise ValueError("deadline requests require numeric loopback and a positive budget")

    deadline_at_seconds = time.monotonic() + timeout_seconds
    connection.timeout = timeout_seconds / 2
    try:
        connection.connect()
        if connection.sock is None:
            raise RuntimeError("deadline request did not acquire its transport")
        remaining_seconds = deadline_at_seconds - time.monotonic()
        if remaining_seconds <= 0:
            raise TimeoutError("absolute request deadline expired during connection")
        connection.sock.settimeout(remaining_seconds)

        with socket.socket(fileno=os.dup(connection.sock.fileno())) as shutdown_socket:
            watchdog_fired = threading.Event()

            def expire() -> None:
                watchdog_fired.set()
                try:
                    shutdown_socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    # A peer may already have closed. The request still owns closure and the error.
                    pass

            watchdog = threading.Timer(remaining_seconds, expire)
            watchdog.start()
            try:
                yield connection
            except (OSError, http.client.HTTPException) as error:
                if watchdog_fired.is_set():
                    raise TimeoutError("absolute request deadline expired") from error
                raise
            else:
                # Watchdog delivery can race this sample. It doesn't date a successful response.
                if time.monotonic() >= deadline_at_seconds:
                    raise TimeoutError("absolute request deadline expired")
            finally:
                watchdog.cancel()
                watchdog.join()
    finally:
        connection.close()
