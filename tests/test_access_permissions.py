"""Artifact-only access/permission check for an explicitly authorized disposable Linux guest.

Requires root, /etc/kuna-access-qualification, and pre-provisioned kuna/kunaproxy/kunaoutside users
with a dedicated kuna-edge group. Creates no accounts or services. Runs only supplied binaries and
the supplied nginx profile, with no imports from Kuna's implementation or other test helpers.
"""

import argparse
import base64
import errno
import grp
import hashlib
import http.client
import json
import os
import platform
import pwd
import secrets
import shutil
import socket
import ssl
import stat
import struct
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import TypedDict, TypeGuard


class _ProbeOutcome(TypedDict):
    allowed: bool
    errno: int | None
    uid: int


class PermissionObservation(_ProbeOutcome):
    user: str
    kind: str


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def is_record(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def probe(kind: str, path: Path) -> _ProbeOutcome:
    try:
        if kind == "socket":
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.connect(str(path))
        elif kind == "store":
            list(path.iterdir())
        elif kind == "object":
            with path.open("rb") as source:
                source.read(1)
        else:
            raise ValueError("unknown permission probe")
        return {"allowed": True, "errno": None, "uid": os.geteuid()}
    except OSError as error:
        return {"allowed": False, "errno": error.errno, "uid": os.geteuid()}


def permissions(user: str, kind: str, path: Path) -> PermissionObservation:
    account = pwd.getpwnam(user)
    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--probe", kind, str(path)],
        user=account.pw_uid,
        group=account.pw_gid,
        extra_groups=os.getgrouplist(user, account.pw_gid),
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )
    observed: object = json.loads(result.stdout)
    if not is_record(observed):
        raise RuntimeError("permission probe did not return a record")
    allowed = observed.get("allowed")
    error_number = observed.get("errno")
    uid = observed.get("uid")
    if type(allowed) is not bool:
        raise RuntimeError("permission probe outcome differs")
    if error_number is not None and type(error_number) is not int:
        raise RuntimeError("permission probe error differs")
    if type(uid) is not int or uid != account.pw_uid:
        raise RuntimeError("probe identity differs")
    return {"user": user, "kind": kind, "allowed": allowed, "errno": error_number, "uid": uid}


def tcp_listeners(pid: int) -> list[str]:
    inodes: set[str] = set()
    for descriptor in Path(f"/proc/{pid}/fd").iterdir():
        try:
            target = os.readlink(descriptor)
        except FileNotFoundError:
            continue
        if target.startswith("socket:["):
            inodes.add(target[len("socket:[") : -1])
    addresses: list[str] = []
    for table in ("tcp", "tcp6"):
        path = Path(f"/proc/{pid}/net/{table}")
        if path.exists():
            for line in path.read_text().splitlines()[1:]:
                fields = line.split()
                if fields[3] == "0A" and fields[9] in inodes:
                    addresses.append(fields[1])
    return sorted(addresses)


def effective_uid(pid: int) -> int:
    status = Path(f"/proc/{pid}/status").read_text()
    return int(next(line for line in status.splitlines() if line.startswith("Uid:")).split()[2])


def retire(process: subprocess.Popen[bytes] | None, *, nginx: bool = False) -> None:
    if process is None:
        return
    if process.poll() is None:
        process.terminate()
    try:
        status = process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        status = process.wait(timeout=5)
    if nginx:
        require(status == 0, f"nginx exited with status {status}")


@contextmanager
def permission_workspace(processes: list[subprocess.Popen[bytes]]) -> Generator[Path, None, None]:
    """Keep standalone private paths until every issued child is independently observed retired.

    This observer is transferred without a checkout. Keep this small physical-retirement check
    local instead of importing caller-writable fixture helpers into the privileged guest.
    """
    root = Path(tempfile.mkdtemp(prefix="kuna-permissions-", dir="/var/tmp"))
    try:
        yield root
    finally:
        try:
            require(
                all(process.poll() is not None for process in processes),
                "fixture processes did not retire",
            )
        except BaseException:
            print(
                "retained permission fixture root after unresolved retirement:",
                root,
                file=sys.stderr,
            )
            raise
        shutil.rmtree(root)


def issue_certificate(
    *,
    openssl: str = "openssl",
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
    require(generated.returncode == 0, "test certificate generation failed")
    key.chmod(0o600)


def issue_proxy_certificates(
    *, ca_certificate: Path, ca_key: Path, ca_subject: str, certificate: Path, key: Path
) -> None:
    issue_certificate(
        certificate=ca_certificate,
        key=ca_key,
        subject=ca_subject,
        extensions=(
            "basicConstraints=critical,CA:TRUE",
            "keyUsage=critical,keyCertSign,cRLSign",
        ),
    )
    issue_certificate(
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


def generate_account_line(
    htpasswd: Path,
    role: str,
    credentials: dict[str, str],
    secret_values: list[bytes],
    *,
    timeout: int,
) -> str:
    password = secrets.token_urlsafe(24)
    result = subprocess.run(
        [str(htpasswd), "-niB", "-C", "12", role],
        input=(password + "\n").encode(),
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    require(result.returncode == 0, "credential generation failed")
    line = result.stdout.decode().strip()
    require(
        line.startswith((role + ":$2y$12$", role + ":$2b$12$")),
        "bcrypt cost 12 required",
    )
    credential = "Basic " + base64.b64encode(f"{role}:{password}".encode()).decode()
    credentials[role] = credential
    secret_values.extend((password.encode(), credential.encode(), line.split(":", 1)[1].encode()))
    return line + "\n"


def write_account_files(account_paths: dict[str, Path], accounts: dict[str, str]) -> None:
    account_paths["CACHE_ACCOUNTS"].write_text(accounts["reader"] + accounts["writer"])
    account_paths["WRITER_ACCOUNTS"].write_text(accounts["writer"])
    account_paths["OPERATOR_ACCOUNTS"].write_text(accounts["operator"])


def render_proxy_profile(
    profile: Path,
    *,
    certificate: Path,
    key: Path,
    endpoint: Path,
    operator_endpoint: Path,
    cache_port: int,
    operator_port: int,
    account_paths: dict[str, Path],
) -> str:
    config = profile.read_text()
    placeholders = {
        "CERTIFICATE": str(certificate),
        "PRIVATE_KEY": str(key),
        "UPSTREAM_SOCKET": str(endpoint),
        "OPERATOR_SOCKET": str(operator_endpoint),
        "CHECK_SOCKET": str(certificate.parent / "verifier/check.sock"),
        "CACHE_BIND": "127.0.0.1",
        "CACHE_PORT": str(cache_port),
        "OPERATOR_BIND": "127.0.0.1",
        "OPERATOR_PORT": str(operator_port),
        **{name: str(path) for name, path in account_paths.items()},
    }
    for name, value in placeholders.items():
        config = config.replace(f"@@{name}@@", value)
    require("@@" not in config, "unresolved proxy placeholder")
    return config


def write_profiles(
    profile: Path,
    *,
    certificate: Path,
    key: Path,
    endpoint: Path,
    operator_endpoint: Path,
    cache_port: int,
    operator_port: int,
    account_paths: dict[str, Path],
    group: int,
) -> None:
    root = certificate.parent
    verifier = root / "verifier"
    verifier.mkdir(mode=0o700)
    owner = pwd.getpwnam("kunaproxy").pw_uid
    for prefix, template in ((root, profile), (verifier, profile.with_name("verifier.conf"))):
        config = render_proxy_profile(
            template,
            certificate=certificate,
            key=key,
            endpoint=endpoint,
            operator_endpoint=operator_endpoint,
            cache_port=cache_port,
            operator_port=operator_port,
            account_paths=account_paths,
        )
        (prefix / "nginx.conf").write_text(config)
    for path in (*root.iterdir(), verifier / "nginx.conf"):
        os.chown(path, owner, group)
        path.chmod(0o700 if path == verifier else 0o600)


def check_verifier(endpoint: Path, pid: int) -> None:
    meta = endpoint.parent.lstat()
    require(
        stat.S_ISDIR(meta.st_mode)
        and stat.S_IMODE(meta.st_mode) == 0o700
        and meta.st_uid == pwd.getpwnam("kunaproxy").pw_uid,
        "verifier parent is not private",
    )
    require(not tcp_listeners(pid), "verifier exposed TCP")
    with socket.socket(socket.AF_UNIX) as peer:
        peer.settimeout(2)
        peer.connect(str(endpoint))
        credentials = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        require(struct.unpack("3i", credentials)[0] == pid, "wrong verifier socket owner")
        peer.sendall(b"GET /cache HTTP/1.0\r\n\r\n")
        with http.client.HTTPResponse(peer) as response:
            response.begin()
            require(response.status == 401, "verifier did not challenge")


def _reject_and_redact_logs(output: Path, secret_values: list[bytes]) -> None:
    leaked = False
    for log in output.glob("*.log"):
        content = log.read_bytes()
        redacted = content
        for value in secret_values:
            redacted = redacted.replace(value, b"[REDACTED FIXTURE SECRET]")
        if redacted != content:
            log.write_bytes(redacted)
            leaked = True
    if leaked:
        raise RuntimeError("credential leak detected and redacted")


def run(kuna: Path, nginx: Path, htpasswd: Path, profile: Path, output: Path) -> None:
    require(os.geteuid() == 0, "this check requires root inside an authorized guest")
    require(
        sys.platform == "linux" and os.uname().machine == "x86_64",
        "this qualification requires native Linux x86-64",
    )
    operating_system = platform.freedesktop_os_release()
    require(
        operating_system.get("ID") == "debian" and operating_system.get("VERSION_ID") == "13",
        "this qualification requires Debian 13",
    )
    require(
        os.environ.get("KUNA_ISOLATED_ACCESS_TEST") == "1",
        "explicit isolated-guest opt-in required",
    )
    marker = Path("/etc/kuna-access-qualification")
    require(
        marker.is_file() and marker.stat().st_uid == 0, "approved disposable guest marker required"
    )

    service_account, proxy_account, outsider_account = (
        pwd.getpwnam(name) for name in ("kuna", "kunaproxy", "kunaoutside")
    )
    require(
        len({0, service_account.pw_uid, proxy_account.pw_uid, outsider_account.pw_uid}) == 4,
        "three distinct unprivileged identities required",
    )
    socket_gid = grp.getgrnam("kuna-edge").gr_gid
    require(
        socket_gid in os.getgrouplist("kunaproxy", proxy_account.pw_gid),
        "proxy must have the dedicated socket group",
    )
    require(
        socket_gid not in os.getgrouplist("kunaoutside", outsider_account.pw_gid),
        "outsider must not have socket access",
    )

    output.mkdir(parents=True, exist_ok=False)
    os.chmod(output, 0o700)
    backend_process: subprocess.Popen[bytes] | None = None
    proxy_process: subprocess.Popen[bytes] | None = None
    verifier_process: subprocess.Popen[bytes] | None = None
    secret_values: list[bytes] = []
    observations: dict[str, object] = {}
    processes: list[subprocess.Popen[bytes]] = []

    with permission_workspace(processes) as root:
        root.chmod(0o711)
        store, runtime, proxy_workspace = root / "store", root / "run", root / "proxy"
        for path, uid, gid, mode in (
            (store, service_account.pw_uid, service_account.pw_gid, 0o700),
            (runtime, service_account.pw_uid, socket_gid, 0o2750),
            (proxy_workspace, proxy_account.pw_uid, proxy_account.pw_gid, 0o700),
        ):
            path.mkdir()
            os.chown(path, uid, gid)
            path.chmod(mode)

        filesystem = subprocess.check_output(
            ["findmnt", "--noheadings", "--output", "FSTYPE", "--target", str(store)], text=True
        ).strip()
        require(filesystem == "ext4", "permission qualification requires owned ext4 storage")
        data_socket = runtime / "http.sock"
        operator_socket = runtime / "operator.sock"

        ca_certificate, ca_key = proxy_workspace / "ca.crt", proxy_workspace / "ca.key"
        certificate, key = proxy_workspace / "tls.crt", proxy_workspace / "tls.key"
        issue_proxy_certificates(
            ca_certificate=ca_certificate,
            ca_key=ca_key,
            ca_subject="/CN=Kuna permission fixture CA",
            certificate=certificate,
            key=key,
        )
        secret_values.extend(path.read_bytes() for path in (ca_key, key))

        credentials: dict[str, str] = {}
        accounts = {
            role: generate_account_line(htpasswd, role, credentials, secret_values, timeout=15)
            for role in ("reader", "writer", "operator")
        }
        account_paths = {
            name: proxy_workspace / (name + ".htpasswd")
            for name in ("CACHE_ACCOUNTS", "WRITER_ACCOUNTS", "OPERATOR_ACCOUNTS")
        }
        write_account_files(account_paths, accounts)

        ports: list[int] = []
        for _ in range(2):
            with socket.socket() as reservation:
                reservation.bind(("127.0.0.1", 0))
                ports.append(reservation.getsockname()[1])
        require(ports[0] != ports[1], "distinct listener ports required")
        cache_port, operator_port = ports

        verifier = proxy_workspace / "verifier"
        check_socket = verifier / "check.sock"
        write_profiles(
            profile,
            group=proxy_account.pw_gid,
            certificate=certificate,
            key=key,
            endpoint=data_socket,
            operator_endpoint=operator_socket,
            cache_port=cache_port,
            operator_port=operator_port,
            account_paths=account_paths,
        )

        environment = {"PATH": os.defpath, "HOME": str(root), "XDG_DATA_HOME": str(root / "data")}
        try:
            with (
                (output / "backend.log").open("wb") as backend_log,
                (output / "proxy.log").open("wb") as proxy_log,
            ):
                backend_process = subprocess.Popen(
                    [
                        str(kuna),
                        str(store),
                        "--unix-socket",
                        str(data_socket),
                        "--operator-socket",
                        str(operator_socket),
                    ],
                    user=service_account.pw_uid,
                    group=service_account.pw_gid,
                    extra_groups=os.getgrouplist("kuna", service_account.pw_gid),
                    env=environment,
                    stdout=backend_log,
                    stderr=subprocess.STDOUT,
                )
                processes.append(backend_process)
                deadline = time.monotonic() + 5
                while (
                    not (data_socket.exists() and operator_socket.exists())
                    and time.monotonic() < deadline
                ):
                    require(backend_process.poll() is None, "backend exited during startup")
                    time.sleep(0.01)
                require(
                    data_socket.exists() and stat.S_ISSOCK(data_socket.stat().st_mode),
                    "Unix endpoint missing",
                )
                for unix_socket in (data_socket, operator_socket):
                    socket_metadata = unix_socket.stat()
                    require(
                        socket_metadata.st_uid == service_account.pw_uid
                        and socket_metadata.st_gid == socket_gid
                        and stat.S_IMODE(socket_metadata.st_mode) == 0o660,
                        "socket ownership or mode differs",
                    )

                def launch(prefix: Path) -> subprocess.Popen[bytes]:
                    args = [str(nginx), "-e", "stderr", "-p", str(prefix) + "/", "-c", "nginx.conf"]
                    child = subprocess.Popen(
                        args,
                        cwd=prefix,
                        user=proxy_account.pw_uid,
                        group=proxy_account.pw_gid,
                        extra_groups=os.getgrouplist("kunaproxy", proxy_account.pw_gid),
                        env=environment,
                        stdout=proxy_log,
                        stderr=subprocess.STDOUT,
                    )
                    processes.append(child)
                    return child

                verifier_process = launch(verifier)
                deadline = time.monotonic() + 5
                while True:
                    require(verifier_process.poll() is None, "verifier exited during startup")
                    try:
                        check_verifier(check_socket, verifier_process.pid)
                        break
                    except (FileNotFoundError, ConnectionRefusedError):
                        require(time.monotonic() < deadline, "verifier did not listen")
                        time.sleep(0.01)
                proxy_process = launch(proxy_workspace)
                context = ssl.create_default_context(cafile=str(ca_certificate))

                def request(
                    method: str,
                    path: str,
                    *,
                    role: str | None = None,
                    operator: bool = False,
                    body: bytes | None = None,
                ) -> tuple[int, bytes]:
                    connection = http.client.HTTPSConnection(
                        "127.0.0.1",
                        operator_port if operator else cache_port,
                        timeout=5,
                        context=context,
                    )
                    headers = {"Authorization": credentials[role]} if role is not None else {}
                    if method == "PROPFIND":
                        headers["Depth"] = "0"
                    try:
                        connection.request(method, path, body=body, headers=headers)
                        response = connection.getresponse()
                        return response.status, response.read()
                    finally:
                        connection.close()

                deadline = time.monotonic() + 5
                while True:
                    require(proxy_process.poll() is None, "gateway exited during startup")
                    try:
                        require(request("GET", "/")[0] == 401, "anonymous access must be refused")
                        break
                    except OSError:
                        require(time.monotonic() < deadline, "gateway did not listen")
                        time.sleep(0.01)

                payload = b"independent separate-identity complete value"
                object_route = "/rust-ci/v1/a/a/a/" + "a" * 64
                require(
                    request("PUT", object_route, role="writer", body=payload)[0] == 201,
                    "writer publication failed",
                )
                require(
                    request("GET", object_route, role="reader") == (200, payload),
                    "reader complete bytes differ",
                )

                role_cases = [
                    ("GET", object_route, None, False, 401),
                    ("PUT", object_route, "reader", False, 401),
                    ("GET", object_route, "operator", False, 401),
                    ("PUT", object_route, "operator", False, 401),
                    ("MKCOL", "/rust-ci/v1/", "reader", False, 401),
                    ("MKCOL", "/rust-ci/v1/", "writer", False, 405),
                    ("PROPFIND", "/rust-ci/v1/", "reader", False, 207),
                    ("GET", "/_inspect", "writer", False, 404),
                    ("GET", "/_inspect?slot=0", "operator", True, 200),
                    ("GET", "/_inspect", None, True, 401),
                    ("GET", "/_inspect", "reader", True, 401),
                    ("GET", "/_inspect", "writer", True, 401),
                    ("GET", object_route, "operator", True, 404),
                ]
                observed_roles: list[dict[str, object]] = []
                for method, route, role, operator_listener, expected_status in role_cases:
                    status, body = request(
                        method,
                        route,
                        role=role,
                        operator=operator_listener,
                        body=b"refused" if method == "PUT" else None,
                    )
                    require(status == expected_status, "role/route result differs")
                    if operator_listener and status == 200:
                        capture: object = json.loads(body)
                        if not is_record(capture):
                            raise RuntimeError("inspection did not return a record")
                        version = capture.get("schema_version")
                        require(type(version) is int and version == 4, "inspection schema differs")
                        private_values = [
                            *secret_values,
                            str(store).encode(),
                            str(runtime).encode(),
                            payload,
                            b"a" * 64,
                        ]
                        require(
                            all(value not in body for value in private_values),
                            "capture leaked a private value",
                        )
                    observed_roles.append(
                        {
                            "method": method,
                            "path": route,
                            "operator": operator_listener,
                            "role": role,
                            "status": status,
                        }
                    )

                stored = (store / ("a" * 64)).read_bytes()
                require(
                    stored[:8] == b"KUNA0001"
                    and stored[48:] == payload
                    and int.from_bytes(stored[8:16], "little") == len(payload)
                    and stored[16:48] == hashlib.sha256(payload).digest(),
                    "independent physical value differs",
                )

                denied_probes = [
                    {**permissions("kunaoutside", kind, path), "target": target}
                    for target, kind, path in (
                        ("data_socket", "socket", data_socket),
                        ("operator_socket", "socket", operator_socket),
                        ("verifier_socket", "socket", check_socket),
                        ("store", "store", store),
                        ("object", "object", store / ("a" * 64)),
                    )
                ]
                denied_probes += [
                    {**permissions("kunaproxy", kind, path), "target": kind}
                    for kind, path in (("store", store), ("object", store / ("a" * 64)))
                ]
                require(
                    all(
                        check["allowed"] is False and check["errno"] == errno.EACCES
                        for check in denied_probes
                    ),
                    "local filesystem bypass was not refused",
                )
                proxy_data_probe = permissions("kunaproxy", "socket", data_socket)
                require(proxy_data_probe["allowed"] is True, "dedicated proxy group cannot connect")
                proxy_operator_probe = permissions("kunaproxy", "socket", operator_socket)
                require(
                    proxy_operator_probe["allowed"] is True,
                    "proxy cannot connect to operator socket",
                )

                check_verifier(check_socket, verifier_process.pid)
                verifier_uid = effective_uid(verifier_process.pid)
                require(verifier_uid == proxy_account.pw_uid, "wrong verifier identity")
                backend_listeners = tcp_listeners(backend_process.pid)
                proxy_listeners = tcp_listeners(proxy_process.pid)
                backend_uid, proxy_uid = (
                    effective_uid(backend_process.pid),
                    effective_uid(proxy_process.pid),
                )
                require(
                    backend_uid == service_account.pw_uid and proxy_uid == proxy_account.pw_uid,
                    "process identities differ",
                )
                require(not backend_listeners, "backend exposed an unauthenticated TCP listener")
                require(
                    proxy_listeners == sorted(f"0100007F:{port:04X}" for port in ports),
                    "proxy listeners differ from the loopback profile",
                )

                observations = {
                    "roles": observed_roles,
                    "permission_negatives": denied_probes,
                    "proxy_socket_positive": proxy_data_probe,
                    "proxy_operator_socket_positive": proxy_operator_probe,
                    "backend_tcp_listeners": backend_listeners,
                    "proxy_tcp_listeners": proxy_listeners,
                    "physical_body_sha256": hashlib.sha256(stored[48:]).hexdigest(),
                    "socket_mode": oct(stat.S_IMODE(data_socket.stat().st_mode)),
                    "socket_gid": data_socket.stat().st_gid,
                    "operator_socket_mode": oct(stat.S_IMODE(operator_socket.stat().st_mode)),
                    "operator_socket_gid": operator_socket.stat().st_gid,
                    "expected_socket_gid": socket_gid,
                    "backend_uid": backend_uid,
                    "proxy_uid": proxy_uid,
                    "verifier_uid": verifier_uid,
                    "verifier_tcp_listeners": tcp_listeners(verifier_process.pid),
                    "process_ids": {
                        "kuna": backend_process.pid,
                        "nginx": proxy_process.pid,
                        "verifier": verifier_process.pid,
                    },
                    "outsider_uid": outsider_account.pw_uid,
                    "runtime_tls": ssl.OPENSSL_VERSION,
                    "store_filesystem": filesystem,
                    "operating_system": operating_system["PRETTY_NAME"],
                    "architecture": os.uname().machine,
                }
        finally:
            try:
                try:
                    retire(proxy_process, nginx=True)
                finally:
                    retire(verifier_process, nginx=True)
            finally:
                try:
                    retire(backend_process)
                finally:
                    _reject_and_redact_logs(output, secret_values)

    observations.update(
        {
            "completed": True,
            "processes_retired": True,
            "inputs": {
                path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                for path in (
                    kuna,
                    nginx,
                    htpasswd,
                    profile,
                    profile.with_name("verifier.conf"),
                    Path(__file__).resolve(),
                )
            },
        }
    )
    (output / "permissions.json").write_text(json.dumps(observations, indent=2) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe", nargs=2, metavar=("KIND", "PATH"))
    parser.add_argument("--kuna", type=Path)
    parser.add_argument("--nginx", type=Path)
    parser.add_argument("--htpasswd", type=Path)
    parser.add_argument("--profile", type=Path)
    parser.add_argument("--output", type=Path)
    arguments = parser.parse_args()
    if arguments.probe:
        kind, path = arguments.probe
        print(json.dumps(probe(kind, Path(path))))
        return
    for name in ("kuna", "nginx", "htpasswd", "profile", "output"):
        if not isinstance(getattr(arguments, name), Path):
            parser.error("all artifact paths and --output are required")
    run(
        arguments.kuna.resolve(),
        arguments.nginx.resolve(),
        arguments.htpasswd.resolve(),
        arguments.profile.resolve(),
        arguments.output.resolve(),
    )


if __name__ == "__main__":
    main()
