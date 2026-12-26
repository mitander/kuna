"""Exact-archive systemd trial in a separately authorized fresh Debian 13 KVM guest.

Requires pre-provisioned service/proxy/outsider identities, distribution tools and a root-owned
/etc/kuna-package-qualification containing the archive SHA-256. Refuses existing installations.
Creates only the fixed trial layout from docs/protected-access.md. On failure, stops owned units
and retains the installation for diagnosis. Never deletes the store or its owner identity.
"""

import argparse
import errno
import grp
import hashlib
import http.client
import json
import os
import platform
import pwd
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tarfile
import time
from collections.abc import Mapping
from pathlib import Path, PurePosixPath

import test_access_permissions as access

CGROUP_ROOT = Path("/sys/fs/cgroup")
UNITS = ("kuna-proxy.service", "kuna-verifier.service", "kuna.service")
STORE = Path("/var/lib/kuna")
RUNTIME = Path("/run/kuna")
INSTANCE = Path("/etc/kuna/proxy")
CURRENT = Path("/opt/kuna/current")
CAPACITY = Path("/etc/kuna/capacity.env")
PRESERVED_STORE = STORE.with_name("kuna-trial-preserved")
RESERVED_PATHS = (CURRENT.parent, CAPACITY.parent, STORE, RUNTIME, PRESERVED_STORE)
UNIT_DIRECTORY = Path("/etc/systemd/system")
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
    text = command(
        [
            "systemctl",
            "show",
            name,
            "--property=ActiveState,MainPID,ControlGroup,ExecMainStatus,InvocationID",
        ]
    ).decode()
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def require_start_refusal(
    name: str, state: dict[str, str], *, previous: str, uid: int, expected_message: str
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
    messages = command(
        [
            "journalctl",
            "-b",
            "--no-pager",
            "-o",
            "cat",
            f"_SYSTEMD_INVOCATION_ID={invocation}",
            f"_SYSTEMD_UNIT={name}",
            f"_UID={uid}",
        ]
    )
    access.require(
        expected_message.encode() in messages.splitlines(),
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


def inventory() -> dict[str, str]:
    return {path.name: digest(path) for path in STORE.iterdir() if path.is_file()}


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

    marker = Path("/etc/kuna-package-qualification")
    access.require(
        marker.is_file()
        and not marker.is_symlink()
        and marker.stat().st_uid == 0
        and stat.S_IMODE(marker.stat().st_mode) == 0o600
        and marker.read_text().strip() == expected,
        "root-owned private marker must name this archive",
    )
    check_archive(archive, expected)

    access.require(
        command([str(NGINX), "-v"]).strip() == b"nginx version: nginx/1.26.3",
        "installed proxy must be nginx 1.26.3",
    )
    service_account, proxy_account, outsider_account = (
        pwd.getpwnam(name) for name in ("kuna", "kunaproxy", "kunaoutside")
    )
    access.require(
        len({0, service_account.pw_uid, proxy_account.pw_uid, outsider_account.pw_uid}) == 4,
        "distinct non-root identities required",
    )
    socket_gid = grp.getgrnam("kuna-edge").gr_gid
    for account, allowed in ((proxy_account, True), (outsider_account, False)):
        access.require(
            (socket_gid in os.getgrouplist(account.pw_name, account.pw_gid)) == allowed,
            "socket group differs",
        )

    for path in RESERVED_PATHS:
        access.require(not os.path.lexists(path), f"pre-existing path: {path}")
    for name in UNITS:
        access.require(
            not command(
                ["systemctl", "show", name, "--property=FragmentPath", "--value"], check=False
            ).strip(),
            f"pre-existing unit: {name}",
        )
        access.require(not os.path.lexists(UNIT_DIRECTORY / name), "pre-existing unit path")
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
        self.credentials: dict[str, str] = {}
        self.secret_values: list[bytes] = []
        self.context = ssl.create_default_context()
        self.observations: dict[str, object] = {}
        self.owned_units: list[str] = []

    def connection(self, *, operator: bool = False) -> http.client.HTTPConnection:
        return http.client.HTTPSConnection(
            "127.0.0.1",
            OPERATOR_PORT if operator else DATA_PORT,
            timeout=3,
            context=self.context,
        )

    def authorization(self, role: str) -> str:
        return self.credentials[role]

    def request(
        self,
        method: str,
        path: str,
        *,
        role: str | None = None,
        operator: bool = False,
        body: bytes | None = None,
    ) -> tuple[int, bytes]:
        connection = self.connection(operator=operator)
        headers = {"Authorization": self.authorization(role)} if role else {}
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def ready(self) -> None:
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
                        return
            except (OSError, http.client.HTTPException):
                pass
            time.sleep(0.05)
        raise RuntimeError("protected readiness unavailable")

    def start(self) -> None:
        command(["systemctl", "reset-failed", *UNITS], check=False)
        # Only the gateway pulls in the static verifier. Starting it separately could hide a
        # broken dependency and would race StopWhenUnneeded.
        command(["systemctl", "start", "kuna-proxy.service"])
        self.ready()

    def provision(self) -> None:
        self.release.parent.mkdir(parents=True)
        for path in (self.release.parent, self.release.parent.parent):
            path.chmod(0o755)
        command(
            [
                "tar",
                "--extract",
                "--gzip",
                "--file",
                str(self.private_archive),
                "--directory",
                str(self.release.parent),
                "--no-same-owner",
                "--no-same-permissions",
            ]
        )
        (self.release.parent / "kuna-linux-x86_64").rename(self.release)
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
        self.configure_proxy()

        for name in reversed(UNITS):
            path = UNIT_DIRECTORY / name
            with path.open("xb") as destination:
                destination.write((self.release / "source/config" / name).read_bytes())
            self.owned_units.append(name)
            path.chmod(0o644)
        command(
            [
                "systemd-analyze",
                "verify",
                *(str(UNIT_DIRECTORY / name) for name in UNITS),
            ]
        )
        command(["systemctl", "daemon-reload"])
        self._record_installation()

    def _record_installation(self) -> None:
        # Hash the selected binary for comparison with the running executable later.
        self.observations.update(
            {
                "archive_sha256": self.archive_sha256,
                "binary_sha256": digest(CURRENT / "bin/kuna"),
                "build_manifest_sha256": digest(self.release / "build.json"),
                "observer_sha256": {
                    path.name: digest(path) for path in (Path(__file__), Path(access.__file__))
                },
                "trial_capacity": {
                    "entries_max": ENTRIES_MAX,
                    "disk_bytes_max": DISK_BYTES_MAX,
                    "core_pool_bytes_max": CORE_POOL_BYTES_MAX,
                    "qualified_profile": False,
                },
                "configuration_sha256": {
                    str(path): digest(path)
                    for path in (
                        CAPACITY,
                        INSTANCE / "nginx.conf",
                        INSTANCE / "verifier/nginx.conf",
                        CURRENT / "source/config/check_verifier.py",
                        *(UNIT_DIRECTORY / name for name in UNITS),
                    )
                },
                "runtime": {
                    "os": platform.freedesktop_os_release(),
                    "kernel": platform.release(),
                    "systemd": command(["systemctl", "--version"]).decode(),
                    "packages": command(
                        [
                            "dpkg-query",
                            "-W",
                            "nginx",
                            "nginx-common",
                            "apache2-utils",
                            "openssl",
                            "libc6",
                        ]
                    ).decode(),
                    "nginx_sha256": digest(NGINX),
                    "tls": ssl.OPENSSL_VERSION,
                },
            }
        )

    @staticmethod
    def verify_release(release: Path) -> None:
        result = subprocess.run(
            ["sha256sum", "--check", "SHA256SUMS"], cwd=release, capture_output=True, timeout=30
        )
        access.require(result.returncode == 0, "inner package checksums differ")

    def configure_proxy(self) -> None:
        ca_certificate, ca_key, certificate, key = (
            INSTANCE / name for name in ("ca.pem", "ca.key", "tls.pem", "tls.key")
        )
        access.issue_proxy_certificates(
            ca_certificate=ca_certificate,
            ca_key=ca_key,
            ca_subject="/CN=Kuna trial CA",
            certificate=certificate,
            key=key,
        )
        self.secret_values.extend(path.read_bytes() for path in (ca_key, key))

        accounts = {role: self.new_password(role) for role in ("reader", "writer", "operator")}
        account_paths = {
            "CACHE_ACCOUNTS": INSTANCE / "cache.htpasswd",
            "WRITER_ACCOUNTS": INSTANCE / "writers.htpasswd",
            "OPERATOR_ACCOUNTS": INSTANCE / "operators.htpasswd",
        }
        access.write_account_files(account_paths, accounts)
        access.write_profiles(
            self.release / "source/config/protected.nginx.conf",
            group=grp.getgrnam("kuna-edge").gr_gid,
            certificate=certificate,
            key=key,
            endpoint=RUNTIME / "data.sock",
            operator_endpoint=RUNTIME / "operator.sock",
            cache_port=DATA_PORT,
            operator_port=OPERATOR_PORT,
            account_paths=account_paths,
        )
        self.context = ssl.create_default_context(cafile=str(ca_certificate))

    def new_password(self, role: str) -> str:
        return access.generate_account_line(
            Path("htpasswd"), role, self.credentials, self.secret_values, timeout=30
        )

    def check_verifier_restart(self) -> None:
        # BindsTo must close the gateway on verifier loss. Keep Kuna up for the occupied-name
        # check so an unrelated backend startup failure can't satisfy it.
        previous = unit_state("kuna-verifier.service")["InvocationID"]
        command(["systemctl", "stop", "kuna-verifier.service"])
        for name in UNITS[:2]:
            retired(name)
        endpoint = INSTANCE / "verifier/check.sock"
        endpoint.symlink_to("missing")
        identity = endpoint.lstat()
        result = subprocess.run(
            ["systemctl", "start", "kuna-proxy.service"], capture_output=True, timeout=30
        )
        access.require(result.returncode != 0, "gateway started with occupied verifier endpoint")
        retired("kuna-proxy.service")
        invocation = require_start_refusal(
            "kuna-verifier.service",
            retired("kuna-verifier.service"),
            previous=previous,
            uid=pwd.getpwnam("kunaproxy").pw_uid,
            expected_message="verifier endpoint occupied",
        )
        access.require(
            unit_state("kuna.service")["ActiveState"] == "active"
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
        old_credential = self.credentials["operator"]
        stop(UNITS[:2])
        access.require(
            not os.path.lexists(INSTANCE / "verifier/check.sock"), "verifier socket retained"
        )
        (INSTANCE / "operators.htpasswd").write_text(self.new_password("operator"))
        new_credential = self.credentials["operator"]
        self.start()  # nginx pre-start validates the exact configuration.

        try:
            self.credentials["operator"] = old_credential
            old_status, _ = self.request("GET", "/_inspect", role="operator", operator=True)
            access.require(old_status == 401, "rotated operator credential still works")
        finally:
            self.credentials["operator"] = new_credential
        self.ready()
        self.check_value()
        self.observations["operator_rotation"] = {"old_status": old_status, "new_status": 200}

    def check_routes(self, *, read_only: bool) -> None:
        before = None if read_only else inventory()
        observed_roles: list[dict[str, object]] = []
        for method, path, role, operator, expected_status in (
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
                status == expected_status,
                f"role/route differs: {method} {path} {role} operator={operator}",
            )
            if method == "PUT":
                access.require(inventory() == before, f"denied {role} PUT changed storage")
            observed_roles.append(
                {
                    "method": method,
                    "path": path,
                    "role": role,
                    "operator": operator,
                    "status": status,
                }
            )
        self.observations["roles"] = observed_roles

    def check_access(self) -> None:
        self.start()
        self.check_routes(read_only=False)
        access.require(
            self.request("PUT", TARGET, role="writer", body=PAYLOAD)[0] == 201, "publication failed"
        )
        self.check_value()
        self.check_process_boundary()

    def check_process_boundary(self) -> None:
        permission_checks: list[Mapping[str, object]] = []
        for user in ("kunaoutside", "kunaproxy"):
            for kind, path in (("store", STORE), ("object", STORE / ("a" * 64))):
                observed = access.permissions(user, kind, path)
                access.require(
                    observed["allowed"] is False and observed["errno"] == errno.EACCES,
                    "local storage bypass",
                )
                permission_checks.append(observed)

        for name in ("data.sock", "operator.sock"):
            path = RUNTIME / name
            for user, allowed in (("kunaoutside", False), ("kunaproxy", True)):
                observed = access.permissions(user, "socket", path)
                access.require(
                    observed["allowed"] is allowed
                    and (allowed or observed["errno"] == errno.EACCES),
                    "socket access differs",
                )
                permission_checks.append({**observed, "target": name})
            meta = path.stat()
            access.require(
                meta.st_uid == pwd.getpwnam("kuna").pw_uid
                and meta.st_gid == grp.getgrnam("kuna-edge").gr_gid
                and stat.S_IMODE(meta.st_mode) == 0o660,
                "socket metadata differs",
            )

        proxy_pid, verifier_pid, backend_pid = (int(unit_state(name)["MainPID"]) for name in UNITS)
        access.require(
            len({backend_pid, proxy_pid, verifier_pid}) == 3
            and access.effective_uid(backend_pid) == pwd.getpwnam("kuna").pw_uid
            and access.effective_uid(proxy_pid)
            == access.effective_uid(verifier_pid)
            == pwd.getpwnam("kunaproxy").pw_uid
            and all(Path(f"/proc/{pid}/exe").samefile(NGINX) for pid in (proxy_pid, verifier_pid)),
            "service identities differ",
        )
        endpoint = INSTANCE / "verifier/check.sock"
        access.check_verifier(endpoint, verifier_pid)
        for user in ("kunaoutside", "kuna"):
            observed = access.permissions(user, "socket", endpoint)
            access.require(
                not observed["allowed"] and observed["errno"] == errno.EACCES,
                "verifier socket accessible",
            )
            permission_checks.append({**observed, "target": "check.sock"})
        arguments = self.check_running_binary(backend_pid, self.release)
        access.require(not access.tcp_listeners(backend_pid), "backend exposed TCP")
        proxy_listeners = access.tcp_listeners(proxy_pid)
        expected_listeners = sorted(f"0100007F:{port:04X}" for port in (DATA_PORT, OPERATOR_PORT))
        access.require(proxy_listeners == expected_listeners, "proxy listeners differ")

        self.observations.update(
            {
                "process_ids": {"kuna": backend_pid, "nginx": proxy_pid, "verifier": verifier_pid},
                "verifier_listeners": access.tcp_listeners(verifier_pid),
                "effective_capacity_arguments": arguments[-6:],
                "permissions": permission_checks,
                "proxy_listeners": proxy_listeners,
            }
        )

    def check_running_binary(self, pid: int, release: Path) -> list[str]:
        process = Path(f"/proc/{pid}")
        arguments = (process / "cmdline").read_bytes().rstrip(b"\x00").decode().split("\x00")
        expected_arguments = [
            str(CURRENT / "bin/kuna"),
            str(STORE),
            "--unix-socket",
            str(RUNTIME / "data.sock"),
            "--operator-socket",
            str(RUNTIME / "operator.sock"),
            "--entries-max",
            str(ENTRIES_MAX),
            "--disk-bytes-max",
            str(DISK_BYTES_MAX),
            "--core-pool-bytes-max",
            str(CORE_POOL_BYTES_MAX),
        ]
        access.require(arguments == expected_arguments, "running service arguments differ")
        access.require(
            digest(process / "exe") == self.observations["binary_sha256"],
            "running service is not the installed binary",
        )
        access.require((process / "exe").samefile(release / "bin/kuna"), "running release differs")
        return arguments

    def check_value(self) -> None:
        access.require(
            self.request("GET", TARGET, role="reader") == (200, PAYLOAD), "retrieved bytes differ"
        )

        # The authenticated reply cannot prove the independently specified on-disk format.
        stored_bytes = (STORE / ("a" * 64)).read_bytes()
        access.require(
            stored_bytes[:8] == b"KUNA0001"
            and int.from_bytes(stored_bytes[8:16], "little") == len(PAYLOAD)
            and stored_bytes[16:48] == hashlib.sha256(PAYLOAD).digest()
            and stored_bytes[48:] == PAYLOAD,
            "physical envelope/body differs",
        )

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

    def check_lifecycle(self) -> None:
        stop_and_clear()
        self.start()
        self.check_value()
        stop_and_clear()

        inventory_before = inventory()
        capacity_bytes = CAPACITY.read_bytes()
        # Restore each faulted setting only after proving the attempted start has retired.
        try:
            CAPACITY.write_bytes((self.release / "source/config/capacity.env.example").read_bytes())
            self.failed_start("invalid_capacity", inventory_before)
        finally:
            retired("kuna.service")
            CAPACITY.write_bytes(capacity_bytes)

        service_account = pwd.getpwnam("kuna")
        try:
            os.chown(STORE, 0, 0)
            self.failed_start("wrong_store_owner", inventory_before)
        finally:
            retired("kuna.service")
            os.chown(STORE, service_account.pw_uid, service_account.pw_gid)

        try:
            STORE.chmod(0o750)
            self.failed_start("wrong_store_mode", inventory_before)
        finally:
            retired("kuna.service")
            STORE.chmod(0o700)

        try:
            os.chown(RUNTIME, 0, grp.getgrnam("kuna-edge").gr_gid)
            self.failed_start("wrong_runtime_owner", inventory_before)
        finally:
            retired("kuna.service")
            os.chown(RUNTIME, service_account.pw_uid, grp.getgrnam("kuna-edge").gr_gid)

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

        retained_store = PRESERVED_STORE
        access.require(not os.path.lexists(retained_store), "pre-existing retained-store path")
        STORE.rename(retained_store)
        try:
            command(["systemctl", "reset-failed", "kuna.service"], check=False)
            command(["systemctl", "start", "kuna.service"], check=False)
            state = retired("kuna.service")
            access.require(
                state["ActiveState"] == "failed" and not STORE.exists(),
                "missing store was created or accepted",
            )
        finally:
            retired("kuna.service")
            retained_store.rename(STORE)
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
            command(["systemctl", "kill", "--kill-whom=main", "--signal=KILL", "kuna.service"])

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
        command(["systemctl", "reset-failed", "kuna.service"], check=False)
        command(["systemctl", "start", "kuna.service"], check=False)
        deadline = time.monotonic() + 4
        while (
            unit_state("kuna.service")["ActiveState"] not in ("inactive", "failed")
            and time.monotonic() < deadline
        ):
            time.sleep(0.05)

        state = retired("kuna.service")
        access.require(
            state["ActiveState"] == "failed" and state["ExecMainStatus"] != "0",
            f"{label} did not fail",
        )
        access.require(inventory() == before, f"{label} changed storage")
        if label != "foreign_endpoint":
            access.require(not (RUNTIME / "data.sock").exists(), f"{label} exposed socket")
        self.observations[label] = state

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
        backend_pid = int(unit_state("kuna.service")["MainPID"])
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
            self.check_empty_restart()
            self.check_verifier_restart()
            self.check_access()
            self.check_saturation()
            self.rotate_operator()
            self.check_lifecycle()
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
                stop(
                    tuple(name for name in UNITS if name in self.owned_units),
                    evidence=final_retirement,
                )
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
                try:
                    print(
                        json.dumps(
                            {
                                "observations_write_error": type(error).__name__,
                                "final_retirement": final_retirement,
                            }
                        ),
                        file=sys.stderr,
                    )
                except OSError:
                    pass

            if cleanup_errors and failure is None:
                raise RuntimeError("failed to finish installed observations") from cleanup_errors[0]

        self.observations.update(
            {
                "completed": True,
                "processes_retired": True,
                "limits": "Lifecycle smoke check, not sustained capacity. Loopback only. No supported application client, prior-version upgrade, power-loss or blocked-syscall proof. Signals interrupt, not graceful drain.",
            }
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

    # The transferred archive can change after preflight. Check and install the same private copy.
    private_archive = evidence_directory / "input.tar.gz"
    with source_archive.open("rb") as source, private_archive.open("xb") as destination:
        shutil.copyfileobj(source, destination)
    private_archive.chmod(0o600)
    check_archive(private_archive, arguments.archive_sha256)

    InstalledTrial(private_archive, arguments.archive_sha256, evidence_directory).run()
    print("passed   installed archive trial  Storage and its owner retained.")


if __name__ == "__main__":
    main()
