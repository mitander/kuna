"""Exact-archive systemd trial in a separately authorized fresh Debian 13 KVM guest.

Requires pre-provisioned service/proxy/outsider identities, distribution tools and a root-owned
/etc/kuna-package-qualification containing the archive SHA-256. Refuses existing installations.
Creates only the fixed trial layout from docs/protected-access.md. On failure, stops owned units
and retains the installation for diagnosis. Never deletes the store or its owner identity.
"""

import argparse
import base64
import fcntl
import grp
import hashlib
import http.client
import json
import os
import platform
import pwd
import re
import secrets
import select
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tarfile
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from pathlib import Path, PurePosixPath

import test_access_permissions as access

CGROUP_ROOT = Path("/sys/fs/cgroup")
GATEWAY = "kuna-proxy.service"
VERIFIER = "kuna-verifier.service"
BACKEND = "kuna.service"
UNITS = (GATEWAY, VERIFIER, BACKEND)
STORE = Path("/var/lib/kuna")
RUNTIME = Path("/run/kuna")
INSTANCE = Path("/etc/kuna/proxy")
CURRENT = Path("/opt/kuna/current")
CAPACITY = Path("/etc/kuna/capacity.env")
PRESERVED_STORE = STORE.with_name("kuna-trial-preserved")
COLD_STORE = Path("/var/lib/kuna-next")
RESERVED_PATHS = (CURRENT.parent, CAPACITY.parent, STORE, RUNTIME, PRESERVED_STORE, COLD_STORE)
UNIT_DIRECTORY = Path("/etc/systemd/system")
MARKER = Path("/etc/kuna-package-qualification")
NGINX = Path("/usr/sbin/nginx")
DATA_PORT = 18443
OPERATOR_PORT = 19443
PAYLOAD = b"installed-archive-retained-body\x00\xff"
TARGET = "/rust-ci/v1/a/a/a/" + "a" * 64
ENTRIES_MAX = 32
DISK_BYTES_MAX = 16 * 1024**2
CORE_POOL_BYTES_MAX = 8 * 1024**2


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def command(arguments: list[str], *, check: bool = True) -> bytes:
    result = subprocess.run(arguments, capture_output=True, timeout=30)
    # Do not echo subprocess output: authentication tools and diagnostics can contain secrets.
    access.require(not check or result.returncode == 0, f"command failed: {arguments!r}")
    return result.stdout + result.stderr


def unit_state(name: str) -> dict[str, str]:
    properties = "ActiveState,MainPID,ControlGroup,ExecMainStatus,InvocationID"
    text = command(["systemctl", "show", name, f"--property={properties}"]).decode()
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def require_gateway_refusal() -> dict[str, str]:
    """Both nginx units must retire. The backend may still be serving during verifier faults."""
    result = subprocess.run(["systemctl", "start", GATEWAY], capture_output=True, timeout=30)
    access.require(result.returncode != 0, "gateway start succeeded")
    retired(GATEWAY)
    return retired(VERIFIER)


def require_start_refusal(
    name: str, state: dict[str, str], *, previous: str, uid: int, message_expected: str
) -> str:
    """An unrelated failure or an old journal entry cannot prove the pre-start check ran."""
    invocation = state["InvocationID"]
    access.require(
        state["ActiveState"] == "failed"
        and len(invocation) == 32
        and invocation != previous
        and int(invocation, 16) != 0,
        f"refusal did not reach a new {name} invocation",
    )
    command(["journalctl", "--sync"])
    filters = (f"_SYSTEMD_INVOCATION_ID={invocation}", f"_SYSTEMD_UNIT={name}", f"_UID={uid}")
    messages = command(["journalctl", "-b", "--no-pager", "-o", "cat", *filters])
    access.require(
        message_expected.encode() in messages.splitlines(),
        f"{name} did not report the expected pre-start refusal",
    )
    return invocation


def retired(name: str, *, evidence: dict[str, object] | None = None) -> dict[str, str]:
    state = unit_state(name)
    if evidence is not None:
        evidence["state"] = state
    access.require(state["MainPID"] == "0", f"{name} still has a main process")
    access.require(state["ActiveState"] in ("inactive", "failed"), f"{name} did not retire")

    # The trial units use system.slice. systemd can clear ControlGroup before a caller
    # observes the final state. cgroup v2's populated flag includes nested groups.
    group = state["ControlGroup"] or f"/system.slice/{name}"
    directory = CGROUP_ROOT / group.lstrip("/")
    try:
        directory.stat()
    except FileNotFoundError:
        # Absence only proves retirement if the parent cgroup is still readable on cgroup v2.
        (directory.parent / "cgroup.controllers").read_bytes()
        return state
    events = dict(line.split() for line in (directory / "cgroup.events").read_text().splitlines())
    access.require(events.get("populated") == "0", f"live descendants in {name}")
    return state


def stop(units: tuple[str, ...] = UNITS, *, evidence: dict[str, object] | None = None) -> None:
    first_failure = None
    for name in units:
        details: dict[str, object] = {}
        if evidence is not None:
            if name in evidence:
                # Final cleanup can retry a unit whose pre-removal stop failed.
                details["previous_attempt"] = evidence[name]
            evidence[name] = details
        try:
            command(["systemctl", "stop", name])
        except Exception as error:
            details["stop_error"] = type(error).__name__

        # A stop error does not settle retirement. Check this unit and all remaining units.
        try:
            retired(name, evidence=details)
        except Exception as error:
            if first_failure is None:
                first_failure = error
            details["retirement_error"] = type(error).__name__

    if first_failure is not None:
        raise RuntimeError("service retirement unresolved") from first_failure


def clear_endpoints() -> None:
    for name in UNITS:
        retired(name)

    for name in ("data.sock", "operator.sock"):
        path = RUNTIME / name
        if os.path.lexists(path):
            access.require(stat.S_ISSOCK(path.lstat().st_mode), "foreign endpoint retained")
            path.unlink()


def stop_and_clear(*, evidence: dict[str, object] | None = None) -> None:
    stop(evidence=evidence)
    clear_endpoints()


@contextmanager
def _restore_after_retirement(restore: Callable[[], object]) -> Generator[None, None, None]:
    """A failed start or timeout is not proof that the backend released the fixture."""
    try:
        yield
    finally:
        retired(BACKEND)
        restore()


def _attempt_backend_start() -> None:
    # Check the final unit state rather than treating a systemctl error as a refusal.
    command(["systemctl", "reset-failed", BACKEND], check=False)
    command(["systemctl", "start", BACKEND], check=False)


def inventory(store: Path | None = None) -> dict[str, str]:
    if store is None:
        store = STORE
    return {path.name: digest(path) for path in store.iterdir() if path.is_file()}


def _path_snapshot(store: Path) -> tuple[dict[str, str], dict[Path, tuple[int, ...]]]:
    paths: dict[Path, tuple[int, ...]] = {}
    for parent in (store, RUNTIME, INSTANCE / "verifier"):
        for path in (parent, *parent.iterdir()):
            info = path.lstat()
            paths[path] = (
                info.st_dev,
                info.st_ino,
                info.st_mode,
                info.st_uid,
                info.st_gid,
                info.st_size,
                info.st_ctime_ns,
            )
    return inventory(store), paths


def _stop_diagnostic(output: bytes) -> str:
    # Only export the verdict and a recognized procfs lookup, never arbitrary paths or stderr.
    verdict = re.search(rb"^(BLOCKED|INCOMPLETE): ", output, re.MULTILINE)
    if not verdict:
        return "no verdict"
    lookup = re.match(
        rb"'/proc/\d+/task/\d+/(?:fd(?:/\d+)?|root|cwd|maps)': "
        rb"(?:No such file or directory|Permission denied|Operation not permitted)\.",
        output[verdict.end() :],
    )
    if lookup:
        return (verdict.group() + lookup.group()).decode("ascii")
    return verdict.group(1).decode("ascii")


def _stop_prompt(child: subprocess.Popen[bytes], phase: str) -> bytes:
    if child.stdout is None:
        raise RuntimeError("no checker output")
    output = bytearray()
    deadline = time.monotonic() + 30
    while b"anything else aborts" not in output:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([child.stdout], [], [], remaining)[0]:
            raise RuntimeError("shutdown checker timed out")
        chunk = os.read(child.stdout.fileno(), 4096)
        if not chunk:
            reason = _stop_diagnostic(bytes(output))
            raise RuntimeError(f"shutdown checker exited during {phase}: {reason}")
        if len(output) + len(chunk) > 16384:
            raise RuntimeError("shutdown checker exceeded output limit")
        output.extend(chunk)
    return bytes(output)


def wait_for_upload_prefixes(store: Path) -> dict[str, bytes]:
    # Creation and the placeholder envelope can both precede the first body write.
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        uploads = {path.name: path.read_bytes() for path in store.glob(".upload-*")}
        if len(uploads) == 16 and all(data[48:] == b"x" for data in uploads.values()):
            return uploads
        time.sleep(0.01)
    raise RuntimeError("did not observe all 16 private upload prefixes")


def _switch_current(next_link: Path, *, release: Path) -> None:
    """Select a release after retirement without leaving current unlinked."""
    next_link.symlink_to(release)
    next_link.replace(CURRENT)


def check_archive(archive: Path, expected: str) -> None:
    access.require(
        len(expected) == 64 and all(c in "0123456789abcdef" for c in expected), "bad SHA-256"
    )
    access.require(digest(archive) == expected, "outer archive digest differs")
    # The input is an explicitly trusted package, not an installer for arbitrary tar contents.
    # Still reject links and paths that could escape this newly owned release directory.
    with tarfile.open(archive, "r:gz") as source:
        members = source.getmembers()
        access.require(bool(members), "empty package")
        for member in members:
            path = PurePosixPath(member.name)
            access.require(
                not path.is_absolute()
                and ".." not in path.parts
                and path.parts[0] == "kuna-linux-x86_64"
                and (member.isdir() or member.isfile()),
                "unsupported archive member",
            )


def check_output_path(output: Path) -> None:
    for reserved in (*RESERVED_PATHS, *(UNIT_DIRECTORY / unit for unit in UNITS)):
        access.require(
            not output.is_relative_to(reserved.resolve()),
            "output must be outside the reserved install layout",
        )


def require_unused_unit_path(name: str, *, drop_in: bool = False) -> None:
    field = "DropInPaths" if drop_in else "FragmentPath"
    path = UNIT_DIRECTORY / (name + ".d" if drop_in else name)
    loaded = command(["systemctl", "show", name, f"--property={field}", "--value"], check=False)
    access.require(
        not loaded.strip() and not os.path.lexists(path), f"pre-existing {field}: {name}"
    )


def preflight(archive: Path, expected: str) -> None:
    access.require(os.geteuid() == 0, "authorized guest root required")
    access.require(
        os.environ.get("KUNA_ISOLATED_PACKAGE_TEST") == "1", "explicit guest opt-in required"
    )
    access.require(
        platform.machine() == "x86_64" and platform.system() == "Linux",
        "native Linux x86-64 required",
    )
    system = platform.freedesktop_os_release()
    access.require(
        system.get("ID") == "debian" and system.get("VERSION_ID") == "13", "Debian 13 required"
    )

    access.require(
        MARKER.is_file()
        and not MARKER.is_symlink()
        and MARKER.stat().st_uid == 0
        and stat.S_IMODE(MARKER.stat().st_mode) == 0o600
        and MARKER.read_text().strip() == expected,
        "root-owned private marker must name this archive",
    )
    check_archive(archive, expected)

    access.require(
        command([str(NGINX), "-v"]).strip() == b"nginx version: nginx/1.26.3",
        "installed proxy must be nginx 1.26.3",
    )
    access.check_guest_accounts()

    for path in RESERVED_PATHS:
        access.require(not os.path.lexists(path), f"pre-existing path: {path}")
    for name in UNITS:
        require_unused_unit_path(name)
    access.require(
        not command(["pgrep", "-x", "nginx"], check=False).strip(), "another nginx is running"
    )
    for port in (DATA_PORT, OPERATOR_PORT):
        with socket.socket() as connection:
            connection.bind(("127.0.0.1", port))
    filesystem = command(["findmnt", "-n", "-o", "FSTYPE", "--target", "/var/lib"]).decode().strip()
    access.require(filesystem == "ext4", "owned ext4 storage required")

    for source in (Path(__file__).resolve(), Path(access.__file__).resolve()):
        for path in (source, *source.parents):
            meta = path.stat()
            access.require(
                meta.st_uid == 0 and not meta.st_mode & 0o022,
                "observer code and ancestors must be root-owned and nonwritable by others",
            )
            access.require(
                bool(meta.st_mode & 0o004) and (not path.is_dir() or bool(meta.st_mode & 0o001)),
                "permission probes need safe observer traversal",
            )


class InstalledTrial:
    """Install from the checked private archive and retain evidence outside the install layout."""

    def __init__(self, archive: Path, archive_sha256: str, output: Path) -> None:
        self.private_archive = archive
        self.archive_sha256 = archive_sha256
        self.evidence_directory = output
        self.release = Path("/opt/kuna/releases") / archive_sha256
        self.owned_units: list[str] = []
        self.credentials: dict[str, str] = {}
        self.secret_values: list[bytes] = []
        self.context = ssl.create_default_context()
        self.observations: dict[str, object] = {}

    def new_password(self, role: str) -> str:
        password = secrets.token_urlsafe(24)
        result = subprocess.run(
            ["htpasswd", "-niB", "-C", "12", role],
            input=(password + "\n").encode(),
            capture_output=True,
            timeout=30,
            check=False,
        )
        access.require(result.returncode == 0, "credential generation failed")
        line = result.stdout.decode().strip()
        access.require(
            line.startswith((role + ":$2y$12$", role + ":$2b$12$")), "bcrypt cost 12 required"
        )
        credential = "Basic " + base64.b64encode(f"{role}:{password}".encode()).decode()
        self.credentials[role] = credential
        self.secret_values.extend(
            (password.encode(), credential.encode(), line.split(":", 1)[1].encode())
        )
        return line + "\n"

    def configure_proxy(self, group: int) -> None:
        profile = self.release / "source/config/protected.nginx.conf"
        ca, ca_key, certificate, key = (
            INSTANCE / name for name in ("ca.pem", "ca.key", "tls.pem", "tls.key")
        )
        access.issue_proxy_certificates(
            ca_certificate=ca,
            ca_key=ca_key,
            ca_subject="/CN=Kuna trial CA",
            certificate=certificate,
            key=key,
        )
        self.secret_values.extend(path.read_bytes() for path in (ca_key, key))
        accounts = {role: self.new_password(role) for role in ("reader", "writer", "operator")}
        paths = {
            "CACHE_ACCOUNTS": INSTANCE / "cache.htpasswd",
            "WRITER_ACCOUNTS": INSTANCE / "writers.htpasswd",
            "OPERATOR_ACCOUNTS": INSTANCE / "operators.htpasswd",
        }
        access.write_account_files(paths, accounts)
        verifier = INSTANCE / "verifier"
        verifier.mkdir(mode=0o700)
        owner = pwd.getpwnam("kunaproxy").pw_uid
        for prefix, template in (
            (INSTANCE, profile),
            (verifier, profile.with_name("verifier.conf")),
        ):
            config = access.render_proxy_profile(
                template,
                certificate=certificate,
                key=key,
                endpoint=RUNTIME / "data.sock",
                operator_endpoint=RUNTIME / "operator.sock",
                cache_port=DATA_PORT,
                operator_port=OPERATOR_PORT,
                account_paths=paths,
            )
            (prefix / "nginx.conf").write_text(config)
        for path in (*INSTANCE.iterdir(), verifier / "nginx.conf"):
            os.chown(path, owner, group)
            path.chmod(0o700 if path == verifier else 0o600)
        self.context = ssl.create_default_context(cafile=str(ca))

    def request(
        self,
        method: str,
        path: str,
        *,
        role: str | None = None,
        operator: bool = False,
        body: bytes | None = None,
    ) -> tuple[int, bytes]:
        connection = http.client.HTTPSConnection(
            "127.0.0.1",
            OPERATOR_PORT if operator else DATA_PORT,
            timeout=3,
            context=self.context,
        )
        headers = {"Authorization": self.credentials[role]} if role is not None else {}
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def check_routes(self, *, read_only: bool) -> None:
        roles: list[dict[str, object]] = []
        before = None if read_only else inventory()
        for method, path, role, operator, expected in (
            ("GET", TARGET, None, False, 401),
            ("PUT", TARGET, "reader", False, 401),
            ("GET", TARGET, "operator", False, 401),
            ("PUT", TARGET, "operator", False, 401),
            ("GET", "/_inspect", None, True, 401),
            ("GET", "/_inspect", "reader", True, 401),
            ("GET", "/_inspect", "writer", True, 401),
            ("GET", "/_inspect", "operator", True, 200),
            ("GET", "/_inspect", "writer", False, 404),
            ("GET", TARGET, "operator", True, 404),
        ):
            if read_only and method != "GET":
                continue
            status, _ = self.request(
                method,
                path,
                role=role,
                operator=operator,
                body=b"denied write" if method == "PUT" else None,
            )
            access.require(
                status == expected,
                f"role/route differs: {method} {path} {role} operator={operator}",
            )
            if method == "PUT":
                access.require(inventory() == before, f"denied {role} PUT changed storage")
            roles.append(
                {
                    "method": method,
                    "path": path,
                    "role": role,
                    "operator": operator,
                    "status": status,
                }
            )
        self.observations["roles"] = roles

    def check_value(self, *, store: Path | None = None, payload: bytes = PAYLOAD) -> None:
        if store is None:
            store = STORE
        access.require(
            self.request("GET", TARGET, role="reader") == (200, payload),
            "retrieved bytes differ",
        )
        # Specify the disk format independently of both the GET and the production encoder.
        envelope = (
            b"KUNA0001" + len(payload).to_bytes(8, "little") + hashlib.sha256(payload).digest()
        )
        stored = (store / ("a" * 64)).read_bytes()
        access.require(stored == envelope + payload, "physical envelope/body differs")

    def ready(self) -> int:
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            try:
                status, body = self.request("GET", "/_inspect", role="operator", operator=True)
                if status == 200:
                    value: object = json.loads(body)
                    if (
                        access.is_record(value)
                        and value.get("readiness") == "ready"
                        and value.get("data_admission_open") is True
                    ):
                        pid = value.get("process_id")
                        if type(pid) is not int or pid <= 0:
                            raise RuntimeError("invalid inspection process_id")
                        return pid
            except (OSError, http.client.HTTPException):
                pass
            time.sleep(0.05)
        raise RuntimeError("protected readiness unavailable")

    def start(self) -> None:
        command(["systemctl", "reset-failed", *UNITS], check=False)
        # Only the gateway pulls in the static verifier. Starting it separately could hide a
        # broken dependency and would race StopWhenUnneeded.
        command(["systemctl", "start", GATEWAY])
        self.ready()

    def provision(self) -> None:
        releases = self.release.parent
        releases.mkdir(parents=True)
        for path in (releases, releases.parent):
            path.chmod(0o755)
        extract = ["tar", "--extract", "--gzip", "--file", str(self.private_archive)]
        command(
            [*extract, "--directory", str(releases), "--no-same-owner", "--no-same-permissions"]
        )
        (releases / "kuna-linux-x86_64").rename(self.release)
        for path in (self.release, *self.release.rglob("*")):
            os.chown(path, 0, 0)
            path.chmod(0o755 if path.is_dir() or path == self.release / "bin/kuna" else 0o644)

        self.verify_release(self.release)
        build_manifest: object = json.loads((self.release / "build.json").read_text())
        if not access.is_record(build_manifest):
            raise RuntimeError("build metadata is not a record")
        access.require(
            build_manifest.get("binary_sha256") == digest(self.release / "bin/kuna"),
            "binary differs from metadata",
        )
        CURRENT.symlink_to(self.release)

        service_account, proxy_account = (pwd.getpwnam(name) for name in ("kuna", "kunaproxy"))
        socket_gid = grp.getgrnam("kuna-edge").gr_gid
        for path, uid, gid, mode in (
            (STORE, service_account.pw_uid, service_account.pw_gid, 0o700),
            (RUNTIME, service_account.pw_uid, socket_gid, 0o2750),
            (INSTANCE, proxy_account.pw_uid, socket_gid, 0o700),
        ):
            path.mkdir(parents=True)
            os.chown(path, uid, gid)
            path.chmod(mode)
        INSTANCE.parent.chmod(0o755)
        CAPACITY.write_text(
            f"KUNA_ENTRIES_MAX={ENTRIES_MAX}\n"
            f"KUNA_DISK_BYTES_MAX={DISK_BYTES_MAX}\n"
            f"KUNA_CORE_POOL_BYTES_MAX={CORE_POOL_BYTES_MAX}\n"
        )
        CAPACITY.chmod(0o644)
        self.configure_proxy(socket_gid)

        for name in reversed(UNITS):
            path = UNIT_DIRECTORY / name
            with path.open("xb") as destination:
                destination.write((self.release / "source/config" / name).read_bytes())
            self.owned_units.append(name)
            path.chmod(0o644)
        command(["systemd-analyze", "verify", *(str(UNIT_DIRECTORY / name) for name in UNITS)])
        command(["systemctl", "daemon-reload"])
        self._record_installation()

    def _record_installation(self) -> None:
        packages = ("nginx", "nginx-common", "apache2-utils", "openssl", "libc6")
        configuration = (
            CAPACITY,
            INSTANCE / "nginx.conf",
            INSTANCE / "verifier/nginx.conf",
            CURRENT / "source/config/check_verifier.py",
            CURRENT / "source/config/check_config.py",
            CURRENT / "source/config/check_stopped.py",
            *(UNIT_DIRECTORY / name for name in UNITS),
        )

        # Keep the selected binary digest for comparison with the running executable.
        self.observations.update(
            archive_sha256=self.archive_sha256,
            binary_sha256=digest(CURRENT / "bin/kuna"),
            build_manifest_sha256=digest(self.release / "build.json"),
            observer_sha256={
                path.name: digest(path) for path in (Path(__file__), Path(access.__file__))
            },
            trial_capacity={
                "entries_max": ENTRIES_MAX,
                "disk_bytes_max": DISK_BYTES_MAX,
                "core_pool_bytes_max": CORE_POOL_BYTES_MAX,
                "qualified_profile": False,
            },
            configuration_sha256={str(path): digest(path) for path in configuration},
            runtime={
                "os": platform.freedesktop_os_release(),
                "kernel": platform.release(),
                "systemd": command(["systemctl", "--version"]).decode(),
                "packages": command(["dpkg-query", "-W", *packages]).decode(),
                "nginx_sha256": digest(NGINX),
                "tls": ssl.OPENSSL_VERSION,
            },
        )

    @staticmethod
    def verify_release(release: Path) -> None:
        result = subprocess.run(
            ["sha256sum", "--check", "SHA256SUMS"], cwd=release, capture_output=True, timeout=30
        )
        access.require(result.returncode == 0, "inner package checksums differ")

    def check_verifier_restart(self) -> None:
        # BindsTo must close the gateway on verifier loss. Keep Kuna up for the occupied-name
        # check so an unrelated backend startup failure can't satisfy it.
        previous = unit_state(VERIFIER)["InvocationID"]
        command(["systemctl", "stop", VERIFIER])
        retired(GATEWAY)
        retired(VERIFIER)
        endpoint = INSTANCE / "verifier/check.sock"
        endpoint.symlink_to("missing")
        identity = endpoint.lstat()
        verifier = require_gateway_refusal()
        invocation = require_start_refusal(
            VERIFIER,
            verifier,
            previous=previous,
            uid=pwd.getpwnam("kunaproxy").pw_uid,
            message_expected="verifier endpoint occupied",
        )
        access.require(
            unit_state(BACKEND)["ActiveState"] == "active"
            and endpoint.is_symlink()
            and os.path.samestat(identity, endpoint.lstat()),
            "verifier did not refuse the existing entry untouched",
        )
        endpoint.unlink()
        self.observations["occupied_verifier_refused"] = True
        self.observations["verifier_refusal_invocation"] = invocation

    def check_empty_restart(self) -> None:
        self.start()
        stop_and_clear()
        self.start()

        # Startup initializes the directory. Its ownership marker is not a cached object.
        entries = list(STORE.iterdir())
        access.require(
            entries == [STORE / ".kuna"] and stat.S_ISREG(entries[0].lstat().st_mode),
            "empty-store restart did not leave just the ownership marker",
        )
        access.require(
            self.request("GET", TARGET, role="reader")[0] == 404, "empty store served a hit"
        )
        self.observations["empty_store_restart"] = True

    def rotate_operator(self) -> None:
        credential_old = self.credentials["operator"]
        stop(UNITS[:2])
        access.require(
            not os.path.lexists(INSTANCE / "verifier/check.sock"), "verifier socket retained"
        )
        line = self.new_password("operator")
        (INSTANCE / "operators.htpasswd").write_text(line)
        credential_new = self.credentials["operator"]
        self.start()  # nginx pre-start validates the exact configuration.

        try:
            self.credentials["operator"] = credential_old
            status_old, _ = self.request("GET", "/_inspect", role="operator", operator=True)
            access.require(status_old == 401, "rotated operator credential still works")
        finally:
            self.credentials["operator"] = credential_new
        self.ready()
        self.check_value()
        self.observations["operator_rotation"] = {"old_status": status_old, "new_status": 200}

    def check_access(self) -> None:
        self.start()
        self.check_routes(read_only=False)
        access.require(
            self.request("PUT", TARGET, role="writer", body=PAYLOAD)[0] == 201, "publication failed"
        )
        self.check_value()
        self.check_process_boundary()

    def check_process_boundary(self) -> None:
        proxy, verifier, backend = (int(unit_state(name)["MainPID"]) for name in UNITS)
        access.require(
            all(Path(f"/proc/{pid}/exe").samefile(NGINX) for pid in (proxy, verifier)),
            "service executables differ",
        )
        arguments = self.check_running_binary(backend, self.release)
        endpoint = INSTANCE / "verifier/check.sock"
        access.require(len({backend, proxy, verifier}) == 3, "service PIDs overlap")
        backend_uid, proxy_uid, verifier_uid = map(access.effective_uid, (backend, proxy, verifier))
        access.require(backend_uid == pwd.getpwnam("kuna").pw_uid, "wrong backend identity")
        uid_expected = pwd.getpwnam("kunaproxy").pw_uid
        access.require(proxy_uid == uid_expected, "wrong proxy identity")
        access.require(verifier_uid == uid_expected, "wrong verifier identity")
        access.check_verifier(endpoint, verifier)
        backend_listeners = access.tcp_listeners(backend)
        proxy_listeners = access.tcp_listeners(proxy)
        verifier_listeners = access.tcp_listeners(verifier)
        access.require(not backend_listeners, "backend exposed TCP")
        access.require(not verifier_listeners, "verifier exposed TCP")
        expected = sorted(f"0100007F:{port:04X}" for port in (DATA_PORT, OPERATOR_PORT))
        access.require(proxy_listeners == expected, "proxy listeners differ")
        self.observations.update(
            effective_capacity_arguments=arguments[-6:],
            process_ids={"kuna": backend, "nginx": proxy, "verifier": verifier},
            permissions=access.check_permissions(STORE, RUNTIME, endpoint),
            proxy_listeners=proxy_listeners,
            verifier_listeners=verifier_listeners,
        )

    def check_running_binary(self, pid: int, release: Path, *, cold: bool = False) -> list[str]:
        process = Path(f"/proc/{pid}")
        arguments = (process / "cmdline").read_bytes().rstrip(b"\x00").decode().split("\x00")
        arguments_expected = [
            str(CURRENT / "bin/kuna"),
            str(COLD_STORE if cold else STORE),
            "--unix-socket",
            str(RUNTIME / "data.sock"),
            "--operator-socket",
            str(RUNTIME / "operator.sock"),
            "--entries-max",
            str(256 if cold else ENTRIES_MAX),
            "--disk-bytes-max",
            str(DISK_BYTES_MAX),
            "--core-pool-bytes-max",
            str(CORE_POOL_BYTES_MAX),
        ]
        access.require(arguments == arguments_expected, "running service arguments differ")
        access.require(
            digest(process / "exe") == self.observations["binary_sha256"],
            "running service is not the installed binary",
        )
        access.require((process / "exe").samefile(release / "bin/kuna"), "running release differs")
        return arguments

    def check_saturation(self) -> None:
        held_connections: list[socket.socket] = []
        try:
            # Fixture inputs, not supported capacity: 16 partial 64-KiB reservations fit the
            # explicit logical budget, including envelopes, while occupying every data slot.
            for number in range(16):
                connection = socket.socket(socket.AF_UNIX)
                held_connections.append(connection)
                connection.settimeout(1)
                connection.connect(str(RUNTIME / "data.sock"))
                connection.sendall(
                    (
                        f"PUT /rust-ci/v1/b/b/b/{'b' * 60}{number:04x} HTTP/1.1\r\n"
                        "Host: local\r\nContent-Length: 65536\r\n\r\nx"
                    ).encode()
                )

            private_uploads_before = wait_for_upload_prefixes(STORE)

            started = time.monotonic()
            status, body = self.request("GET", "/_inspect", role="operator", operator=True)
            elapsed_seconds = time.monotonic() - started
            value: object = json.loads(body)
            access.require(
                status == 200
                and elapsed_seconds < 2
                and access.is_record(value)
                and value.get("readiness") == "saturated",
                "protected inspection unavailable under saturation",
            )
            access.require(
                private_uploads_before
                == {path.name: path.read_bytes() for path in STORE.glob(".upload-*")},
                "inspection changed private bytes",
            )
            self.observations["saturation"] = {
                "private_files": len(private_uploads_before),
                "elapsed_seconds": elapsed_seconds,
            }
        finally:
            for connection in held_connections:
                connection.close()

        self.ready()
        self.check_value()

    def _preflight_command(self) -> list[str]:
        return [
            "runuser",
            "-u",
            "kunaproxy",
            "--",
            "/usr/bin/python3",
            "-ISB",
            str(self.release / "source/config/check_config.py"),
        ]

    def check_preflight(self) -> None:
        states = [retired(name) for name in UNITS]
        before = _path_snapshot(STORE)
        settings = CAPACITY.read_bytes()
        try:
            for contents, expected, message in (
                (settings, True, b"Manual trial files match"),
                (
                    settings.replace(
                        b"KUNA_CORE_POOL_BYTES_MAX=8388608", b"KUNA_CORE_POOL_BYTES_MAX=1"
                    ),
                    False,
                    b"Core pools require",
                ),
            ):
                CAPACITY.write_bytes(contents)
                result = subprocess.run(self._preflight_command(), capture_output=True, timeout=15)
                access.require(
                    (result.returncode == 0) == expected
                    and message in result.stdout + result.stderr,
                    "unexpected configuration verdict",
                )
                access.require(
                    states == [retired(name) for name in UNITS] and before == _path_snapshot(STORE),
                    "preflight changed services or paths",
                )
        finally:
            for name in UNITS:
                retired(name)
            CAPACITY.write_bytes(settings)
        self.observations["preflight_preserved_state"] = True

    def check_stop(self, store: Path) -> int:
        """Clear endpoints only after refusal and retry on this invocation. Return the observed fd."""
        checker = self.release / "source/config/check_stopped.py"
        pid = str(self.ready())
        access.require(pid == unit_state(BACKEND)["MainPID"], "inspection and service PID differ")
        args = [
            "/usr/bin/python3",
            "-ISB",
            str(checker),
            "--store",
            str(store),
            "--backend-pid",
            pid,
        ]
        with subprocess.Popen(
            args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        ) as child:
            try:
                live = _stop_prompt(child, "live capture")
                access.require(b"Live owners matched" in live, "capture failed")
                stop()
                before = _path_snapshot(store)
                # This observer is outside all three groups. Prove the directory is unlocked,
                # then retain only the descriptor through the first check.
                holder = os.open(store, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(holder, fcntl.LOCK_UN)
                    if child.stdin is None:
                        raise RuntimeError("no checker input")
                    child.stdin.write(b"check\n")
                    child.stdin.flush()
                    refusal = _stop_prompt(child, "holder check")
                    access.require(
                        f"BLOCKED: PID {os.getpid()} ".encode() in refusal
                        and f" fd/{holder} holds store".encode() in refusal,
                        f"independent holder missed: {_stop_diagnostic(refusal)}",
                    )
                    access.require(before == _path_snapshot(store), "refusal changed paths")
                finally:
                    os.close(holder)
                output, _ = child.communicate(b"check\n", timeout=30)
                access.require(
                    child.returncode == 0 and b"No remaining owners observed" in output,
                    f"clean stop not observed: {_stop_diagnostic(output)}",
                )
                access.require(before == _path_snapshot(store), "clean check changed paths")
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait()
        clear_endpoints()
        return holder

    def check_lifecycle(self) -> None:
        holder = self.check_stop(STORE)
        self.start()
        self.check_value()
        self.observations["manual_restart"] = {"held_fd": holder, "first_reader_get_matched": True}
        stop_and_clear()

        inventory_before = inventory()
        capacity_bytes = CAPACITY.read_bytes()
        with _restore_after_retirement(lambda: CAPACITY.write_bytes(capacity_bytes)):
            CAPACITY.write_bytes((self.release / "source/config/capacity.env.example").read_bytes())
            self.failed_start("invalid_capacity", inventory_before)

        account = pwd.getpwnam("kuna")
        with _restore_after_retirement(lambda: os.chown(STORE, account.pw_uid, account.pw_gid)):
            os.chown(STORE, 0, 0)
            self.failed_start("wrong_store_owner", inventory_before)

        with _restore_after_retirement(lambda: STORE.chmod(0o700)):
            STORE.chmod(0o750)
            self.failed_start("wrong_store_mode", inventory_before)

        with _restore_after_retirement(
            lambda: os.chown(RUNTIME, account.pw_uid, grp.getgrnam("kuna-edge").gr_gid)
        ):
            os.chown(RUNTIME, 0, grp.getgrnam("kuna-edge").gr_gid)
            self.failed_start("wrong_runtime_owner", inventory_before)

        sentinel = RUNTIME / "data.sock"
        sentinel.write_bytes(b"foreign endpoint must survive")
        inode = sentinel.stat().st_ino
        self.failed_start("foreign_endpoint", inventory_before)
        access.require(
            sentinel.read_bytes() == b"foreign endpoint must survive"
            and sentinel.stat().st_ino == inode,
            "foreign endpoint replaced",
        )
        sentinel.unlink()

        access.require(not os.path.lexists(PRESERVED_STORE), "pre-existing retained-store path")
        STORE.rename(PRESERVED_STORE)
        with _restore_after_retirement(lambda: PRESERVED_STORE.rename(STORE)):
            _attempt_backend_start()
            state = retired(BACKEND)
            access.require(
                state["ActiveState"] == "failed" and not STORE.exists(),
                "missing store was created or accepted",
            )
        access.require(inventory() == inventory_before, "unavailable storage changed")
        self.observations["unavailable_storage"] = True

        self.start()
        with socket.socket(socket.AF_UNIX) as upload:
            upload.settimeout(3)
            upload.connect(str(RUNTIME / "data.sock"))
            upload.sendall(
                b"PUT /rust-ci/v1/c/c/c/"
                + b"c" * 64
                + b" HTTP/1.1\r\nHost: local\r\nContent-Length: 65536\r\n\r\npartial"
            )
            deadline = time.monotonic() + 3
            while not list(STORE.glob(".upload-*")) and time.monotonic() < deadline:
                time.sleep(0.01)
            access.require(bool(list(STORE.glob(".upload-*"))), "no interrupted private upload")
            command(["systemctl", "kill", "--kill-whom=main", "--signal=KILL", BACKEND])

        self.restart_after_interruption(inventory_before)

    def restart_after_interruption(self, inventory_before: dict[str, str]) -> None:
        stop_and_clear()
        self.start()
        self.check_value()
        access.require(not list(STORE.glob(".upload-*")), "recovery retained private upload")
        access.require(inventory() == inventory_before, "recovery changed storage")
        stop_and_clear()
        self.observations["stop_restart_and_interruption_recovery"] = True

    def failed_start(self, label: str, before: dict[str, str]) -> None:
        _attempt_backend_start()
        deadline = time.monotonic() + 4
        while (
            unit_state(BACKEND)["ActiveState"] not in ("inactive", "failed")
            and time.monotonic() < deadline
        ):
            time.sleep(0.05)

        state = retired(BACKEND)
        access.require(
            state["ActiveState"] == "failed" and state["ExecMainStatus"] != "0",
            f"{label} did not fail",
        )
        access.require(inventory() == before, f"{label} changed storage")
        if label != "foreign_endpoint":
            access.require(not (RUNTIME / "data.sock").exists(), f"{label} exposed socket")
        self.observations[label] = state

    def check_cold_settings(self) -> None:
        # Same binary, different store and capacity. No version compatibility claim.
        for name in UNITS:
            retired(name)
        before = inventory()
        original = CAPACITY.read_bytes()
        backend = UNIT_DIRECTORY / BACKEND
        unit = backend.read_bytes()
        access.require(
            unit == (self.release / "source/config/kuna.service").read_bytes(),
            "unexpected backend template",
        )
        account = pwd.getpwnam("kuna")
        COLD_STORE.mkdir(mode=0o700)
        os.chown(COLD_STORE, account.pw_uid, account.pw_gid)
        settings = CAPACITY.with_name("next.env")
        with settings.open("xb") as output:
            output.write(original.replace(b"KUNA_ENTRIES_MAX=32", b"KUNA_ENTRIES_MAX=256"))
        settings.chmod(0o644)
        backend.write_bytes(
            unit.replace(b"/var/lib/kuna", b"/var/lib/kuna-next").replace(
                b"capacity.env", b"next.env"
            )
        )
        command(
            [*self._preflight_command(), "--store", str(COLD_STORE), "--capacity", str(settings)]
        )
        command(["systemctl", "daemon-reload"])
        self.start()
        self.check_running_binary(int(unit_state(BACKEND)["MainPID"]), self.release, cold=True)
        access.require(self.request("GET", TARGET, role="reader")[0] == 404, "cold store hit")
        body = b"cold trial value"
        access.require(
            self.request("PUT", TARGET, role="writer", body=body)[0] == 201, "cold write failed"
        )
        self.check_value(store=COLD_STORE, payload=body)
        cold_files = inventory(COLD_STORE)
        cold_holder = self.check_stop(COLD_STORE)
        access.require(
            inventory() == before and CAPACITY.read_bytes() == original,
            "cold start changed original inputs",
        )
        backend.write_bytes(unit)
        command(["systemctl", "daemon-reload"])
        self.start()
        self.check_running_binary(int(unit_state(BACKEND)["MainPID"]), self.release)
        self.check_value()
        stop_and_clear()
        access.require(inventory(COLD_STORE) == cold_files, "rollback changed cold storage")
        self.observations["cold_stop_held_fd"] = cold_holder
        self.observations["cold_settings_rollback"] = True

    def replace_and_remove(self, final_retirement: dict[str, object]) -> None:
        replacement = self.release.with_name(self.archive_sha256 + "-replacement-trial")
        shutil.copytree(self.release, replacement)
        self.verify_release(replacement)
        inventory_before = inventory()
        next_link = CURRENT.with_name("current.trial-next")

        (replacement / "bin/kuna").chmod(0)
        _switch_current(next_link, release=replacement)
        self.failed_start("failed_replacement_exec", inventory_before)

        _switch_current(next_link, release=self.release)
        (replacement / "bin/kuna").chmod(0o755)
        self.verify_release(replacement)
        _switch_current(next_link, release=replacement)
        self.start()
        backend_pid = int(unit_state(BACKEND)["MainPID"])
        self.check_running_binary(backend_pid, replacement)
        self.check_value()
        stop_and_clear(evidence=final_retirement)

        access.require(inventory() == inventory_before, "replacement or final stop changed storage")
        foreign = INSTANCE.parent / "unrelated.keep"
        foreign.write_bytes(b"not owned by removal")
        for name in UNITS:
            path = UNIT_DIRECTORY / name
            access.require(
                path.read_bytes() == (self.release / "source/config" / name).read_bytes(),
                "unit changed before removal",
            )
            path.unlink()
            self.owned_units.remove(name)
        command(["systemctl", "daemon-reload"])

        CURRENT.unlink()
        for release in (self.release, replacement):
            self.verify_release(release)
            shutil.rmtree(release)

        for name in (
            "ca.pem",
            "ca.key",
            "tls.pem",
            "tls.key",
            "cache.htpasswd",
            "writers.htpasswd",
            "operators.htpasswd",
            "nginx.conf",
            "nginx.pid",
        ):
            path = INSTANCE / name
            if os.path.lexists(path):
                access.require(
                    path.is_file() and not path.is_symlink(), "unexpected proxy entry retained"
                )
                path.unlink()
        verifier = INSTANCE / "verifier"
        access.require(
            verifier.is_dir() and not verifier.is_symlink(), "unexpected verifier prefix"
        )
        (verifier / "nginx.conf").unlink()
        for prefix in (verifier, INSTANCE):
            for name in ("client_body", "proxy_temp", "fastcgi_temp", "uwsgi_temp", "scgi_temp"):
                path = prefix / name
                if path.exists():
                    path.rmdir()
            prefix.rmdir()
        CAPACITY.unlink()
        RUNTIME.rmdir()

        access.require(
            inventory() == inventory_before and STORE.stat().st_uid == pwd.getpwnam("kuna").pw_uid,
            "removal changed storage or owner",
        )
        access.require(
            foreign.read_bytes() == b"not owned by removal", "foreign configuration lost"
        )
        self.observations["same_artifact_replacement_and_storage_preserving_removal"] = True

    def run(self) -> None:
        final_retirement: dict[str, object] = {}
        failure: BaseException | None = None
        try:
            self.provision()
            self.check_preflight()
            self.check_empty_restart()
            self.check_verifier_restart()
            self.check_access()
            self.check_saturation()
            self.rotate_operator()
            self.check_lifecycle()
            self.check_cold_settings()
            self.replace_and_remove(final_retirement)
        except BaseException as error:
            failure = error
            chain: list[str] = []
            original: BaseException | None = error
            while original is not None:
                chain.append(type(original).__name__)
                original = original.__context__
            self.observations["failure_chain"] = chain
            raise
        finally:
            cleanup_errors: list[Exception] = []
            try:
                remaining = tuple(name for name in UNITS if name in self.owned_units)
                stop(remaining, evidence=final_retirement)
            except Exception as error:
                cleanup_errors.append(error)
            self.observations["final_retirement"] = final_retirement

            try:
                self.save_journal()
            except Exception as error:
                cleanup_errors.append(error)

            if cleanup_errors:
                self.observations["cleanup_errors"] = [
                    type(error).__name__ for error in cleanup_errors
                ]
            try:
                (self.evidence_directory / "observations.json").write_text(
                    json.dumps(self.observations, indent=2) + "\n"
                )
            except OSError as error:
                cleanup_errors.append(error)
                # Keep safe retirement details if the evidence volume is unavailable. A failed
                # diagnostic stream must not supersede the original error either.
                fallback = {
                    "observations_write_error": type(error).__name__,
                    "final_retirement": final_retirement,
                }
                with suppress(OSError):
                    print(json.dumps(fallback), file=sys.stderr)

            if cleanup_errors and failure is None:
                raise RuntimeError("failed to finish installed observations") from cleanup_errors[0]

        self.observations.update(
            completed=True,
            processes_retired=True,
            limits="Lifecycle smoke check, not sustained capacity. Loopback only. No supported "
            "application client, prior-version upgrade, power-loss or blocked-syscall proof. "
            "Signals interrupt, not graceful drain.",
        )
        (self.evidence_directory / "completed.json").write_text(
            json.dumps(self.observations, indent=2) + "\n"
        )

    def save_journal(self) -> None:
        logs = command(["journalctl", "--no-pager", *(f"--unit={name}" for name in UNITS)])
        redacted = logs
        for value in self.secret_values:
            redacted = redacted.replace(value, b"[REDACTED FIXTURE SECRET]")
        (self.evidence_directory / "service-journal.log").write_bytes(redacted)
        access.require(logs == redacted, "credential leak detected and redacted")


def stage_trial(archive: Path, expected: str, output: Path) -> InstalledTrial:
    # The transferred archive can change after preflight. Install only the rechecked private copy.
    private = output / "input.tar.gz"
    with archive.open("rb") as source, private.open("xb") as destination:
        shutil.copyfileobj(source, destination)
    private.chmod(0o600)
    check_archive(private, expected)
    return InstalledTrial(private, expected, output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--archive-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args()
    source_archive = arguments.archive.resolve()
    evidence_directory = arguments.output.resolve()
    check_output_path(evidence_directory)
    preflight(source_archive, arguments.archive_sha256)

    evidence_directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    evidence_directory.chmod(0o700)

    stage_trial(source_archive, arguments.archive_sha256, evidence_directory).run()
    print("passed   installed archive trial  Storage and its owner retained.")


if __name__ == "__main__":
    main()
