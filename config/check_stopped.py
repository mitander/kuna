"""Observe a manual stop from the Debian host. Never stop services or remove names."""

import argparse
import grp
import os
import pwd
import re
import socket
import stat
import struct
import subprocess
import sys
from contextlib import ExitStack
from dataclasses import dataclass
from itertools import chain
from pathlib import Path

BACKEND = "kuna.service"
VERIFIER = "kuna-verifier.service"
PROXY = "kuna-proxy.service"
UNITS = (PROXY, VERIFIER, BACKEND)
SLICE = Path("/sys/fs/cgroup/system.slice")
RUNTIME = Path("/run/kuna")
PRIVATE = Path("/etc/kuna/proxy/verifier")
PROC = Path("/proc")
PORTS = (18443, 19443)
Identity = tuple[int, int]


class Incomplete(Exception):
    """The observation cannot establish ownership."""


class Transient(Incomplete):
    """The process snapshot changed while being read."""


class Blocked(Exception):
    """A resource is still occupied."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise Incomplete(message)


def command(*args: str) -> str:
    result = subprocess.run(args, capture_output=True, timeout=10, env={"LC_ALL": "C"})
    require(not result.returncode and not result.stderr, f"{args[0]} observation failed")
    return result.stdout.decode("ascii")


@dataclass(frozen=True)
class Unit:
    pid: int
    invocation: str
    group: str


def units(live: dict[str, Unit] | None = None) -> dict[str, Unit]:
    names = "Id,LoadState,ActiveState,MainPID,InvocationID,ControlGroup"
    result: dict[str, Unit] = {}
    for name in UNITS:
        rows = command(
            "/usr/bin/systemctl", "show", "--all", f"--property={names}", name
        ).splitlines()
        values = dict(row.split("=", 1) for row in rows)
        require(
            len(rows) == len(values) and set(values) == set(names.split(",")),
            f"{name}: missing or duplicate property",
        )
        require(values["Id"] == name and values["LoadState"] == "loaded", f"{name}: not loaded")
        require(values["MainPID"].isdecimal(), f"{name}: missing MainPID")
        state = values["ActiveState"]
        unit = Unit(int(values["MainPID"]), values["InvocationID"], values["ControlGroup"])
        if live is None:
            require(state == "active" and unit.pid > 0, f"{name}: need a running service")
            require(
                bool(re.fullmatch("[0-9a-f]{32}", unit.invocation))
                and int(unit.invocation, 16) != 0,
                f"{name}: missing invocation",
            )
            require(unit.group == f"/system.slice/{name}", f"{name}: unexpected cgroup")
        else:
            require(
                unit.invocation in ("", live[name].invocation)
                and unit.group in ("", live[name].group)
                and unit.pid in (0, live[name].pid),
                f"{name}: different invocation, PID or cgroup",
            )
            if unit.pid or state not in ("inactive", "failed"):
                raise Blocked(f"{name}: {state}, MainPID={unit.pid}")
        result[name] = unit
    if live is None:
        require(
            len({u.pid for u in result.values()})
            == len({u.invocation for u in result.values()})
            == 3,
            "ambiguous service identities",
        )
    return result


def check_groups() -> None:
    (SLICE / "cgroup.controllers").read_bytes()
    groups = os.listdir(SLICE)
    for name in UNITS:
        if name in groups:
            rows = (SLICE / name / "cgroup.events").read_text().splitlines()
            flags = [row for row in rows if row.startswith("populated")]
            if flags == ["populated 1"]:
                raise Blocked(f"{name}: live descendants (populated 1)")
            require(flags == ["populated 0"], f"{name}: unknown cgroup population")


def identity(meta: os.stat_result) -> Identity:
    return meta.st_dev, meta.st_ino


def device(value: str) -> int:
    major, minor = value.split(":")
    return os.makedev(int(major, 16), int(minor, 16))


def check_lock(store: Identity, backend: int | None) -> None:
    found = False
    for row in (PROC / "locks").read_text().splitlines():
        fields = row.split()
        require(len(fields) >= 8, "short /proc/locks row")
        dev, inode = fields[-3].rsplit(":", 1)
        if (device(dev), int(inode)) == store:
            pid = int(fields[-4])
            if pid != backend:
                raise Blocked(f"store lock held or requested by PID {pid}")
            require(
                not found
                and fields[1:4] == ["FLOCK", "ADVISORY", "WRITE"]
                and fields[-2:] == ["0", "EOF"],
                "unexpected store lock",
            )
            found = True
    require(found == (backend is not None), "missing backend store lock")


def check_binding(number: int, path: Path, pinned: os.stat_result) -> None:
    """Ask Linux for the filesystem object bound to this exact kernel socket number."""
    # linux/{netlink,sock_diag,unix_diag}.h: SOCK_DIAG_BY_FAMILY, NLM_F_REQUEST,
    # UDIAG_SHOW_VFS and no cookie filter. A pathname in /proc/net/unix survives unlink.
    require(0 < number <= 0xFFFFFFFF, f"{path}: ambiguous socket number")
    request = struct.pack(
        "=IHHIIBBHIIIII",
        40,
        20,
        1,
        1,
        0,
        socket.AF_UNIX,
        0,
        0,
        0xFFFFFFFF,
        number,
        2,
        0xFFFFFFFF,
        0xFFFFFFFF,
    )
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 4) as diag:
        diag.settimeout(3)
        diag.sendto(request, (0, 0))
        reply, sender = diag.recvfrom(4096)
    require(sender == (0, 0) and len(reply) >= 32, f"{path}: missing socket diagnostics")
    length, kind, flags, sequence, _, family, transport, state, _, inode = struct.unpack_from(
        "=IHHIIBBBBI", reply
    )
    require(
        (length, kind, flags, sequence, family, transport, state, inode)
        == (len(reply), 20, 0, 1, socket.AF_UNIX, socket.SOCK_STREAM, 10, number),
        f"{path}: invalid listener diagnostics",
    )
    offset = 32
    bound = None
    while offset < length:
        require(length - offset >= 4, f"{path}: truncated socket attribute")
        size, attribute = struct.unpack_from("=HH", reply, offset)
        require(4 <= size <= length - offset, f"{path}: invalid socket attribute")
        if attribute == 1:  # UNIX_DIAG_VFS reports a 32-bit inode and kernel dev_t.
            require(size == 12 and bound is None, f"{path}: ambiguous binding")
            ino, dev = struct.unpack_from("=II", reply, offset + 4)
            bound = (os.makedev(dev >> 20, dev & 0xFFFFF), ino)
        offset += (size + 3) & ~3
    require(
        offset == length and bound == identity(pinned),
        f"{path}: listener does not match pinned name",
    )


def listeners(
    endpoints: dict[Path, int], gateway: int | None, pins: dict[Path, int]
) -> dict[int, int]:
    """Map kernel socket numbers (not filesystem inodes) to required listener PIDs."""
    expected: dict[int, int] = {}
    rows = (PROC / "net/unix").read_bytes().splitlines()
    require(
        bool(rows) and rows[0].split() == b"Num RefCount Protocol Flags Type St Inode Path".split(),
        "missing Unix socket table",
    )
    for row in rows[1:]:
        fields = row.split(maxsplit=7)
        require(len(fields) >= 7, "short Unix socket row")
        if len(fields) == 8:
            path = Path(os.fsdecode(fields[7]))
            if path in endpoints:
                number = int(fields[6])
                if gateway is None or fields[3:6] != [b"00010000", b"0001", b"01"]:
                    raise Blocked(f"{path}: kernel socket {number} still present")
                require(
                    endpoints[path] > 0 and number not in expected, f"{path}: ambiguous listener"
                )
                check_binding(number, path, os.fstat(pins[path]))
                expected[number] = endpoints[path]
                endpoints[path] = 0
    if gateway is not None:
        require(not any(endpoints.values()), "missing Unix listener")

    ports = set(PORTS)
    for table in ("tcp", "tcp6"):
        rows_tcp = (PROC / "net" / table).read_text().splitlines()
        require(
            bool(rows_tcp) and "local_address" in rows_tcp[0] and "inode" in rows_tcp[0],
            f"missing {table} table",
        )
        for row_tcp in rows_tcp[1:]:
            entry = row_tcp.split()
            require(len(entry) >= 10, f"short {table} row")
            address, port_hex = entry[1].split(":")
            port, number = int(port_hex, 16), int(entry[9])
            # TIME_WAIT has no process owner after an authenticated request.
            if port not in PORTS or (entry[3] == "06" and not number):
                continue
            if gateway is None or port not in ports or address != "0100007F" or entry[3] != "0A":
                raise Blocked(f"TCP port {port}: competing or active socket {number}")
            require(number > 0 and number not in expected, f"TCP port {port}: ambiguous listener")
            ports.remove(port)
            expected[number] = gateway
    require(gateway is None or not ports, "missing gateway listener")
    for port in PORTS:
        if command("/usr/bin/ss", "-HntB", "sport", "=", f":{port}").strip():
            raise Blocked(f"TCP port {port}: bound inactive socket")
    return expected


def check_task(
    task: Path,
    store: Path,
    files: set[Identity],
    pins: set[int],
    allowed: int | None,
    sockets: dict[int, int],
    seen: set[int],
) -> None:
    pid = int(task.parent.parent.name)
    owner = f"PID {pid} TID {task.name}"
    # Inspect as we iterate. Exhausting scandir closes its own descriptor in /proc/self/fd.
    with os.scandir(task / "fd") as entries:
        descriptors = (
            Path(entry.path)
            for entry in entries
            if pid != os.getpid() or int(entry.name) not in pins
        )
        for path in chain((task / "cwd", task / "root"), descriptors):
            target = os.readlink(path)
            meta = path.stat()
            if (
                stat.S_ISSOCK(meta.st_mode)
                and meta.st_ino in sockets
                and target == f"socket:[{meta.st_ino}]"
            ):
                if sockets[meta.st_ino] != pid:
                    raise Blocked(f"{owner} {path.name}: unexpected listener owner")
                seen.add(meta.st_ino)
            if pid != allowed and (
                identity(meta) in files
                or target.startswith(f"{store}/")
                or target == f"{store} (deleted)"
            ):
                raise Blocked(f"{owner} {path.parent.name}/{path.name} holds store or endpoint")
    if pid != allowed:
        with (task / "maps").open("rb") as mappings:
            for row in mappings:
                fields = row.split(maxsplit=5)
                require(len(fields) >= 5, f"{owner}: incomplete mappings")
                if (device(fields[3].decode()), int(fields[4])) in files or (
                    len(fields) == 6 and fields[5].startswith(os.fsencode(store) + b"/")
                ):
                    raise Blocked(f"{owner} maps a store file")


def _process_identity(proc: Path) -> tuple[set[int], int]:
    status = (proc / "status").read_bytes()
    require(status.endswith(b"\n"), f"{proc}/status: unterminated record")
    fields: dict[bytes, list[int]] = {}
    for row in status.split(b"\n"):
        name, separator, value = row.partition(b":")
        if name not in (b"Uid", b"PPid"):
            continue
        numbers = value.split()
        require(
            bool(separator)
            and name not in fields
            and len(numbers) == (4 if name == b"Uid" else 1)
            and all(number.isdigit() for number in numbers),
            f"{proc}/status: invalid or duplicate {name.decode()}",
        )
        fields[name] = [int(number) for number in numbers]
    require(len(fields) == 2, f"{proc}/status: missing Uid or PPid")
    return set(fields[b"Uid"]), fields[b"PPid"][0]


def check_processes(
    store: Path,
    files: set[Identity],
    pins: set[int],
    owners: dict[int, int],
    service_users: set[int],
    backend: int | None,
    sockets: dict[int, int],
) -> None:
    seen: set[int] = set()
    processes = {int(name) for name in os.listdir(PROC) if name.isdecimal()}
    require({1, os.getpid(), *owners} <= processes, "incomplete process listing")
    for pid in sorted(processes):
        proc = PROC / str(pid)
        users, parent = _process_identity(proc)
        if pid in owners:
            require(users == {owners[pid]}, f"PID {pid}: unexpected service identity")
        elif users & service_users or parent in owners:
            raise Blocked(f"PID {pid}: unaccounted service process or child")
        tasks = os.listdir(proc / "task")
        require(
            str(pid) in tasks and all(tid.isdecimal() for tid in tasks),
            f"PID {pid}: incomplete task listing",
        )
        for tid in tasks:
            check_task(proc / "task" / tid, store, files, pins, backend, sockets, seen)
        if set(tasks) != set(os.listdir(proc / "task")):
            raise Transient(f"PID {pid}: task list changed")
    if processes != {int(name) for name in os.listdir(PROC) if name.isdecimal()}:
        raise Transient("process list changed")
    require(seen == sockets.keys(), "missing listener owner")


def host_view() -> None:
    require(sys.platform == "linux" and os.geteuid() == 0, "run as root on the Linux host")
    # A container's PID 1 can share all the caller's namespaces. Check the initial
    # namespace identities too (Linux proc_ns.h). Network and mount numbers vary by kernel.
    for name, inode in (("pid", 0xEFFFFFFC), ("user", 0xEFFFFFFD), ("cgroup", 0xEFFFFFFB)):
        require((PROC / f"self/ns/{name}").stat().st_ino == inode, f"restricted {name} namespace")
    for name in ("pid", "net", "user", "cgroup", "mnt"):
        require(
            (PROC / f"self/ns/{name}").samefile(PROC / f"1/ns/{name}"),
            f"not in PID 1's {name} namespace",
        )
    mounts = [row.split() for row in (PROC / "self/mountinfo").read_bytes().splitlines()]
    require(all(len(row) >= 10 for row in mounts), "short mount record")
    proc = [row for row in mounts if row[4] == b"/proc"]
    require(
        len(proc) == 1
        and proc[0][3] == b"/"
        and proc[0][-3] == b"proc"
        and b"hidepid" not in proc[0][-1],
        "restricted or missing host /proc",
    )
    require(
        not any(
            row[4].startswith(b"/proc/")
            and (
                row[4].split(b"/")[2].isdigit()
                or row[4].split(b"/")[2] in (b"locks", b"net", b"self")
            )
            for row in mounts
        ),
        "masked process or resource table",
    )
    require(
        any(
            row[4] == b"/sys/fs/cgroup" and row[3] == b"/" and row[-3] == b"cgroup2"
            for row in mounts
        ),
        "need host cgroup v2",
    )


@dataclass(frozen=True)
class Session:
    store: Path
    live: dict[str, Unit]
    users: dict[str, int]
    pins: dict[Path, int]
    entries: dict[Path, os.stat_result]

    def observe(self, *, running: bool) -> None:
        owners = {unit.pid: self.users[name] for name, unit in self.live.items()} if running else {}
        backend = self.live[BACKEND].pid if running else None
        gateway = self.live[PROXY].pid if running else None
        endpoints = {
            path: self.live[VERIFIER if path.parent == PRIVATE else BACKEND].pid
            for path in self.pins
            if path != self.store
        }
        store_id = identity(os.fstat(self.pins[self.store]))
        check_lock(store_id, backend)
        sockets = listeners(endpoints, gateway, self.pins)
        files = {identity(os.fstat(fd)) for fd in self.pins.values()}
        files.update(identity(path.lstat()) for path in self.store.iterdir())
        check_processes(
            self.store,
            files,
            set(self.pins.values()),
            owners,
            set(self.users.values()),
            backend,
            sockets,
        )
        self.check_names(running=running)

    def check_names(self, *, running: bool) -> None:
        require(
            os.path.samestat(self.store.lstat(), os.fstat(self.pins[self.store])),
            "store identity changed",
        )
        current = inventory()
        for path, meta in current.items():
            require(path in self.entries, f"unexpected entry in {path.parent}")
            original = self.entries[path]
            require(
                os.path.samestat(meta, original)
                and (meta.st_mode, meta.st_uid, meta.st_gid)
                == (original.st_mode, original.st_uid, original.st_gid),
                f"{path}: replaced or changed",
            )
        missing = self.entries.keys() - current.keys()
        require(
            not missing or (not running and missing <= {*self.pins, PRIVATE / "nginx.pid"}),
            "unexpected missing runtime entry",
        )

    def stopped(self) -> None:
        host_view()
        self.check_names(running=False)
        before = units(self.live)
        check_groups()
        self.observe(running=False)
        check_groups()
        require(before == units(self.live), "unit state changed during check")


def inventory() -> dict[Path, os.stat_result]:
    return {
        path: path.lstat() for parent in (RUNTIME, PRIVATE) for path in (parent, *parent.iterdir())
    }


def capture(stack: ExitStack, store: Path, backend_pid: int) -> Session:
    host_view()
    live = units()
    require(live[BACKEND].pid == backend_pid, "readiness PID differs from kuna.service")
    for name, unit in live.items():
        require(
            (SLICE / name / "cgroup.procs").read_text().split() == [str(unit.pid)],
            f"{name}: unexpected cgroup membership",
        )
    users = {
        name: pwd.getpwnam("kuna" if name == BACKEND else "kunaproxy").pw_uid for name in UNITS
    }
    require(len({0, *users.values()}) == 3, "expected distinct non-root services")
    group = grp.getgrnam("kuna-edge").gr_gid
    require(
        store.resolve(strict=True) == store and stat.S_ISDIR(store.lstat().st_mode),
        "use an absolute real store directory",
    )
    for path, uid, mode in ((RUNTIME, users[BACKEND], 0o2750), (PRIVATE, users[VERIFIER], 0o700)):
        meta = path.lstat()
        require(
            path.resolve(strict=True) == path
            and (meta.st_mode, meta.st_uid, meta.st_gid) == (stat.S_IFDIR | mode, uid, group),
            f"{path}: unexpected directory",
        )
    entries = inventory()
    pins: dict[Path, int] = {}
    # Keep the original inodes allocated across the stop, even if nginx unlinks its socket.
    for path in (store, RUNTIME / "data.sock", RUNTIME / "operator.sock", PRIVATE / "check.sock"):
        fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
        stack.callback(os.close, fd)
        pins[path] = fd
        if path != store:
            uid, mode = (
                (users[VERIFIER], 0o666) if path.parent == PRIVATE else (users[BACKEND], 0o660)
            )
            meta = entries[path]
            require(
                os.path.samestat(meta, os.fstat(fd))
                and (meta.st_mode, meta.st_uid, meta.st_gid) == (stat.S_IFSOCK | mode, uid, group),
                f"{path}: unexpected socket",
            )
    for path, meta in entries.items():
        if path in pins or path in (RUNTIME, PRIVATE):
            continue
        require(
            path.parent == PRIVATE
            and (
                (path.name in ("nginx.pid", "nginx.conf") and stat.S_ISREG(meta.st_mode))
                or (
                    path.name
                    in ("client_body", "proxy_temp", "fastcgi_temp", "uwsgi_temp", "scgi_temp")
                    and stat.S_ISDIR(meta.st_mode)
                )
            ),
            f"unexpected entry in {path.parent}",
        )
    session = Session(store, live, users, pins, entries)
    session.observe(running=True)
    require(units() == live, "invocation changed during capture")
    return session


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", required=True, type=Path)
    parser.add_argument(
        "--backend-pid", required=True, type=int, help="process_id from protected readiness"
    )
    args = parser.parse_args()
    with ExitStack() as stack:
        session = None
        status = 2
        while True:
            try:
                if session is None:
                    session = capture(stack, args.store, args.backend_pid)
                    for name, unit in session.live.items():
                        print(name, unit)
                    for path, fd in session.pins.items():
                        print(path, "device, inode:", identity(os.fstat(fd)))
                    print(
                        "Live owners matched. Keep exclusive control. Stop all three units in another terminal.",
                        flush=True,
                    )
                if input("After the stop, type check (anything else aborts): ") != "check":
                    return status
                session.stopped()
                print(
                    "No remaining owners observed. Only matched retired sockets may be removed under continued exclusive control."
                )
                return 0
            except EOFError:
                return status
            except Blocked as error:
                print(
                    f"BLOCKED: {error}. Account for this owner. Leave all paths untouched.",
                    file=sys.stderr,
                )
                status = 1
            except (Incomplete, OSError, KeyError, ValueError, subprocess.TimeoutExpired) as error:
                reason = error if isinstance(error, Incomplete) else type(error).__name__
                if isinstance(error, OSError):
                    reason = f"{error.filename!r}: {error.strerror}"
                print(
                    f"INCOMPLETE: {reason}. Check host visibility and launch history. Leave all paths untouched.",
                    file=sys.stderr,
                )
                # An observed contradiction must not become a pass if the evidence disappears.
                if not isinstance(error, (OSError, subprocess.TimeoutExpired, Transient)):
                    return 2
                status = 2
            if session is None:
                return status
            print(
                "Retry only for this same stop. Abort if launch history is uncertain.", flush=True
            )


if __name__ == "__main__":
    sys.exit(main())
