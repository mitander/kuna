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
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import FrameType

from kuna_tooling.capacity.evidence import (
    check_body_digests,
    check_campaign,
    check_fault_operations,
    check_occupancy,
    check_operations,
    check_plan,
    check_resources,
    check_steady_cpu,
    check_trial,
)
from kuna_tooling.capacity.operations import (
    ProtectedRoute,
    Window,
    check_split_put,
    inspection,
    profile,
    protected_inspection_seconds,
    require_store,
    restart_seconds,
)
from kuna_tooling.capacity.records import Operation, Pressure, Value, Work, Workload
from kuna_tooling.capacity.steady import OFFER_INTERVAL_SECONDS, steady
from kuna_tooling.evidence_json import array, count, number, object_record, require
from kuna_tooling.http_wire import bounded_connection
from kuna_tooling.measurement import measurement_identity, process_usage, write_json
from kuna_tooling.protected_access import CONFIG, VERIFIER_CONFIG, ProtectedNginx
from kuna_tooling.server import Daemon, object_path

MIB = 1024**2
GIB = 1024**3


def workload(pressure: Pressure) -> Workload:
    seed_sizes_bytes = [8 * MIB] * 124 + [MIB, 65536, 4096] if pressure == "byte" else [65536] * 256
    seed = [Value(index, body_bytes) for index, body_bytes in enumerate(seed_sizes_bytes)]
    arrival_cycle_bytes = (
        (8 * MIB, 8 * MIB, 8 * MIB, MIB) if pressure == "byte" else (4096, 65536, MIB)
    )
    arrivals = [
        Value(1000 + turn, arrival_cycle_bytes[turn % len(arrival_cycle_bytes)])
        for turn in range(200)
    ]
    history = seed + arrivals

    plan: list[Work] = []
    for position, arrival in enumerate(arrivals, len(seed)):
        recent, earlier = history[position - 4], history[position - 5]
        plan.extend(
            [
                ("GET", recent),
                ("GET", earlier),
                ("PUT", arrival),
                ("PUT", replace(history[position - 8], version=1)),
                ("GET", recent),
                ("GET", earlier),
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


def inventory(
    daemon: Daemon, deadline_at_seconds: float
) -> tuple[dict[str, object], int, int, int]:
    """Sample live charges and count live and temporary entries at one Core event position."""
    while time.monotonic() < deadline_at_seconds:
        first_page = inspection(daemon)
        event_position = count(object_record(first_page["core"])["event_position"])
        live_entry_count = live_charge_bytes = temporary_entry_count = 0
        for first_slot in range(0, 256, 16):
            page = inspection(daemon, first_slot) if first_slot else first_page
            core = object_record(page["core"])
            if count(core["event_position"]) != event_position:
                break

            entries = [object_record(entry) for entry in array(core["entries"])]
            require(
                [entry["slot"] for entry in entries] == list(range(first_slot, first_slot + 16))
                and core["next_slot"] == (first_slot + 16 if first_slot < 240 else None),
                "incomplete capacity inventory",
            )
            for entry in entries:
                if entry["state"] == "live":
                    live_entry_count += 1
                    live_charge_bytes += count(entry["body_bytes"]) + 48
                elif entry["state"] != "free":
                    temporary_entry_count += 1
        else:
            if time.monotonic() <= deadline_at_seconds:
                return first_page, live_entry_count, live_charge_bytes, temporary_entry_count
    raise RuntimeError("could not sample a consistent entry inventory in time")


def quiet(daemon: Daemon, deadline_at_seconds: float | None = None) -> None:
    if deadline_at_seconds is None:
        deadline_at_seconds = time.monotonic() + 5
    while time.monotonic() < deadline_at_seconds:
        record, _, live_charge_bytes, temporary_entry_count = inventory(daemon, deadline_at_seconds)
        core, engine = object_record(record["core"]), object_record(record["engine"])
        owners = (
            engine["operations"],
            engine["namespace_owners"],
            core["uploads"],
            core["readers"],
            record["connections"],
        )
        if (
            not temporary_entry_count
            and core["stored_bytes"] == live_charge_bytes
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
    if proxy.directory is None:
        raise RuntimeError("missing protected instance")
    processes: dict[str, dict[str, object]] = {}
    cpu_seconds_total = 0.0
    for name, process, prefix in (
        ("kuna", daemon.process, None),
        ("nginx", proxy.process, proxy.directory),
        ("verifier", proxy.verifier, proxy.directory / "verifier"),
    ):
        if process is None or process.poll() is not None:
            raise RuntimeError(f"lost owned {name} process")
        pid = process.pid
        require(
            not Path(f"/proc/{pid}/task/{pid}/children").read_text().split(),
            "unmeasured child process",
        )
        proc = Path(f"/proc/{pid}")
        # Both nginx instances run the same binary. Match their distinct working directories
        # before assigning a role, and bracket /proc reads with the owned child or pidfd.
        if prefix is not None:
            require((proc / "cwd").samefile(prefix), "wrong nginx process role")
        start_ticks = int((proc / "stat").read_text().rsplit(")", 1)[1].split()[19])
        usage = process_usage(pid)
        require(process.poll() is None, "service exited during resource sample")
        processes[name] = {"pid": pid, "start_ticks": start_ticks, **usage}
        cpu_seconds_total += usage["cpu_seconds"]

    filesystem = os.statvfs(daemon.root)
    free_bytes = filesystem.f_bavail * filesystem.f_frsize
    row: dict[str, object] = {
        "time": time.monotonic(),
        "processes": processes,
        "cpu": cpu_seconds_total,
        "free_bytes": free_bytes,
        "free_inodes": filesystem.f_favail,
    }
    check_resources(row, population=population)
    return row


def sample(
    daemon: Daemon,
    proxy: ProtectedNginx,
    pressure: Pressure,
    scheduled_at_seconds: float,
    cpu_seconds_initial: float,
) -> dict[str, object]:
    row = resources(daemon, proxy)
    check_steady_cpu(number(row["cpu"]), cpu_seconds_initial=cpu_seconds_initial)

    # The next round starts with two reads. Finish the boundary sample before its first write.
    _, live_entry_count, live_charge_bytes, _ = inventory(daemon, scheduled_at_seconds + 1)
    check_occupancy(pressure, live_entry_count, live_charge_bytes)

    if daemon.process is None:
        raise RuntimeError("lost owned daemon before protected inspection")
    operator_seconds = protected_inspection_seconds(proxy, daemon.process.pid, scheduled_at_seconds)
    return {
        **row,
        "live_entries": live_entry_count,
        "live_bytes": live_charge_bytes,
        "operator_seconds": operator_seconds,
    }


@dataclass(frozen=True)
class LoopbackObserver:
    daemon: Daemon
    proxy: ProtectedNginx
    completed: list[str] = field(default_factory=list[str])
    fault_operations: list[Operation] = field(default_factory=list[Operation])

    def settle(self, outcome: str, deadline_at_seconds: float | None = None) -> None:
        quiet(self.daemon, deadline_at_seconds)
        self.completed.append(outcome)

    def partial_get(self, value: Value) -> None:
        headers = {"Authorization": self.proxy.authorization("reader")}
        with bounded_connection(self.proxy.connection(), 5) as conn:
            conn.request("GET", object_path(value.key), headers=headers)
            with conn.getresponse() as response:
                require(
                    response.status == 200 and response.read(65536) == value.payload()[:65536],
                    "wrong partial GET",
                )
                self.completed.append(f"partial GET {value.key}")

    def crash_and_restart(self) -> float:
        previous = self.daemon.process
        if previous is None:
            raise RuntimeError("no daemon to crash")
        self.daemon.stop(crash=True, remove_socket=True)
        require(previous.returncode == -signal.SIGKILL, "missing process crash")
        elapsed_seconds = restart_seconds(self.daemon, self.proxy)
        require(
            self.daemon.process is not None and self.daemon.process is not previous,
            "missing restarted process",
        )
        self.completed.append("restart ready")
        return elapsed_seconds

    def resources(self) -> dict[str, object]:
        return resources(self.daemon, self.proxy)

    def sample(
        self, pressure: Pressure, scheduled_at_seconds: float, cpu_seconds_initial: float
    ) -> dict[str, object]:
        return sample(self.daemon, self.proxy, pressure, scheduled_at_seconds, cpu_seconds_initial)

    def observe_replacement_offer(self, key: str, deadline_at_seconds: float) -> None:
        require(
            time.monotonic() < deadline_at_seconds and (self.daemon.root / key).is_file(),
            "replacement target missing at offer",
        )

    def quiet(self, deadline_at_seconds: float) -> None:
        self.settle("steady", deadline_at_seconds)


def populate(window: Window, values: list[Value]) -> None:
    for start in range(0, len(values), 4):
        window.batch([("PUT", v) for v in values[start : start + 4]], 4)


def send_prefix(
    conn: http.client.HTTPConnection, proxy: ProtectedRoute, value: Value, prefix: bytes
) -> None:
    conn.putrequest("PUT", object_path(value.key))
    conn.putheader("Authorization", proxy.authorization("writer"))
    conn.putheader("Content-Length", str(value.size_bytes))
    conn.endheaders(prefix)


def partial_put(observer: LoopbackObserver, value: Value, *, obstruct: bool) -> dict[str, object]:
    daemon, proxy = observer.daemon, observer.proxy
    quiet(daemon)
    prefix = value.payload()[:7]
    charge_bytes = value.size_bytes + 48
    directory_mode = daemon.root.stat().st_mode & 0o777
    try:
        with bounded_connection(proxy.connection(), 5) as conn:
            send_prefix(conn, proxy, value, prefix)
            prefix_deadline_at_seconds = time.monotonic() + 2
            while True:
                upload_paths = list(daemon.root.glob(".upload-*"))
                if len(upload_paths) == 1 and upload_paths[0].stat().st_size >= 48 + len(prefix):
                    break
                require(
                    time.monotonic() < prefix_deadline_at_seconds,
                    "partial PUT did not reach storage",
                )
                time.sleep(0.005)

            with upload_paths[0].open("rb") as upload:
                upload.seek(48)
                require(upload.read(len(prefix)) == prefix, "wrong private prefix")
            before = inspection(daemon)
            require(
                object_record(before["core"])["reserved_bytes"] == charge_bytes,
                "missing full private reservation",
            )
            if obstruct:
                # Deny unlink in this fixture-owned directory without ever moving the inode.
                # The unprivileged daemon still owns its open writable file.
                daemon.root.chmod(directory_mode & ~0o222)

        result: dict[str, object] = {
            "reserved_bytes": charge_bytes,
            "prefix_sha256": hashlib.sha256(prefix).hexdigest(),
        }
        if obstruct:
            unlink_failure_deadline_at_seconds = time.monotonic() + 2
            while True:
                failed = inspection(daemon)
                if count(failed["io_failure_count"]) > count(before["io_failure_count"]):
                    break
                require(
                    time.monotonic() < unlink_failure_deadline_at_seconds,
                    "private unlink failure not observed",
                )
                time.sleep(0.01)

            live_file_bytes = sum(
                path.stat().st_size for path in daemon.root.iterdir() if len(path.name) == 64
            )
            core = object_record(failed["core"])
            require(
                core["reserved_bytes"] == 0
                and core["stored_bytes"] == live_file_bytes + charge_bytes,
                "failed unlink released charge",
            )
            result.update(
                before_failures=before["io_failure_count"],
                failures=failed["io_failure_count"],
                stored_bytes=core["stored_bytes"],
                live_bytes=live_file_bytes,
            )
    finally:
        if obstruct:
            daemon.root.chmod(directory_mode)

    settlement_started_at_seconds = time.monotonic()
    while any(daemon.root.glob(".upload-*")):
        require(
            time.monotonic() - settlement_started_at_seconds < 5,
            "private prefix did not retire without traffic",
        )
        time.sleep(0.01)
    observer.settle(
        "failed unlink" if obstruct else "partial PUT", settlement_started_at_seconds + 5
    )
    result["settlement_seconds"] = time.monotonic() - settlement_started_at_seconds
    return result


def _unlinked_allocation_bytes(
    daemon_pid: int, file_stat_before: os.stat_result, file_bytes: int
) -> int:
    for fd in Path(f"/proc/{daemon_pid}/fd").iterdir():
        try:
            stat = fd.stat()
        except FileNotFoundError:
            continue
        if os.path.samestat(file_stat_before, stat) and stat.st_nlink == 0:
            allocated_bytes = stat.st_blocks * 512
            require(allocated_bytes >= stat.st_size == file_bytes, "lost pinned blocks")
            return allocated_bytes
    raise RuntimeError("old inode no longer pinned")


def _pinned_replacement(
    daemon: Daemon, window: Window, daemon_pid: int, record: dict[str, object]
) -> Value:
    old = Value(9000, 8 * MIB)
    new = replace(old, version=1)
    window.batch([("PUT", old)], 1)
    path = daemon.root / old.key
    file_stat_before = path.stat()

    proxy = window.proxy
    headers = {"Authorization": proxy.authorization("reader")}
    with bounded_connection(proxy.connection(), 5) as conn:
        if conn.sock is None:
            raise RuntimeError("no protected reader socket")
        conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 262144)
        conn.request("GET", object_path(old.key), headers=headers)
        with conn.getresponse() as response:
            require(response.status == 200, "pin did not start")
            window.batch([("PUT", new)], 1)
            require(
                not os.path.samestat(file_stat_before, path.stat()),
                "replacement did not change inode",
            )
            allocated_bytes = _unlinked_allocation_bytes(
                daemon_pid, file_stat_before, old.size_bytes + 48
            )
            readers = array(object_record(inspection(daemon)["core"])["readers"])
            require(
                sum(r is not None for r in readers) == 1, "old reader retired before observation"
            )
            require(
                response.read(old.size_bytes + 1) == old.payload() and response.length in (None, 0),
                "wrong pinned body",
            )
            record["pinned_allocated_bytes"] = allocated_bytes
    return new


def faults(
    observer: LoopbackObserver,
    window: Window,
    expected: dict[str, Value],
    record: dict[str, object],
) -> None:
    daemon = observer.daemon
    if daemon.process is None:
        raise RuntimeError("missing fault target")
    process = daemon.process

    def healthy(method: str, value: Value) -> None:
        window.batch([(method, value)], 1)
        if method == "PUT":
            expected[value.key] = value

    new = _pinned_replacement(daemon, window, process.pid, record)
    expected[new.key] = new
    healthy("GET", new)
    observer.completed.append("pinned replacement")
    observer.partial_get(new)
    observer.settle("partial GET settled")
    for i, obstruct in enumerate((False, True)):
        record["failed_cleanup" if obstruct else "partial_put"] = partial_put(
            observer, Value(9010 + i, 8 * MIB), obstruct=obstruct
        )

    try:
        process.send_signal(signal.SIGSTOP)
        pause_deadline_at_seconds = time.monotonic() + 1
        while Path(f"/proc/{process.pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "T":
            require(time.monotonic() < pause_deadline_at_seconds, "owned daemon did not pause")
            time.sleep(0.005)
        stalled = window.operation(("GET", new))
        record["paused_get"] = stalled
        require(
            stalled["status"] == 504 and stalled["elapsed_ms"] <= 5000, "paused request not bounded"
        )
    finally:
        process.send_signal(signal.SIGCONT)
    observer.settle("paused GET settled")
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
    observer.completed.append("repair")
    fresh = Value(9005, 65536)
    healthy("PUT", fresh)
    healthy("GET", fresh)
    observer.settle("fresh work")


def _check_reservation(daemon: Daemon, expected: dict[str, Value], body_bytes: int) -> None:
    reservation_deadline_at_seconds = time.monotonic() + 2
    while not any(daemon.root.glob(".upload-*")):
        require(
            time.monotonic() < reservation_deadline_at_seconds,
            "multi-victim reservation not reached",
        )
        time.sleep(0.005)

    core = object_record(inspection(daemon)["core"])
    surviving_paths = [path for path in daemon.root.iterdir() if path.name in expected]
    require(
        len(surviving_paths) == 253
        and sum(path.stat().st_size for path in surviving_paths) == 253 * 4 * MIB
        and core["reserved_bytes"] == body_bytes + 48
        and core["stored_bytes"] == 253 * 4 * MIB,
        "incorrect multi-victim reservation",
    )


def multi_victim(
    observer: LoopbackObserver,
    campaign_deadline_at_seconds: float,
    record: dict[str, object],
) -> None:
    daemon, proxy = observer.daemon, observer.proxy

    # A 4-MiB charge per seed fills both limits. An 8-MiB body needs three victims, not two.
    seed = [Value(20000 + i, 4 * MIB - 48) for i in range(256)]
    expected = {v.key: v for v in seed}
    operations: list[Operation] = []
    record["operations"] = operations
    window = Window(proxy, "multi-victim", campaign_deadline_at_seconds, operations)
    populate(window, seed)
    quiet(daemon)

    before = require_store(daemon.root, expected)
    resources(daemon, proxy)
    require(before["metadata_records"] == 256 and before["charged_bytes"] == GIB, "store not full")

    value = Value(21000, 8 * MIB)
    body = value.payload()
    with bounded_connection(proxy.connection(), 5) as conn:
        send_prefix(conn, proxy, value, body[:7])
        _check_reservation(daemon, expected, len(body))
        conn.send(body[7:])
        with conn.getresponse() as response:
            # This request bypasses Window.operation so the reservation can be inspected mid-PUT.
            check_split_put(response, value.key, record)

    window.batch([("GET", value)], 1)
    required: list[Work] = [("PUT", v) for v in seed]
    required.append(("GET", value))
    check_operations(required, operations)
    quiet(daemon)
    expected[value.key] = value
    after = require_store(daemon.root, expected)
    require(
        len(set(object_record(before["objects"])) - set(object_record(after["objects"]))) == 3
        and after["metadata_records"] == 254,
        "wrong physical victim count",
    )
    final = resources(daemon, proxy)
    record["final"] = final
    check_resources(final, previous=object_record(record["before_population"]))
    observer.completed.append("multi-victim")


def exercise_recovered_store(
    window: Window, stored: dict[str, object], expected: dict[str, Value], fresh: Value
) -> str:
    keys = sorted(stored)
    first = len(window.observations)
    for start in range(0, len(keys), 4):
        window.batch([("GET", expected[key]) for key in keys[start : start + 4]], 4)

    # A successful GET proves nothing about a settled key the driver forgot to request.
    reads = window.observations[first:]
    received = {
        row["key"]: {"body_bytes": row["response_bytes"], "sha256": row["response_sha256"]}
        for row in reads
        if row["method"] == "GET" and row["status"] == 200 and row["outcome"] == "success"
    }
    require(
        len(reads) == len(stored) and received == stored,
        "recovery GETs differ from settled inventory",
    )

    first_fresh = len(window.observations)
    window.batch([("PUT", fresh)], 1)
    window.batch([("GET", fresh)], 1)
    required = [("PUT", fresh), ("GET", fresh)]
    fresh_rows = window.observations[first_fresh:]
    check_operations(required, fresh_rows)
    check_body_digests(required, fresh_rows)
    return fresh_rows[-1]["key"]


def trial(
    observer: LoopbackObserver,
    pressure: Pressure,
    campaign_deadline_at_seconds: float,
    record: dict[str, object],
    planned: Workload,
) -> None:
    daemon, proxy = observer.daemon, observer.proxy
    seed, plan, retained = planned
    expected = {v.key: v for v in seed}
    auxiliary_operations: list[Operation] = []
    record["auxiliary"] = auxiliary_operations
    window = Window(proxy, "populate", campaign_deadline_at_seconds, auxiliary_operations)
    populate(window, seed)
    observer.settle("population")
    population = [("PUT", value) for value in seed]
    check_operations(population, auxiliary_operations)
    check_body_digests(population, auxiliary_operations)
    require(
        require_store(daemon.root, expected)["metadata_records"] == len(seed),
        "incomplete population",
    )

    completed_operations = steady(
        Window(proxy, "steady", campaign_deadline_at_seconds, auxiliary_operations),
        observer,
        pressure,
        plan,
        record,
    )
    check_body_digests(plan, completed_operations)

    expected.update((v.key, v) for method, v in plan if method == "PUT")
    retention = [("GET", value) for value in retained]
    Window(proxy, "retention", campaign_deadline_at_seconds, auxiliary_operations).batch(
        retention, 4
    )
    check_operations(retention, auxiliary_operations[len(seed) :])
    check_body_digests(retention, auxiliary_operations[len(seed) :])

    physical = require_store(daemon.root, expected)
    _, live_entry_count, live_charge_bytes, _ = inventory(daemon, time.monotonic() + 2)
    require(
        (live_entry_count, live_charge_bytes)
        == (physical["metadata_records"], physical["charged_bytes"]),
        "logical inventory differs from settled files",
    )
    observer.completed.append("retention")
    if pressure == "byte":
        record["fault_operations"] = observer.fault_operations
        faults(
            observer,
            Window(proxy, "faults", campaign_deadline_at_seconds, observer.fault_operations),
            expected,
            record,
        )

    restart_durations_seconds: list[float] = []
    record["restart_seconds"] = restart_durations_seconds
    for i in range(2 if pressure == "byte" else 1):
        quiet(daemon)
        before = require_store(daemon.root, expected)
        resources(daemon, proxy)
        require(count(before["metadata_records"]) > 0, "no settled inventory to recover")

        restart_durations_seconds.append(observer.crash_and_restart())
        require(require_store(daemon.root, expected) == before, "restart lost inventory")

        recovery = Window(proxy, "recovered", campaign_deadline_at_seconds, auxiliary_operations)
        # File equality alone would pass if the rebuilt live index were empty.
        recovered = object_record(before["objects"])
        _, live_entry_count, live_charge_bytes, _ = inventory(daemon, time.monotonic() + 2)
        require(
            live_entry_count == len(recovered) and live_charge_bytes == before["charged_bytes"],
            "recovered index disagrees with files",
        )

        # Read every settled key before the first new write can legitimately evict one.
        fresh = Value(22000 + i, 65536)
        fresh_key = exercise_recovered_store(recovery, recovered, expected, fresh)
        observer.settle(f"recovered {fresh_key}")
        expected[fresh.key] = fresh

    resources(daemon, proxy)


def _guest_profile() -> dict[str, object]:
    release = platform.freedesktop_os_release()
    memory = {
        k: int(v.split()[0]) * 1024
        for line in Path("/proc/meminfo").read_text().splitlines()
        for k, v in [line.split(":", 1)]
        if k in ("MemTotal", "SwapTotal")
    }
    filesystem_type = subprocess.check_output(
        ["findmnt", "-n", "-o", "FSTYPE", "-T", ".build"], text=True, timeout=5
    ).strip()
    require(
        os.geteuid() != 0
        and release["ID"] == "debian"
        and release["VERSION_ID"] == "13"
        and platform.machine() == "x86_64"
        and filesystem_type == "ext4"
        and len(os.sched_getaffinity(0)) == 2
        and 0 < memory["MemTotal"] <= 2 * GIB
        and memory["SwapTotal"] == 0,
        "wrong capacity guest profile",
    )

    return {"memory": memory, "os": release, "filesystem": filesystem_type}


def capacity(evidence: Path) -> None:
    pressures: tuple[Pressure, ...] = ("byte", "entry")
    workloads: dict[Pressure, Workload] = {pressure: workload(pressure) for pressure in pressures}
    for pressure, planned in workloads.items():
        check_plan(pressure, planned)

    executable = Path(os.environ["NGINX_BINARY"])
    guest = _guest_profile()
    workload_sha256 = save_workload_plan(evidence / "capacity-workload.json", workloads)
    configuration: dict[str, object] = {
        "entries": 256,
        "logical_bytes": GIB,
        "pool_bytes_max": 64 * MIB,
        "rounds": 200,
        "repetitions": 3,
        "transport": "nginx-tls-unix",
        "nginx_sha256": hashlib.sha256(executable.read_bytes()).hexdigest(),
        "config_sha256": hashlib.sha256(CONFIG.read_bytes()).hexdigest(),
        "verifier_config_sha256": hashlib.sha256(VERIFIER_CONFIG.read_bytes()).hexdigest(),
    }
    write_json(
        evidence / "capacity-identity.json",
        {
            "workload_sha256": workload_sha256,
            **measurement_identity(evidence, configuration),
            **guest,
        },
    )

    campaign_duration_seconds = 5400
    campaign_deadline_at_seconds = time.monotonic() + campaign_duration_seconds

    def expired(_signal: int, _frame: FrameType | None) -> None:
        # Optional HTTP timeouts become observations. Campaign expiry must unwind the fixture.
        raise KeyboardInterrupt("capacity exceeded its 90-minute budget")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(campaign_duration_seconds)
    try:
        retired: list[str] = []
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
                    observer = LoopbackObserver(daemon, proxy)
                    record["completed"] = observer.completed
                    if name == "multi-victim":
                        multi_victim(observer, campaign_deadline_at_seconds, record)
                    else:
                        trial(
                            observer,
                            pressure,
                            campaign_deadline_at_seconds,
                            record,
                            workloads[pressure],
                        )
                        if pressure == "byte":
                            check_fault_operations(observer.fault_operations)
                record["retired"] = True
                check_trial(name, observer.completed)
                retired.append(name)
            except BaseException as error:
                record["failure"] = type(error).__name__
                raise
            finally:
                write_json(evidence / f"capacity-{name}.json", record)

        check_campaign(retired)
        require(
            time.monotonic() <= campaign_deadline_at_seconds,
            "capacity exceeded its 90-minute budget",
        )
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)

    write_json(evidence / "capacity-completed.json", {"completed": True})
