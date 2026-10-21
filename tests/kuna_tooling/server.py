"""Own a loopback Kuna process and wire requests against caller-owned storage."""

import http.client
import json
import os
import socket
import subprocess
import tempfile
import time
from pathlib import Path


def binary_path() -> Path:
    if explicit := os.environ.get("KUNA_BINARY"):
        return Path(explicit).resolve()

    root = Path(__file__).resolve().parents[2]
    artifact = root / ".build/binary-path"
    if not artifact.is_file():
        raise RuntimeError("run cargo xtask ci first, or supply --binary /absolute/path/to/kuna")
    path = Path(artifact.read_text().strip())
    return (root / path).resolve()


def object_path(key: str) -> str:
    return f"/rust-ci/v1/{key[0]}/{key[1]}/{key[2]}/{key}"


def unused_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


class Daemon:
    def __init__(
        self,
        root: Path,
        disk_bytes_max: int = 1024 * 1024 * 1024,
        *,
        entries_max: int | None = None,
        startup_attempts: int = 100,
    ):
        self.root = root
        self.disk_bytes_max = disk_bytes_max
        self.entries_max = entries_max
        self.startup_attempts = startup_attempts
        self.port = unused_port()
        self.process = None
        self.log = None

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
        self, method: str, path: str, body: bytes | None = None, headers: dict | None = None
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

    def snapshot(self) -> dict:
        status, body = self.request("GET", "/_inspect")
        if status != 200:
            raise RuntimeError(f"inspection returned {status}")
        return json.loads(body)["core"]
