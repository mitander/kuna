"""Check the Unix fault peers independently of nginx and Kuna."""

import errno
import io
import socket
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr
from pathlib import Path
from unittest.mock import patch

from kuna_tooling.resources import FixtureResources
from transport_backend_fixture import Upstream, forward_request
from verification_fixture import listener


class TransportBackendTests(unittest.TestCase):
    def test_interrupt_reaches_backend_as_partial_declared_body(self) -> None:
        client, gateway = socket.socketpair()
        with client, gateway:
            backend, receiver = socket.socketpair()
            with backend, receiver:
                for peer in (client, gateway, backend, receiver):
                    peer.settimeout(2)
                head = b"PUT /key HTTP/1.1\r\nHost: kuna\r\nContent-Length: 128\r\n\r\n"
                client.sendall(head + bytes(range(128)))
                forward_request(gateway, backend, "/key", bytes(range(128)), interrupt=True)
                backend.close()
                with receiver.makefile("rb") as stream:
                    self.assertEqual(stream.read(1024), head + bytes(range(64)))

    def test_credentials_fail_before_forwarding_without_echoing_the_value(self) -> None:
        for name in (b"Authorization", b"Proxy-Authorization"):
            client, gateway = socket.socketpair()
            with self.subTest(name=name), client, gateway:
                backend, receiver = socket.socketpair()
                with backend, receiver:
                    for peer in (client, gateway, backend, receiver):
                        peer.settimeout(2)
                    client.sendall(b"GET /key HTTP/1.1\r\n" + name + b": Basic sentinel\r\n\r\n")
                    with self.assertRaisesRegex(AssertionError, "^gateway forwarded credentials$"):
                        forward_request(gateway, backend, "/key", None)
                    backend.close()
                    self.assertEqual(receiver.recv(1), b"")

    def test_relay_bind_failure_closes_the_listener(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            endpoint = Path(directory) / "relay.sock"
            endpoint.write_bytes(b"owned conflict")
            server = socket.socket(socket.AF_UNIX)
            with (
                patch("verification_fixture.socket.socket", return_value=server),
                self.assertRaises(OSError) as conflict,
                ExitStack() as stack,
            ):
                listener(stack, endpoint)
            self.assertEqual(server.fileno(), -1)
            self.assertEqual(conflict.exception.errno, errno.EADDRINUSE)

    def test_raw_upstream_closes_listener_after_bind_or_thread_start_failure(self) -> None:
        for failure in ("bind", "thread"):
            with (
                self.subTest(failure=failure),
                tempfile.TemporaryDirectory(dir="/tmp") as directory,
            ):
                endpoint = Path(directory) / "upstream.sock"
                if failure == "bind":
                    endpoint.write_bytes(b"owned conflict")
                listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                with (
                    patch("transport_backend_fixture.socket.socket", return_value=listener),
                    patch(
                        "transport_backend_fixture.threading.Thread.start",
                        side_effect=RuntimeError("thread start failed"),
                    ),
                    redirect_stderr(io.StringIO()) as errors,
                    self.assertRaises((OSError, RuntimeError)),
                    FixtureResources() as resources,
                ):
                    Upstream(resources, "echo", unix_socket=endpoint)
                self.assertEqual("fixture cleanup" in errors.getvalue(), failure == "thread")
                self.assertEqual(listener.fileno(), -1)
