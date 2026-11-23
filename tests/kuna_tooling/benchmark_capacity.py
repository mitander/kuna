"""Opt-in sustained standalone trial. The plan supplies requests and live observations decide success."""

import hashlib
import http.client
import os
import platform
import re
import signal
import socket
import subprocess
import time
from dataclasses import dataclass, replace
from pathlib import Path
from types import FrameType

from kuna_tooling.benchmark_capacity_evidence import (
    Workload,
    check_plan,
    check_resources,
    check_windows,
)
from kuna_tooling.benchmark_capacity_fixture import (
    Operation,
    ProtectedRoute,
    Value,
    Window,
    inspection,
    profile,
    require_store,
)
from kuna_tooling.benchmark_steady import (
    OFFER_INTERVAL_SECONDS,
    Pressure,
    Work,
    check_body_digests,
    check_operations,
    protected_inspection_seconds,
    steady,
)
from kuna_tooling.benchmark_workload import bounded_connection
from kuna_tooling.evidence_json import array, count, number, object_record, require
from kuna_tooling.measurement import ProcessUsage, measurement_identity, process_usage, write_json
from kuna_tooling.protected_access import CONFIG, ProtectedNginx
from kuna_tooling.server import Daemon, object_path

MIB = 1024**2
GIB = 1024**3


def workload(pressure: Pressure) -> Workload:
    sizes = [8 * MIB] * 124 + [MIB, 65536, 4096] if pressure == "byte" else [65536] * 256
    seed = [Value(i, size) for i, size in enumerate(sizes)]
    mix = (8 * MIB, 8 * MIB, 8 * MIB, MIB) if pressure == "byte" else (4096, 65536, MIB)
    arrivals = [Value(1000 + i, mix[i % len(mix)]) for i in range(200)]
    history = seed + arrivals
    plan: list[Work] = []
    for i, new in enumerate(arrivals, len(seed)):
        a, b = history[i - 4], history[i - 5]
        plan.extend(
            [
                ("GET", a),
                ("GET", b),
                ("PUT", new),
                ("PUT", replace(history[i - 8], version=1)),
                ("GET", a),
                ("GET", b),
            ]
        )
    # The last eight arrivals haven't reached their replacement turn when offers stop.
    return seed, plan, [replace(v, version=1) for v in arrivals[-16:-8]] + arrivals[-8:]


def save_workload_plan(path: Path, workloads: dict[Pressure, Workload]) -> str:
    """Record the declared workload before offers, separately from observed requests."""

    def request(method: str, value: Value) -> dict[str, object]:
        return {
            "method": method,
            "index": value.index,
            "key": value.key,
            "body_bytes": value.size_bytes,
            "version": value.version,
        }

    windows: dict[Pressure, dict[str, list[dict[str, object]]]] = {}
    for pressure, (seed, plan, retained) in workloads.items():
        windows[pressure] = {
            "population": [request("PUT", value) for value in seed],
            "steady": [
                {
                    **request(method, value),
                    "sequence": i,
                    "scheduled_seconds": i * OFFER_INTERVAL_SECONDS,
                }
                for i, (method, value) in enumerate(plan)
            ],
            "retention": [request("GET", value) for value in retained],
        }
    write_json(
        path,
        {
            "body_recipe": "SHAKE-256 over ASCII standalone-v1/{index}/{version}, truncated to body_bytes",
            "windows": windows,
        },
    )
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inventory(daemon: Daemon, deadline: float) -> tuple[dict[str, object], int, int, int]:
    """Count only live entries and their charges, across pages at one Core event position."""
    while time.monotonic() < deadline:
        first = inspection(daemon)
        position = count(object_record(first["core"])["event_position"])
        live = charged = temporary = 0
        for slot in range(0, 256, 16):
            core = object_record((inspection(daemon, slot) if slot else first)["core"])
            if count(core["event_position"]) != position:
                break
            entries = [object_record(v) for v in array(core["entries"])]
            require(
                [v["slot"] for v in entries] == list(range(slot, slot + 16))
                and core["next_slot"] == (slot + 16 if slot < 240 else None),
                "incomplete capacity inventory",
            )
            for v in entries:
                if v["state"] == "live":
                    live += 1
                    charged += count(v["body_bytes"]) + 48
                elif v["state"] != "free":
                    temporary += 1
        else:
            if time.monotonic() <= deadline:
                return first, live, charged, temporary
    raise RuntimeError("could not sample a consistent entry inventory in time")


def quiet(daemon: Daemon, deadline: float | None = None) -> None:
    deadline = time.monotonic() + 5 if deadline is None else deadline
    while time.monotonic() < deadline:
        record, _, charged, temporary = inventory(daemon, deadline)
        core, engine = object_record(record["core"]), object_record(record["engine"])
        owners = (
            engine["operations"],
            engine["namespace_owners"],
            core["uploads"],
            core["readers"],
            record["connections"],
        )
        if (
            not temporary
            and core["stored_bytes"] == charged
            and core["reserved_bytes"] == 0
            and engine["pressure_admission"] is None
            and engine["available"] == engine["buffers_available"] == 8
            and engine["retired"] == record["close_debt"] == 0
            and core["transfers_truncated"] is False
            and all(array(slots) == [None] * 16 for slots in owners)
            and not any(daemon.root.glob(".upload-*"))
        ):
            return
        time.sleep(0.01)
    raise RuntimeError("temporary files, owners or charges did not settle within five seconds")


def resources(
    daemon: Daemon, proxy: ProtectedNginx, *, population: bool = False
) -> dict[str, object]:
    processes: dict[str, ProcessUsage] = {}
    for name, process in (("kuna", daemon.process), ("nginx", proxy.process)):
        if process is None or process.poll() is not None:
            raise RuntimeError(f"lost owned {name} process")
        pid = process.pid
        require(
            not Path(f"/proc/{pid}/task/{pid}/children").read_text().split(),
            "unmeasured child process",
        )
        processes[name] = process_usage(pid)
    fs = os.statvfs(daemon.root)
    free = fs.f_bavail * fs.f_frsize
    row: dict[str, object] = {
        "time": time.monotonic(),
        "processes": processes,
        "cpu": sum(p["cpu_seconds"] for p in processes.values()),
        "free_bytes": free,
        "free_inodes": fs.f_favail,
    }
    check_resources(row, population=population)
    return row


def sample(
    daemon: Daemon, proxy: ProtectedNginx, pressure: Pressure, due: float, initial_cpu: float
) -> dict[str, object]:
    row = resources(daemon, proxy)
    require(number(row["cpu"]) - initial_cpu <= 900, "steady service CPU exceeded 1.5 cores")
    # The next round starts with two reads. Finish the boundary sample before its first write.
    _, entries, charged, _ = inventory(daemon, due + 1)
    require(
        charged * 10 >= 9 * GIB if pressure == "byte" else entries >= 244,
        "insufficient steady occupancy",
    )
    if daemon.process is None:
        raise RuntimeError("lost owned daemon before protected inspection")
    elapsed = protected_inspection_seconds(proxy, daemon.process.pid, due)
    return {**row, "live_entries": entries, "live_bytes": charged, "operator_seconds": elapsed}


@dataclass(frozen=True)
class LoopbackObserver:
    daemon: Daemon
    proxy: ProtectedNginx

    def resources(self) -> dict[str, object]:
        return resources(self.daemon, self.proxy)

    def sample(self, pressure: Pressure, due: float, initial_cpu: float) -> dict[str, object]:
        return sample(self.daemon, self.proxy, pressure, due, initial_cpu)

    def observe_replacement_offer(self, key: str, deadline: float) -> None:
        require(
            time.monotonic() < deadline and (self.daemon.root / key).is_file(),
            "replacement target missing at offer",
        )

    def quiet(self, deadline: float) -> None:
        quiet(self.daemon, deadline)


def populate(window: Window, values: list[Value]) -> None:
    for start in range(0, len(values), 4):
        window.batch([("PUT", v) for v in values[start : start + 4]], 4)


def send_prefix(
    conn: http.client.HTTPConnection, proxy: ProtectedRoute, v: Value, prefix: bytes
) -> None:
    conn.putrequest("PUT", object_path(v.key))
    conn.putheader("Authorization", proxy.authorization("writer"))
    conn.putheader("Content-Length", str(v.size_bytes))
    conn.endheaders(prefix)


def partial_put(
    daemon: Daemon, proxy: ProtectedRoute, value: Value, *, obstruct: bool
) -> dict[str, object]:
    quiet(daemon)
    prefix = value.payload()[:7]
    charge = value.size_bytes + 48
    mode = daemon.root.stat().st_mode & 0o777
    try:
        with bounded_connection(proxy.connection(), 5) as conn:
            send_prefix(conn, proxy, value, prefix)
            deadline = time.monotonic() + 2
            while True:
                paths = list(daemon.root.glob(".upload-*"))
                if len(paths) == 1 and paths[0].stat().st_size >= 48 + len(prefix):
                    break
                require(time.monotonic() < deadline, "partial PUT did not reach storage")
                time.sleep(0.005)
            private = paths[0]
            with private.open("rb") as f:
                f.seek(48)
                require(f.read(len(prefix)) == prefix, "wrong private prefix")
            before = inspection(daemon)
            require(
                object_record(before["core"])["reserved_bytes"] == charge,
                "missing full private reservation",
            )
            if obstruct:
                # Deny unlink in this fixture-owned directory without ever moving the inode.
                # The unprivileged daemon still owns its open writable file.
                daemon.root.chmod(mode & ~0o222)
        result: dict[str, object] = {
            "reserved_bytes": charge,
            "prefix_sha256": hashlib.sha256(prefix).hexdigest(),
        }
        if obstruct:
            deadline = time.monotonic() + 2
            while True:
                failed = inspection(daemon)
                if count(failed["io_failure_count"]) > count(before["io_failure_count"]):
                    break
                require(time.monotonic() < deadline, "private unlink failure not observed")
                time.sleep(0.01)
            live = sum(p.stat().st_size for p in daemon.root.iterdir() if len(p.name) == 64)
            core = object_record(failed["core"])
            require(
                core["reserved_bytes"] == 0 and core["stored_bytes"] == live + charge,
                "failed unlink released charge",
            )
            result.update(
                before_failures=before["io_failure_count"],
                failures=failed["io_failure_count"],
                stored_bytes=core["stored_bytes"],
                live_bytes=live,
            )
    finally:
        if obstruct:
            daemon.root.chmod(mode)
    started = time.monotonic()
    while any(daemon.root.glob(".upload-*")):
        require(time.monotonic() - started < 5, "private prefix did not retire without traffic")
        time.sleep(0.01)
    quiet(daemon, started + 5)
    result["settlement_seconds"] = time.monotonic() - started
    return result


def faults(
    daemon: Daemon, window: Window, expected: dict[str, Value], record: dict[str, object]
) -> None:
    proxy = window.proxy
    if daemon.process is None:
        raise RuntimeError("missing fault target")
    process = daemon.process

    def healthy(method: str, value: Value) -> None:
        window.batch([(method, value)], 1)
        if method == "PUT":
            expected[value.key] = value

    old = Value(9000, 8 * MIB)
    new = replace(old, version=1)
    healthy("PUT", old)
    path = daemon.root / old.key
    inode = path.stat()
    headers = {"Authorization": proxy.authorization("reader")}
    with bounded_connection(proxy.connection(), 5) as conn:
        if conn.sock is None:
            raise RuntimeError("no protected reader socket")
        conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 262144)
        conn.request("GET", object_path(old.key), headers=headers)
        with conn.getresponse() as response:
            require(response.status == 200, "pin did not start")
            healthy("PUT", new)
            require(not os.path.samestat(inode, path.stat()), "replacement did not change inode")
            for fd in Path(f"/proc/{process.pid}/fd").iterdir():
                try:
                    stat = fd.stat()
                except FileNotFoundError:
                    continue
                if os.path.samestat(inode, stat) and stat.st_nlink == 0:
                    break
            else:
                raise RuntimeError("old inode no longer pinned")
            require(
                stat.st_blocks * 512 >= stat.st_size == old.size_bytes + 48, "lost pinned blocks"
            )
            readers = array(object_record(inspection(daemon)["core"])["readers"])
            require(
                sum(r is not None for r in readers) == 1, "old reader retired before observation"
            )
            require(
                response.read(old.size_bytes + 1) == old.payload() and response.length in (None, 0),
                "wrong pinned body",
            )
            record["pinned_allocated_bytes"] = stat.st_blocks * 512
    healthy("GET", new)
    with bounded_connection(proxy.connection(), 5) as conn:
        conn.request("GET", object_path(new.key), headers=headers)
        with conn.getresponse() as response:
            require(
                response.status == 200 and response.read(65536) == new.payload()[:65536],
                "wrong partial GET",
            )
    quiet(daemon)
    for i, obstruct in enumerate((False, True)):
        record["failed_cleanup" if obstruct else "partial_put"] = partial_put(
            daemon, proxy, Value(9010 + i, 8 * MIB), obstruct=obstruct
        )

    try:
        process.send_signal(signal.SIGSTOP)
        deadline = time.monotonic() + 1
        while Path(f"/proc/{process.pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "T":
            require(time.monotonic() < deadline, "owned daemon did not pause")
            time.sleep(0.005)
        stalled = window.operation(("GET", new))
        record["paused_get"] = stalled
        require(
            stalled["status"] == 504 and stalled["elapsed_ms"] <= 5000, "paused request not bounded"
        )
    finally:
        process.send_signal(signal.SIGCONT)
    quiet(daemon)
    corrupt = Value(9002, 4096)
    healthy("PUT", corrupt)
    with (daemon.root / corrupt.key).open("r+b") as f:
        f.seek(48)
        f.write(bytes([corrupt.payload()[0] ^ 1]))
    rejected = window.operation(("GET", corrupt))
    record["corrupt_get"] = rejected
    require(
        rejected["status"] == 500 and rejected["elapsed_ms"] <= 5000,
        "corrupt body was not rejected before success",
    )
    repaired = replace(corrupt, version=1)
    healthy("PUT", repaired)
    healthy("GET", repaired)
    fresh = Value(9005, 65536)
    healthy("PUT", fresh)
    healthy("GET", fresh)
    quiet(daemon)


def multi_victim(
    daemon: Daemon, proxy: ProtectedNginx, deadline: float, record: dict[str, object]
) -> None:
    # A 4-MiB charge per seed fills both limits. An 8-MiB body needs three victims, not two.
    seed = [Value(20000 + i, 4 * MIB - 48) for i in range(256)]
    expected = {v.key: v for v in seed}
    ops: list[Operation] = []
    record["operations"] = ops
    window = Window(proxy, "multi-victim", deadline, ops)
    populate(window, seed)
    quiet(daemon)
    before = require_store(daemon.root, expected)
    resources(daemon, proxy)
    require(before["metadata_records"] == 256 and before["charged_bytes"] == GIB, "store not full")
    value = Value(21000, 8 * MIB)
    body = value.payload()
    with bounded_connection(proxy.connection(), 5) as conn:
        send_prefix(conn, proxy, value, body[:7])
        until = time.monotonic() + 2
        while not any(daemon.root.glob(".upload-*")):
            require(time.monotonic() < until, "multi-victim reservation not reached")
            time.sleep(0.005)
        core = object_record(inspection(daemon)["core"])
        names = [p for p in daemon.root.iterdir() if p.name in expected]
        require(
            len(names) == 253
            and sum(p.stat().st_size for p in names) == 253 * 4 * MIB
            and core["reserved_bytes"] == len(body) + 48
            and core["stored_bytes"] == 253 * 4 * MIB,
            "incorrect multi-victim reservation",
        )
        conn.send(body[7:])
        with conn.getresponse() as response:
            require(
                response.status == 201 and response.read(1) == b"" and response.length in (None, 0),
                "multi-victim PUT failed",
            )
    window.batch([("GET", value)], 1)
    quiet(daemon)
    expected[value.key] = value
    after = require_store(daemon.root, expected)
    require(
        len(set(object_record(before["objects"])) - set(object_record(after["objects"]))) == 3
        and after["metadata_records"] == 254,
        "wrong physical victim count",
    )
    record["final"] = resources(daemon, proxy)


def trial(
    daemon: Daemon,
    proxy: ProtectedNginx,
    pressure: Pressure,
    deadline: float,
    record: dict[str, object],
    planned: Workload,
) -> None:
    seed, plan, retained = planned
    expected = {v.key: v for v in seed}
    ops: list[Operation] = []
    record["auxiliary"] = ops
    window = Window(proxy, "populate", deadline, ops)
    populate(window, seed)
    quiet(daemon)
    population = [("PUT", value) for value in seed]
    check_operations(population, ops)
    check_body_digests(population, ops)
    require(
        require_store(daemon.root, expected)["metadata_records"] == len(seed),
        "incomplete population",
    )
    steady(
        Window(proxy, "steady", deadline, ops),
        LoopbackObserver(daemon, proxy),
        pressure,
        plan,
        record,
    )
    expected.update((v.key, v) for method, v in plan if method == "PUT")
    retention = [("GET", value) for value in retained]
    Window(proxy, "retention", deadline, ops).batch(retention, 4)
    check_operations(retention, ops[len(seed) :])
    check_body_digests(retention, ops[len(seed) :])
    physical = require_store(daemon.root, expected)
    _, live, charged, _ = inventory(daemon, time.monotonic() + 2)
    require(
        (live, charged) == (physical["metadata_records"], physical["charged_bytes"]),
        "logical inventory differs from settled files",
    )
    if pressure == "byte":
        faults(daemon, Window(proxy, "faults", deadline, ops), expected, record)
    restarts: list[float] = []
    record["restart_seconds"] = restarts
    for i in range(2 if pressure == "byte" else 1):
        quiet(daemon)
        before = require_store(daemon.root, expected)
        resources(daemon, proxy)
        require(count(before["metadata_records"]) > 0, "no settled inventory to recover")
        daemon.stop(crash=True, remove_socket=True)
        started = time.monotonic()
        daemon.start()
        restarts.append(time.monotonic() - started)
        require(
            restarts[-1] <= 30 and require_store(daemon.root, expected) == before,
            "restart lost inventory or missed readiness budget",
        )
        recovery = Window(proxy, "recovered", deadline, ops)
        # File equality alone would pass if the rebuilt live index were empty.
        recovered_keys = sorted(object_record(before["objects"]))
        _, entries, charged, _ = inventory(daemon, time.monotonic() + 2)
        require(
            entries == len(recovered_keys) and charged == before["charged_bytes"],
            "recovered index disagrees with files",
        )
        # Read every settled key before the first new write can legitimately evict one.
        for start in range(0, len(recovered_keys), 4):
            recovery.batch([("GET", expected[key]) for key in recovered_keys[start : start + 4]], 4)
        value = Value(22000 + i, 65536)
        for method in ("PUT", "GET"):
            recovery.batch([(method, value)], 1)
        expected[value.key] = value
    quiet(daemon)
    resources(daemon, proxy)


def capacity(evidence: Path) -> None:
    pressures: tuple[Pressure, ...] = ("byte", "entry")
    workloads: dict[Pressure, Workload] = {pressure: workload(pressure) for pressure in pressures}
    for pressure, planned in workloads.items():
        check_plan(pressure, planned)

    executable = Path(os.environ["NGINX_BINARY"])
    release = platform.freedesktop_os_release()
    memory = {
        k: int(v.split()[0]) * 1024
        for line in Path("/proc/meminfo").read_text().splitlines()
        for k, v in [line.split(":", 1)]
        if k in ("MemTotal", "SwapTotal")
    }
    disk = subprocess.check_output(
        ["findmnt", "-n", "-o", "FSTYPE", "-T", ".build"], text=True, timeout=5
    ).strip()
    require(
        os.geteuid() != 0
        and release["ID"] == "debian"
        and release["VERSION_ID"] == "13"
        and platform.machine() == "x86_64"
        and disk == "ext4"
        and len(os.sched_getaffinity(0)) == 2
        and 0 < memory["MemTotal"] <= 2 * GIB
        and memory["SwapTotal"] == 0,
        "wrong capacity guest profile",
    )
    workload_sha256 = save_workload_plan(evidence / "capacity-workload.json", workloads)
    write_json(
        evidence / "capacity-identity.json",
        {
            "workload_sha256": workload_sha256,
            **measurement_identity(
                evidence,
                {
                    "entries": 256,
                    "logical_bytes": GIB,
                    "pool_bytes_max": 64 * MIB,
                    "rounds": 200,
                    "repetitions": 3,
                },
            ),
            "memory": memory,
            "os": release,
            "filesystem": disk,
            "nginx_sha256": hashlib.sha256(executable.read_bytes()).hexdigest(),
            "template_sha256": hashlib.sha256(CONFIG.read_bytes()).hexdigest(),
        },
    )
    deadline = time.monotonic() + 5400

    def expired(_signal: int, _frame: FrameType | None) -> None:
        # Optional HTTP timeouts become observations. Campaign expiry must unwind the fixture.
        raise KeyboardInterrupt("capacity exceeded its 90-minute budget")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(5400)
    try:
        retired: list[tuple[int, Pressure]] = []
        trials: list[tuple[int | None, Pressure]] = [(None, "byte")]
        trials.extend((rep, p) for rep in range(3) for p in pressures)
        for repetition, pressure in trials:
            name = "multi-victim" if repetition is None else f"{repetition}-{pressure}"
            record: dict[str, object] = {}
            try:
                with profile(executable) as (daemon, proxy):
                    record["before_population"] = resources(daemon, proxy, population=True)
                    if daemon.log is None:
                        raise RuntimeError("missing startup log")
                    settings = re.search(
                        rb"entries_max=256 disk_bytes_max=1073741824 core_pool_bytes=(\d+) core_pool_bytes_max=67108864\b",
                        os.pread(daemon.log.fileno(), 65536, 0),
                    )
                    require(
                        settings is not None and 0 < int(settings[1]) <= 64 * MIB,
                        "wrong effective pool budget",
                    )
                    if name == "multi-victim":
                        multi_victim(daemon, proxy, deadline, record)
                    else:
                        trial(daemon, proxy, pressure, deadline, record, workloads[pressure])
                record["retired"] = True
                if repetition is not None:
                    retired.append((repetition, pressure))
            except BaseException as error:
                record["failure"] = type(error).__name__
                raise
            finally:
                write_json(evidence / f"capacity-{name}.json", record)
        check_windows(retired)
        require(time.monotonic() <= deadline, "capacity exceeded its 90-minute budget")
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
