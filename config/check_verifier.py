"""Read-only preconditions for the installed verifier. Exclude competing launches throughout."""

import grp
import http.client
import os
import pwd
import socket
import stat
import struct
import sys
import time
from pathlib import Path

INSTANCE = Path("/etc/kuna/proxy")
ENDPOINT = INSTANCE / "verifier/check.sock"


def prepare() -> None:
    owner = pwd.getpwnam("kunaproxy").pw_uid
    group = grp.getgrnam("kuna-edge").gr_gid
    if owner == 0 or (os.geteuid(), os.getegid()) != (owner, group):
        raise SystemExit("unexpected verifier identity")

    for path in (INSTANCE.parent, INSTANCE, ENDPOINT.parent):
        directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            meta = os.fstat(directory)
            expected = (0, 0, 0o755) if path == INSTANCE.parent else (owner, group, 0o700)
            if (meta.st_uid, meta.st_gid, stat.S_IMODE(meta.st_mode)) != expected:
                raise SystemExit("unexpected verifier directory ownership or mode")
            if {"system.posix_acl_access", "system.posix_acl_default"}.intersection(
                os.listxattr(directory)
            ):
                raise SystemExit("unexpected verifier directory ACL")
        finally:
            os.close(directory)

    # nginx -t tolerates EADDRINUSE. Refuse even a dangling link before invoking it.
    try:
        ENDPOINT.lstat()
    except FileNotFoundError:
        return
    raise SystemExit("verifier endpoint occupied")


def ready(pid: int) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_UNIX) as peer:
            peer.settimeout(1)
            try:
                peer.connect(str(ENDPOINT))
            except (FileNotFoundError, ConnectionRefusedError):
                time.sleep(0.01)
                continue
            credentials = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            if struct.unpack("3i", credentials) != (pid, os.geteuid(), os.getegid()):
                raise SystemExit("unexpected verifier peer")
            peer.sendall(b"GET /cache HTTP/1.0\r\n\r\n")
            with http.client.HTTPResponse(peer) as response:
                response.begin()
                if (
                    response.status != 401
                    or response.getheader("WWW-Authenticate") != 'Basic realm="Kuna cache"'
                ):
                    raise SystemExit("missing verifier challenge")
                return
    raise SystemExit("verifier startup timed out")


if __name__ == "__main__":
    if sys.argv[1:] == ["prepare"]:
        prepare()
    elif len(sys.argv) == 3 and sys.argv[1] == "ready":
        ready(int(sys.argv[2]))
    else:
        raise SystemExit("expected prepare or ready PID")
