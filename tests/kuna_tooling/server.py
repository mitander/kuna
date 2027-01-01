"""Own a loopback Kuna process and wire requests against caller-owned storage."""

import http.client
import json
import os
import signal
import socket
import subprocess
import tempfile
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, TypedDict, TypeGuard

from kuna_tooling.resources import FixtureResources

_DISK_BYTES_MAX_DEFAULT = 1024 * 1024 * 1024


class CoreSnapshot(TypedDict):
    reserved_bytes: int
    stored_bytes: int
    disk_bytes_max: int


def _is_core_snapshot(value: object) -> TypeGuard[CoreSnapshot]:
    return isinstance(value, dict) and all(
        field in value and isinstance(value[field], int) and not isinstance(value[field], bool)
        for field in ("reserved_bytes", "stored_bytes", "disk_bytes_max")
    )


class _CoreInspection(TypedDict):
    core: object


def _is_core_inspection(value: object) -> TypeGuard[_CoreInspection]:
    return isinstance(value, dict) and "core" in value


class _Inspection(TypedDict):
    core: CoreSnapshot
    process_id: object


def binary_path() -> Path:
    if explicit := os.environ.get("KUNA_BINARY"):
        return Path(explicit).resolve()

    repository_root = Path(__file__).resolve().parents[2]
    binary_path_record = repository_root / ".build/binary-path"
    if not binary_path_record.is_file():
        raise RuntimeError("run cargo xtask ci first, or supply --binary /absolute/path/to/kuna")
    executable_path = Path(binary_path_record.read_text().strip())
    return (repository_root / executable_path).resolve()


def object_path(key: str) -> str:
    return f"/rust-ci/v1/{key[0]}/{key[1]}/{key[2]}/{key}"


def unused_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


class UnixHTTPConnection(http.client.HTTPConnection):
    """HTTP framing over one caller-selected Unix socket, with no TCP fallback."""

    def __init__(self, path: Path) -> None:
        super().__init__("localhost", timeout=15)
        self.path = path

    def connect(self) -> None:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            connection.settimeout(15)
            connection.connect(str(self.path))
        except BaseException:
            connection.close()
            raise
        self.sock = connection


class Daemon:
    """Caller-owned process fixture. Call stop even when start raises.

    Pass disk_bytes_max=None to exercise the binary's default instead of the fixture's byte limit.
    """

    def __init__(
        self,
        root: Path,
        disk_bytes_max: int | None = _DISK_BYTES_MAX_DEFAULT,
        *,
        entries_max: int | None = None,
        startup_attempts: int = 100,
        unix_socket: Path | None = None,
        operator_socket: Path | None = None,
    ) -> None:
        self.root = root
        self.disk_bytes_max = disk_bytes_max
        self.entries_max = entries_max
        self.startup_attempts = startup_attempts
        self.unix_socket = unix_socket
        self.operator_socket = operator_socket
        self._socket_identities: dict[Path, tuple[int, int]] = {}

        self.port = unused_port()
        self.process: subprocess.Popen[bytes] | None = None
        self._stop_signal: signal.Signals | None = None
        self.log: BinaryIO | None = None

    def start(self) -> None:
        """Require a valid owned inspection, not a guarantee of subsequent request success."""
        for endpoint in (self.unix_socket, self.operator_socket):
            if endpoint is not None and (endpoint.exists() or endpoint.is_symlink()):
                raise RuntimeError("fixture Unix endpoint must be unused")
        self.log = tempfile.TemporaryFile()

        listen_arguments = (
            ["--unix-socket", str(self.unix_socket)]
            if self.unix_socket is not None
            else [str(self.port)]
        )
        arguments = [str(binary_path()), str(self.root), *listen_arguments]
        if self.disk_bytes_max is not None:
            arguments.append(str(self.disk_bytes_max))
        if self.operator_socket is not None:
            arguments.extend(("--operator-socket", str(self.operator_socket)))
        if self.entries_max is not None:
            arguments.extend(("--entries-max", str(self.entries_max)))

        self.process = subprocess.Popen(arguments, stdout=self.log, stderr=subprocess.STDOUT)

        for _ in range(self.startup_attempts):
            if self.process.poll() is not None:
                self.log.seek(0)
                raise RuntimeError(self.log.read().decode(errors="replace"))

            try:
                inspection = self._inspection()
                process_id = inspection["process_id"]
                if type(process_id) is not int or process_id != self.process.pid:
                    raise RuntimeError("inspection does not identify the owned Kuna process")

                for endpoint in (self.unix_socket, self.operator_socket):
                    if endpoint is not None:
                        metadata = endpoint.stat()
                        self._socket_identities[endpoint] = metadata.st_dev, metadata.st_ino
                return
            except OSError:
                time.sleep(0.01)
        raise RuntimeError("Kuna did not listen")

    def stop(self, *, crash: bool = False, remove_socket: bool = False) -> None:
        """Reap before closing the log. A wait failure retains process and log for caller retry.

        remove_socket retires only this fixture's successfully bound endpoint, after process reaping.
        Production does not do this automatically. A replacement path is never removed.
        """
        failure = None
        if self.process is not None:
            # Popen polls again before signaling. An already observed exit, even by the
            # requested signal, isn't our stop. Keep the original intent across a failed wait.
            if self.process.poll() is None:
                requested = signal.SIGKILL if crash else self._stop_signal or signal.SIGTERM
                if requested == signal.SIGKILL:
                    self.process.kill()
                else:
                    self.process.terminate()
                if self.process.returncode is None:
                    self._stop_signal = requested

            status = self.process.wait(timeout=10)
            if self._stop_signal is None:
                failure = f"Kuna exited before fixture stop: {status}"
            elif status != -self._stop_signal:
                failure = f"Kuna exited with {status}, expected {self._stop_signal.name}"
            self.process = None
            self._stop_signal = None

        if self.log is not None:
            self.log.close()
            self.log = None

        if remove_socket:
            for endpoint, identity in list(self._socket_identities.items()):
                metadata = endpoint.lstat()
                if (metadata.st_dev, metadata.st_ino) != identity:
                    raise RuntimeError("fixture Unix endpoint was replaced")
                endpoint.unlink()
                del self._socket_identities[endpoint]

        if failure is not None:
            raise RuntimeError(failure)

    def request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes]:
        connection = (
            UnixHTTPConnection(self.unix_socket)
            if self.unix_socket is not None
            else http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        )
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def request_raw(self, request: bytes) -> tuple[int, bytes]:
        connection = (
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            if self.unix_socket is not None
            else socket.create_connection(("127.0.0.1", self.port), timeout=5)
        )
        with connection:
            if self.unix_socket is not None:
                connection.settimeout(5)
                connection.connect(str(self.unix_socket))
            connection.sendall(request)
            response = http.client.HTTPResponse(connection)
            try:
                response.begin()
                return response.status, response.read()
            finally:
                response.close()

    def settled_inspection(self, headers: dict[str, str] | None = None) -> bytes:
        # Receiving the HTTP response body does not settle the read's asynchronous descriptor close.
        settlement_deadline = time.monotonic() + 2
        while True:
            status, response_body = self.request("GET", "/_inspect", headers=headers)
            if status != 200:
                raise RuntimeError(f"inspection returned {status}")
            inspection = json.loads(response_body)
            if inspection["core"]["transfers_truncated"] is not False:
                raise RuntimeError("inspection transfers truncated")
            if (
                all(operation is None for operation in inspection["engine"]["operations"])
                and inspection["close_debt"] == 0
                and all(reader is None for reader in inspection["core"]["readers"])
            ):
                return response_body
            if time.monotonic() >= settlement_deadline:
                raise RuntimeError(f"server did not settle: {response_body.decode()}")
            time.sleep(0.01)

    @contextmanager
    def expect_unchanged_core(self) -> Generator[None, None, None]:
        """Settle prior reads, then compare the entire Core page without waiting after the action."""
        before = json.loads(self.settled_inspection())["core"]
        yield
        after = self.snapshot()
        if after != before:
            raise AssertionError(f"Core changed: {before!r} != {after!r}")

    def snapshot(self) -> CoreSnapshot:
        return self._inspection()["core"]

    def _inspection(self) -> _Inspection:
        status, response_body = self.request("GET", "/_inspect")
        if status != 200:
            raise RuntimeError(f"inspection returned {status}")

        inspection_record: object = json.loads(response_body)
        if not _is_core_inspection(inspection_record):
            raise RuntimeError("inspection is missing its core snapshot")

        core_snapshot: object = inspection_record["core"]
        if not _is_core_snapshot(core_snapshot):
            raise RuntimeError("inspection core has invalid byte counters")
        return {"core": core_snapshot, "process_id": inspection_record.get("process_id")}


def start_daemon(
    resources: FixtureResources,
    root: Path,
    *,
    disk_bytes_max: int = _DISK_BYTES_MAX_DEFAULT,
    entries_max: int | None = None,
) -> Daemon:
    """Keep this daemon registered even if startup fails after spawning the child."""
    daemon = Daemon(root, disk_bytes_max=disk_bytes_max, entries_max=entries_max)
    resources.callback(daemon.stop)
    daemon.start()
    return daemon
