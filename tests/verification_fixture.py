"""Hold an auth subrequest at a private Unix relay. No changes to either nginx executable."""

import select
import socket
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

from kuna_tooling.protected_access import ProtectedNginx


def listener(stack: ExitStack, path: Path) -> socket.socket:
    server = stack.enter_context(socket.socket(socket.AF_UNIX))
    server.bind(str(path))
    server.listen(8)
    server.settimeout(5)
    return server


def readable(peer: socket.socket, timeout: float = 0) -> bool:
    return bool(select.select([peer], [], [], timeout)[0])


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
