"""Check the manual trial files without starting nginx or opening the cache."""

import argparse
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

TEMPLATES = Path(__file__).resolve().parent
BINARY = TEMPLATES.parents[1] / "bin/kuna"
LIMITS = ("KUNA_ENTRIES_MAX", "KUNA_DISK_BYTES_MAX", "KUNA_CORE_POOL_BYTES_MAX")
PROXY = "/etc/kuna/proxy"


def read(path: Path) -> bytes:
    # Never follow a final link or wait on a FIFO in the proxy-owned directory.
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise SystemExit(f"{path}: expected a regular file")
        data = source.read(65537)
        if len(data) > 65536:
            raise SystemExit(f"{path}: expected at most 64 KiB")
        return data


def capacity(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for number, line in enumerate(read(path).split(b"\n"), 1):
        if not line or line.startswith(b"#"):
            continue
        name, _, value = line.partition(b"=")
        if name not in tuple(key.encode() for key in LIMITS):
            raise SystemExit(f"{path}:{number}: expected a KUNA limit assignment")
        key = name.decode()
        if key in values:
            raise SystemExit(f"{key}: remove duplicate assignment")
        if value.startswith(b"SELECT_"):
            raise SystemExit(f"{key}: replace the placeholder with a decimal integer")
        if not value.isdigit():
            raise SystemExit(f"{key}: use decimal digits without quotes, spaces or suffixes")
        values[key] = value.decode()
    for key in LIMITS:
        if key not in values:
            raise SystemExit(f"{path}: missing {key}")
    return values


def check_proxy(root: Path) -> None:
    replacements = {
        "CERTIFICATE": f"{PROXY}/tls.pem",
        "PRIVATE_KEY": f"{PROXY}/tls.key",
        "CACHE_ACCOUNTS": f"{PROXY}/cache.htpasswd",
        "WRITER_ACCOUNTS": f"{PROXY}/writers.htpasswd",
        "OPERATOR_ACCOUNTS": f"{PROXY}/operators.htpasswd",
        "CHECK_SOCKET": f"{PROXY}/verifier/check.sock",
        "UPSTREAM_SOCKET": "/run/kuna/data.sock",
        "OPERATOR_SOCKET": "/run/kuna/operator.sock",
        "CACHE_BIND": "127.0.0.1",
        "CACHE_PORT": "18443",
        "OPERATOR_BIND": "127.0.0.1",
        "OPERATOR_PORT": "19443",
    }
    for template, relative in (
        ("protected.nginx.conf", "nginx.conf"),
        ("verifier.conf", "verifier/nginx.conf"),
    ):
        path = root / PROXY[1:] / relative
        expected = read(TEMPLATES / template)
        for name, value in replacements.items():
            expected = expected.replace(f"@@{name}@@".encode(), value.encode())
        actual = read(path)
        if b"@@" in actual:
            raise SystemExit(f"{path}: replace all nginx placeholders")
        if actual != expected:
            raise SystemExit(
                f"{path}: render {template} exactly with the manual trial paths and ports"
            )


def check(root: Path, store: str, settings: str) -> int:
    for path in (store, settings):
        if not re.fullmatch(r"(?:/[a-zA-Z0-9_][a-zA-Z0-9_.-]*)+", path):
            raise SystemExit("use simple absolute paths without shell or systemd escapes")
    values = capacity(root / settings[1:])
    unit = (
        (TEMPLATES / "kuna.service")
        .read_text()
        .replace("/var/lib/kuna", store)
        .replace("/etc/kuna/capacity.env", settings)
    )
    directory = root / "etc/systemd/system"
    if read(directory / "kuna.service") != unit.encode():
        raise SystemExit(
            "kuna.service: check RequiresMountsFor, ReadWritePaths, ExecStart and EnvironmentFile against the selected template"
        )
    for name in ("kuna-verifier.service", "kuna-proxy.service"):
        if read(directory / name) != read(TEMPLATES / name):
            raise SystemExit(f"{name}: expected the unchanged manual template")

    # Only the trusted, single-line template defines options. Never execute an installed unit.
    (start,) = (line for line in unit.splitlines() if line.startswith("ExecStart="))
    arguments = start.split()[1:]
    for key, value in values.items():
        index = arguments.index("${" + key + "}")
        arguments[index] = value
    result = subprocess.run([BINARY, "--check-config", *arguments], timeout=10)
    if result.returncode:
        raise SystemExit(
            "check KUNA_ENTRIES_MAX, KUNA_DISK_BYTES_MAX and KUNA_CORE_POOL_BYTES_MAX against the capacity reference"
        )
    check_proxy(root)
    print(
        "Manual trial files match. Still check permissions, effective units, TLS and live readiness."
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", default="/var/lib/kuna")
    parser.add_argument("--capacity", default="/etc/kuna/capacity.env")
    parser.add_argument(
        "--root", type=Path, default=Path("/"), help="staged configuration tree, not a chroot"
    )
    args = parser.parse_args()
    try:
        return check(args.root, args.store, args.capacity)
    except OSError as error:
        raise SystemExit(f"{error.filename!r}: {error.strerror}. Check file and access.") from error
    except subprocess.TimeoutExpired as error:
        raise SystemExit("argument check timed out") from error


if __name__ == "__main__":
    sys.exit(main())
