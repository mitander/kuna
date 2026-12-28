"""Installed guest access checks and the unprivileged probe they execute under each identity.

This file travels with the installed observer. The checkout TLS fixture also uses issue_certificate.
"""

import argparse
import errno
import grp
import http.client
import json
import os
import pwd
import socket
import stat
import struct
import subprocess
import sys
from collections.abc import Mapping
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


def check_guest_accounts() -> None:
    service, proxy, outsider = (pwd.getpwnam(name) for name in ("kuna", "kunaproxy", "kunaoutside"))
    require(
        len({0, service.pw_uid, proxy.pw_uid, outsider.pw_uid}) == 4,
        "distinct non-root identities required",
    )
    group = grp.getgrnam("kuna-edge").gr_gid
    for account, allowed in ((proxy, True), (outsider, False)):
        require(
            (group in os.getgrouplist(account.pw_name, account.pw_gid)) == allowed,
            f"unexpected kuna-edge membership: {account.pw_name}",
        )


def denied_access(user: str, kind: str, path: Path) -> PermissionObservation:
    observed = permissions(user, kind, path)
    require(
        not observed["allowed"] and observed["errno"] == errno.EACCES,
        f"expected EACCES for {user} on {path.name if kind == 'socket' else kind}",
    )
    return observed


def check_socket_metadata(path: Path) -> None:
    meta = path.lstat()
    require(
        stat.S_ISSOCK(meta.st_mode)
        and meta.st_uid == pwd.getpwnam("kuna").pw_uid
        and meta.st_gid == grp.getgrnam("kuna-edge").gr_gid
        and stat.S_IMODE(meta.st_mode) == 0o660,
        f"socket ownership or mode differs: {path.name}",
    )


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


def check_permissions(store: Path, runtime: Path, verifier: Path) -> list[Mapping[str, object]]:
    checks: list[Mapping[str, object]] = []
    for user in ("kunaoutside", "kunaproxy"):
        checks.append(denied_access(user, "store", store))
        checks.append(denied_access(user, "object", store / ("a" * 64)))
    for name in ("data.sock", "operator.sock"):
        path = runtime / name
        check_socket_metadata(path)
        checks.append({**denied_access("kunaoutside", "socket", path), "target": name})
        proxy = permissions("kunaproxy", "socket", path)
        require(proxy["allowed"], f"proxy cannot connect to {name}")
        checks.append({**proxy, "target": name})
    for user in ("kunaoutside", "kuna"):
        checks.append({**denied_access(user, "socket", verifier), "target": verifier.name})
    return checks


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe", nargs=2, metavar=("KIND", "PATH"), required=True)
    kind, path = parser.parse_args().probe
    print(json.dumps(probe(kind, Path(path))))
