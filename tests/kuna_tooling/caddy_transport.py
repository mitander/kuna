"""Own the experimental Caddy process, ephemeral credentials and bounded loopback route.

This is not an installer. TLS and local socket/storage permissions belong to the installed-access
lane. Supplying a binary is explicit, and neither imports nor ordinary checks download tools.
"""

import base64
import http.client
import os
import secrets
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from typing import BinaryIO

from kuna_tooling.server import unused_port

VERSION = "v2.11.7"
CONFIG = Path(__file__).with_name("caddy.Caddyfile")


class Caddy:
    def __init__(self, executable: Path, upstream_port: int, *, flush: str = "0") -> None:
        self.executable = executable.resolve()
        self.upstream_port = upstream_port
        self.port = unused_port()
        self.operator_port = unused_port()
        self.flush = flush
        self.passwords = {
            role: secrets.token_urlsafe(24) for role in ("reader", "writer", "operator")
        }
        self.process: subprocess.Popen[bytes] | None = None
        self.log: BinaryIO | None = None
        self.directory: tempfile.TemporaryDirectory[str] | None = None

    def authorization(self, role: str) -> str:
        encoded = base64.b64encode(f"{role}:{self.passwords[role]}".encode()).decode()
        return "Basic " + encoded

    def connection(self, *, operator: bool = False) -> http.client.HTTPConnection:
        return http.client.HTTPConnection(
            "127.0.0.1", self.operator_port if operator else self.port, timeout=5
        )

    def connect(self) -> socket.socket:
        return socket.create_connection(("127.0.0.1", self.port), timeout=5)

    def sensitive_values(self) -> list[str]:
        return [
            secret
            for role, password in self.passwords.items()
            for secret in (password, self.authorization(role))
        ]

    def start(self) -> None:
        version = subprocess.check_output([str(self.executable), "version"], timeout=5).decode()
        if version.split()[0] != VERSION:
            raise RuntimeError("Caddy executable does not match the selected version")
        self.directory = tempfile.TemporaryDirectory(prefix="kuna-caddy-")
        self.log = tempfile.TemporaryFile()
        environment = dict(os.environ)
        environment.update(
            XDG_DATA_HOME=self.directory.name,
            XDG_CONFIG_HOME=self.directory.name,
            KUNA_CADDY_PORT=str(self.port),
            KUNA_CADDY_OPERATOR_PORT=str(self.operator_port),
            KUNA_CADDY_UPSTREAM=str(self.upstream_port),
            KUNA_CADDY_FLUSH=self.flush,
        )
        for role, password in self.passwords.items():
            # Hashing reads stdin. Neither credentials nor hashes become command arguments.
            hashed = (
                subprocess.check_output(
                    # Low cost is fixture-only. These random loopback credentials measure transport,
                    # not deployment authentication CPU cost or resistance to password guessing.
                    [str(self.executable), "hash-password", "--bcrypt-cost", "4"],
                    input=(password + "\n").encode(),
                    timeout=5,
                )
                .decode()
                .strip()
            )
            environment[f"KUNA_CADDY_{role.upper()}_HASH"] = hashed
        self.process = subprocess.Popen(
            [str(self.executable), "run", "--config", str(CONFIG), "--adapter", "caddyfile"],
            env=environment,
            stdout=self.log,
            stderr=subprocess.STDOUT,
        )
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                # Caddy diagnostics can contain request details. Never copy raw logs into errors.
                raise RuntimeError("Caddy exited during startup")
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.1):
                    return
            except OSError:
                time.sleep(0.01)
        raise RuntimeError("Caddy startup exceeded the fixture allowance")

    def stop(self) -> None:
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
            self.process = None
        if self.log is not None:
            self.log.seek(0)
            content = self.log.read()
            leaked = any(secret.encode() in content for secret in self.sensitive_values())
            self.log.close()
            self.log = None
            if self.directory is not None:
                self.directory.cleanup()
                self.directory = None
            if leaked:
                raise RuntimeError("Caddy diagnostics leaked an ephemeral credential")
