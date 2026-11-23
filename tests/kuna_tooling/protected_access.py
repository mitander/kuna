"""Own the nginx TLS/Unix access fixture, without installing a service or system trust.

The maintained profile is rendered into a private temporary directory. Passwords are fresh, hashes
use the selected bcrypt cost, and all credentials and keys are checked against captured diagnostics.
Distinct-account permission tests run separately in an explicitly authorized disposable guest.
"""

import base64
import http.client
import os
import secrets
import shutil
import socket
import ssl
import subprocess
import tempfile
import time
from pathlib import Path
from typing import BinaryIO

from kuna_tooling.server import unused_port

CONFIG = Path(__file__).resolve().parents[2] / "config/protected.nginx.conf"
VERSION = "nginx version: nginx/1.26.3"
BCRYPT_COST = 12


def render_config(values: dict[str, str]) -> str:
    """Render literal paths, addresses and ports. Values must use ASCII without spaces or syntax."""
    config = CONFIG.read_text()
    for name, value in values.items():
        if not value or any(
            not character.isascii() or not (character.isalnum() or character in "/._:-[]")
            for character in value
        ):
            raise ValueError("unsafe nginx profile value")
        config = config.replace(f"@@{name}@@", value)
    if "@@" in config:
        raise ValueError("missing nginx profile value")
    return config


def _issue_certificate(
    openssl: str,
    *,
    certificate: Path,
    key: Path,
    subject: str,
    extensions: tuple[str, ...],
    issuer: tuple[Path, Path] | None = None,
) -> None:
    arguments = [
        openssl,
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        str(key),
        "-out",
        str(certificate),
        "-days",
        "1",
        "-subj",
        subject,
    ]
    if issuer is not None:
        arguments.extend(["-CA", str(issuer[0]), "-CAkey", str(issuer[1])])
    for extension in extensions:
        arguments.extend(["-addext", extension])
    generated = subprocess.run(arguments, capture_output=True, timeout=30, check=False)
    if generated.returncode:
        raise RuntimeError("fixture certificate generation failed")
    key.chmod(0o600)


class ProtectedNginx:
    def __init__(
        self,
        executable: Path,
        upstream_socket: Path,
        *,
        operator_socket: Path | None = None,
        workspace: Path | None = None,
    ) -> None:
        """Use a caller-owned private workspace, or create and own one during start."""
        if workspace is not None and any(workspace.iterdir()):
            raise ValueError("protected fixture workspace must be empty")
        self._owns_directory = workspace is None
        self.executable = executable.resolve()
        self.upstream_socket = upstream_socket
        self.operator_socket = operator_socket or upstream_socket
        self.port = unused_port()
        self.operator_port = unused_port()
        self.passwords = {
            role: secrets.token_urlsafe(24) for role in ("reader", "writer", "operator")
        }
        self.hashes: list[str] = []
        self.hash_seconds: list[float] = []
        self.private_keys: list[str] = []
        self.context: ssl.SSLContext | None = None
        self.ca_certificate: Path | None = None
        self.process: subprocess.Popen[bytes] | None = None
        self.log: BinaryIO | None = None
        self.directory = workspace

    def authorization(self, role: str) -> str:
        credential = base64.b64encode(f"{role}:{self.passwords[role]}".encode()).decode()
        return "Basic " + credential

    def connection(self, *, operator: bool = False) -> http.client.HTTPConnection:
        if self.context is None:
            raise RuntimeError("protected transport has not loaded its trust root")
        return http.client.HTTPSConnection(
            "127.0.0.1",
            self.operator_port if operator else self.port,
            timeout=5,
            context=self.context,
        )

    def connect(self) -> socket.socket:
        if self.context is None:
            raise RuntimeError("protected transport has not loaded its trust root")
        connection = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        try:
            return self.context.wrap_socket(connection, server_hostname="127.0.0.1")
        except BaseException:
            connection.close()
            raise

    def sensitive_values(self) -> list[str]:
        values = [
            secret
            for role, password in self.passwords.items()
            for secret in (password, self.authorization(role))
        ]
        return values + self.hashes + self.private_keys

    def _prepare_tls(self, root: Path) -> tuple[Path, Path]:
        openssl = os.environ.get("OPENSSL_BINARY", "openssl")
        ca_certificate, ca_key = root / "ca.pem", root / "ca-key.pem"
        certificate, key = root / "certificate.pem", root / "key.pem"
        _issue_certificate(
            openssl,
            certificate=ca_certificate,
            key=ca_key,
            subject="/CN=Kuna fixture CA",
            extensions=(
                "basicConstraints=critical,CA:TRUE",
                "keyUsage=critical,keyCertSign,cRLSign",
            ),
        )
        self.private_keys.append(ca_key.read_text())

        # Rustls rejects a CA used as the server's end entity, even when Python/OpenSSL accepts it.
        # Issue a distinct CA:FALSE leaf and keep certificate verification enabled for both clients.
        _issue_certificate(
            openssl,
            certificate=certificate,
            key=key,
            subject="/CN=127.0.0.1",
            extensions=(
                "basicConstraints=critical,CA:FALSE",
                "keyUsage=critical,digitalSignature,keyEncipherment",
                "extendedKeyUsage=serverAuth",
                "subjectAltName=IP:127.0.0.1",
            ),
            issuer=(ca_certificate, ca_key),
        )
        self.private_keys.append(key.read_text())
        self.ca_certificate = ca_certificate
        self.context = ssl.create_default_context(cafile=str(ca_certificate))
        return certificate, key

    def _write_role_files(self, root: Path, htpasswd: str) -> dict[str, Path]:
        role_lines: dict[str, str] = {}
        for role, password in self.passwords.items():
            started = time.monotonic()
            hashed = subprocess.run(
                [htpasswd, "-niB", "-C", str(BCRYPT_COST), role],
                input=(password + "\n").encode(),
                capture_output=True,
                timeout=15,
                check=False,
            )
            if hashed.returncode:
                raise RuntimeError("fixture credential hashing failed")
            self.hash_seconds.append(time.monotonic() - started)
            line = hashed.stdout.decode().strip()
            username, separator, digest = line.partition(":")
            if username != role or not separator or not digest.startswith(("$2y$12$", "$2b$12$")):
                raise RuntimeError("credential tool did not emit the selected bcrypt format")
            self.hashes.append(digest)
            role_lines[role] = line + "\n"

        role_files: dict[str, Path] = {}
        for name, contents in {
            "CACHE_ACCOUNTS": role_lines["reader"] + role_lines["writer"],
            "WRITER_ACCOUNTS": role_lines["writer"],
            "OPERATOR_ACCOUNTS": role_lines["operator"],
        }.items():
            path = root / (name.lower() + ".htpasswd")
            path.write_text(contents)
            path.chmod(0o600)
            role_files[name] = path
        return role_files

    def start(self) -> None:
        version = subprocess.run(
            [str(self.executable), "-v"], capture_output=True, text=True, timeout=5, check=True
        )
        if (version.stdout + version.stderr).strip() != VERSION:
            raise RuntimeError("nginx executable does not match the selected version")
        htpasswd = os.environ.get("HTPASSWD_BINARY") or shutil.which("htpasswd")
        if htpasswd is None:
            raise RuntimeError("supply HTPASSWD_BINARY or put Apache htpasswd on PATH")

        if self._owns_directory:
            self.directory = Path(tempfile.mkdtemp(prefix="kuna-access-", dir="/tmp"))
        root = self.directory
        if root is None:
            raise RuntimeError("protected fixture has no private workspace")
        self.log = tempfile.TemporaryFile()

        certificate, key = self._prepare_tls(root)
        role_files = self._write_role_files(root, htpasswd)
        config = render_config(
            {
                "CERTIFICATE": str(certificate),
                "PRIVATE_KEY": str(key),
                "UPSTREAM_SOCKET": str(self.upstream_socket),
                "OPERATOR_SOCKET": str(self.operator_socket),
                "CACHE_BIND": "127.0.0.1",
                "CACHE_PORT": str(self.port),
                "OPERATOR_BIND": "127.0.0.1",
                "OPERATOR_PORT": str(self.operator_port),
                **{name: str(path) for name, path in role_files.items()},
            }
        )
        (root / "nginx.conf").write_text(config)

        arguments = [str(self.executable), "-p", str(root) + "/", "-c", "nginx.conf"]
        checked = subprocess.run([*arguments, "-t"], capture_output=True, timeout=5, check=False)
        self.log.write(checked.stdout + checked.stderr)
        self.log.flush()
        if checked.returncode:
            raise RuntimeError("protected nginx configuration validation failed")
        self.process = subprocess.Popen(
            arguments, cwd=root, stdout=self.log, stderr=subprocess.STDOUT
        )

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError("protected nginx exited during startup")
            connection = self.connection()
            try:
                connection.request("GET", "/")
                if connection.getresponse().status == 401:
                    return
            except OSError:
                time.sleep(0.01)
            finally:
                connection.close()
        raise RuntimeError("protected nginx startup exceeded the fixture allowance")

    def stop(self) -> None:
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
            self.process = None

        leaked = False
        if self.log is not None:
            self.log.seek(0)
            content = self.log.read()
            leaked = any(secret.encode() in content for secret in self.sensitive_values())
            if (
                not leaked
                and (output := os.environ.get("KUNA_ACCESS_RESULTS"))
                and self.directory is not None
            ):
                destination = Path(output) / "proxy-logs"
                destination.mkdir(parents=True, exist_ok=True)
                path = destination / (self.directory.name + ".log")
                path.write_bytes(content)
                path.chmod(0o600)
            self.log.close()
            self.log = None

        if self._owns_directory and self.directory is not None:
            shutil.rmtree(self.directory)
            self.directory = None
        if leaked:
            raise RuntimeError("nginx diagnostics leaked a fixture credential or key")
