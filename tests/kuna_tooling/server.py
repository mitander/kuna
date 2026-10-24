"""Own a loopback Kuna process and wire requests against caller-owned storage."""

import http.client
import json
import os
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from typing import BinaryIO, Protocol, TypedDict, TypeGuard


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


class Backend(Protocol):
    """Process lifecycle shared by the Kuna and comparison fixtures."""

    root: Path
    process: subprocess.Popen[bytes] | None

    def start(self) -> None: ...

    def stop(self, *, crash: bool = False) -> None: ...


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


class Daemon:
    """Caller-owned process fixture. Call stop even when start raises."""

    def __init__(
        self,
        root: Path,
        disk_bytes_max: int = 1024 * 1024 * 1024,
        *,
        entries_max: int | None = None,
        startup_attempts: int = 100,
    ) -> None:
        self.root = root
        self.disk_bytes_max = disk_bytes_max
        self.entries_max = entries_max
        self.startup_attempts = startup_attempts

        self.port = unused_port()
        self.process: subprocess.Popen[bytes] | None = None
        self.log: BinaryIO | None = None

    def start(self) -> None:
        self.log = tempfile.TemporaryFile()

        arguments = [str(binary_path()), str(self.root), str(self.port), str(self.disk_bytes_max)]
        if self.entries_max is not None:
            arguments.extend(("--entries-max", str(self.entries_max)))

        self.process = subprocess.Popen(arguments, stdout=self.log, stderr=subprocess.STDOUT)

        for _ in range(self.startup_attempts):
            if self.process.poll() is not None:
                self.log.seek(0)
                raise RuntimeError(self.log.read().decode(errors="replace"))

            try:
                self.request("GET", "/_inspect")
                return
            except OSError:
                time.sleep(0.01)
        raise RuntimeError("Kuna did not listen")

    def stop(self, *, crash: bool = False) -> None:
        """Reap before closing the log. A wait failure retains process and log for caller retry."""
        if self.process is not None:
            if crash:
                self.process.kill()
            else:
                self.process.terminate()

            self.process.wait(timeout=10)
            self.process = None

        if self.log is not None:
            self.log.close()
            self.log = None

    def request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def request_raw(self, request: bytes) -> tuple[int, bytes]:
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as connection:
            connection.sendall(request)
            response = http.client.HTTPResponse(connection)
            try:
                response.begin()
                return response.status, response.read()
            finally:
                response.close()

    def snapshot(self) -> CoreSnapshot:
        status, body = self.request("GET", "/_inspect")
        if status != 200:
            raise RuntimeError(f"inspection returned {status}")

        inspection_record: object = json.loads(body)
        if not _is_core_inspection(inspection_record):
            raise RuntimeError("inspection is missing its core snapshot")

        core_snapshot: object = inspection_record["core"]
        if not _is_core_snapshot(core_snapshot):
            raise RuntimeError("inspection core has invalid byte counters")
        return core_snapshot
