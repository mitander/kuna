"""The finite standalone-profile sequence, dispatched by the existing HTTP benchmark.

Reuse the maintained daemon, protected route, response hashing, physical-store observer and resource
retirement. This is a baseline decision workload, not the sustained qualification campaign.
"""

import concurrent.futures
import hashlib
import http.client
import json
import os
import platform
import socket
import subprocess
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Protocol, TypedDict

from kuna_tooling.benchmark_workload import (
    ExpectedValue,
    request_with_deadline,
    response_outcome,
)
from kuna_tooling.evidence_json import array, count, object_record
from kuna_tooling.measurement import measurement_identity, process_usage, store_snapshot, write_json
from kuna_tooling.protected_access import CONFIG, ProtectedNginx
from kuna_tooling.resources import FixtureResources
from kuna_tooling.server import Daemon, UnixHTTPConnection, object_path


@dataclass(frozen=True)
class Value:
    index: int
    size_bytes: int
    version: int = 0

    @property
    def key(self) -> str:
        return hashlib.sha256(f"standalone-v1/{self.index}".encode()).hexdigest()

    def payload(self) -> bytes:
        return hashlib.shake_256(f"standalone-v1/{self.index}/{self.version}".encode()).digest(
            self.size_bytes
        )


class Operation(TypedDict):
    phase: str
    method: str
    key: str
    version: int
    body_bytes: int
    status: int | None
    request_sha256: str | None
    response_bytes: int | None
    response_sha256: str | None
    outcome: str
    elapsed_ms: float


def inspection(daemon: Daemon, slot: int = 0) -> dict[str, object]:
    if daemon.operator_socket is None:
        raise RuntimeError("standalone baseline requires the separate operator socket")
    connection = UnixHTTPConnection(daemon.operator_socket)
    try:
        connection.request("GET", f"/_inspect?slot={slot}")
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError("baseline inspection failed")
        record = object_record(json.loads(response.read(65537)))
        if daemon.process is None or record["process_id"] != daemon.process.pid:
            raise RuntimeError("inspection did not identify the owned daemon")
        return record
    finally:
        connection.close()


def settled(daemon: Daemon, *, allowance_seconds: float = 5) -> dict[str, object]:
    deadline = time.monotonic() + allowance_seconds
    while True:
        record = inspection(daemon)
        core = object_record(record["core"])
        if (
            count(core["reserved_bytes"]) == 0
            and all(item is None for item in array(object_record(record["engine"])["operations"]))
            and all(item is None for item in array(core["readers"]))
            and record["close_debt"] == 0
            and not list(daemon.root.glob(".upload-*"))
        ):
            return record
        if time.monotonic() >= deadline:
            raise RuntimeError("baseline physical/owner settlement exceeded five seconds")
        time.sleep(0.01)


def require_store(root: Path, expected: dict[str, Value]) -> dict[str, object]:
    snapshot = store_snapshot(root)
    for key, stored in snapshot["objects"].items():
        value = expected.get(key)
        if value is None or stored != {
            "body_bytes": value.size_bytes,
            "sha256": hashlib.sha256(value.payload()).hexdigest(),
        }:
            raise RuntimeError("baseline physical store differs from independently expected bytes")
    return dict(snapshot)


class ProtectedRoute(Protocol):
    def authorization(self, role: str) -> str: ...

    def connection(self, *, operator: bool = False) -> http.client.HTTPConnection: ...


class Window:
    def __init__(
        self, proxy: ProtectedRoute, phase: str, deadline: float, observations: list[Operation]
    ) -> None:
        self.proxy = proxy
        self.phase = phase
        self.deadline = deadline
        self.observations = observations

    def operation(self, item: tuple[str, Value], *, due: float | None = None) -> Operation:
        if time.monotonic() >= self.deadline:
            raise RuntimeError("standalone study exhausted its execution budget")
        method, value = item
        # The exploratory baseline excludes preparation. A scheduled offer charges it to its slot.
        payload = value.payload()
        expected = ExpectedValue(value.size_bytes, hashlib.sha256(payload).digest())
        started = time.monotonic() if due is None else due
        status = response_bytes = response_sha256 = None
        try:
            remaining = min(started + 5, self.deadline) - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("missed request deadline")
            response = request_with_deadline(
                self.proxy.connection(),
                method,
                object_path(value.key),
                payload if method == "PUT" else None,
                {
                    "Authorization": self.proxy.authorization(
                        "writer" if method == "PUT" else "reader"
                    )
                },
                timeout_seconds=remaining,
            )
            status = response.status
            response_bytes = response.body_bytes
            response_sha256 = response.body_sha256.hex()
            outcome = response_outcome(method, response, expected)
            if method == "PUT" and response.body_bytes:
                outcome = "error"
        except TimeoutError:
            outcome = "timeout"
        except (OSError, http.client.HTTPException, RuntimeError):
            outcome = "error"
        return {
            "phase": self.phase,
            "method": method,
            "key": value.key,
            "version": value.version,
            "body_bytes": value.size_bytes,
            "status": status,
            "request_sha256": expected.body_sha256.hex() if method == "PUT" else None,
            "response_bytes": response_bytes,
            "response_sha256": response_sha256,
            "outcome": outcome,
            "elapsed_ms": (time.monotonic() - started) * 1000,
        }

    def batch(self, items: list[tuple[str, Value]], concurrency: int) -> None:
        with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as workers:
            results = list(workers.map(self.operation, items))
        self.observations.extend(results)
        if any(result["outcome"] != "success" or result["elapsed_ms"] > 5000 for result in results):
            raise RuntimeError("standalone baseline lacks required successful work or exact bytes")


def capture(daemon: Daemon, proxy: ProtectedNginx, captures: dict[str, object], phase: str) -> None:
    if daemon.process is None or proxy.process is None:
        raise RuntimeError("baseline process pair is not running")
    filesystem = os.statvfs(daemon.root)
    kuna = process_usage(daemon.process.pid)
    nginx = process_usage(proxy.process.pid)
    captures[phase] = {
        "monotonic_seconds": time.monotonic(),
        "kuna": kuna,
        "nginx": nginx,
        "available_bytes": filesystem.f_bavail * filesystem.f_frsize,
        "available_inodes": filesystem.f_favail,
        "inspection": inspection(daemon),
    }
    if (
        sum(count(usage.get("VmHWM_bytes")) for usage in (kuna, nginx)) > 256 * 1048576
        or filesystem.f_bavail * filesystem.f_frsize < 1073741824
        or filesystem.f_favail < 1000
    ):
        raise RuntimeError("standalone process pair or physical headroom budget exceeded")


def pin_replace(daemon: Daemon, window: Window, expected: dict[str, Value]) -> dict[str, object]:
    old = Value(9000, 8 * 1048576)
    new = Value(9000, 8 * 1048576, 1)
    window.batch([("PUT", old)], 1)
    expected[old.key] = old
    if daemon.unix_socket is None:
        raise RuntimeError("pinned baseline requires Unix data transport")
    # Hold the upstream descriptor directly so proxy buffering cannot hide reader completion.
    # The replacement and its subsequent GET still traverse the protected release route.
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5)
        client.connect(str(daemon.unix_socket))
        client.sendall(f"GET {object_path(old.key)} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
        response = http.client.HTTPResponse(client)
        try:
            response.begin()
            if response.status != 200:
                raise RuntimeError("pinned old reader did not open")
            before = inspection(daemon)
            if (
                sum(item is not None for item in array(object_record(before["core"])["readers"]))
                != 1
            ):
                raise RuntimeError("baseline did not retain its old reader")
            window.batch([("PUT", new)], 1)
            expected[new.key] = new
            during = inspection(daemon)
            if (
                sum(item is not None for item in array(object_record(during["core"])["readers"]))
                != 1
            ):
                raise RuntimeError("old reader retired before replacement observation")
            digest = hashlib.sha256()
            received = 0
            while block := response.read(65536):
                digest.update(block)
                received += len(block)
            if (
                received != old.size_bytes
                or digest.digest() != hashlib.sha256(old.payload()).digest()
            ):
                raise RuntimeError("pinned old reader returned the wrong version")
        finally:
            response.close()
    window.batch([("GET", new)], 1)
    settled(daemon)
    return {"before": before, "during": during, "old_body_bytes": received, "old_exact": True}


def interrupt(daemon: Daemon) -> dict[str, object]:
    value = Value(9001, 8 * 1048576)
    if daemon.unix_socket is None:
        raise RuntimeError("interrupted baseline requires Unix data transport")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5)
        client.connect(str(daemon.unix_socket))
        client.sendall(
            f"PUT {object_path(value.key)} HTTP/1.1\r\nHost: localhost\r\nContent-Length: {value.size_bytes}\r\n\r\nx".encode()
        )
        deadline = time.monotonic() + 2
        while not list(daemon.root.glob(".upload-*")):
            if time.monotonic() >= deadline:
                raise RuntimeError("interrupted baseline never created a private file")
            time.sleep(0.01)
        before = inspection(daemon)
        if count(object_record(before["core"])["reserved_bytes"]) != value.size_bytes + 48:
            raise RuntimeError("interrupted baseline lacks its full reservation")
    started = time.monotonic()
    after = settled(daemon)
    return {"before": before, "after": after, "seconds": time.monotonic() - started}


@contextmanager
def profile(executable: Path) -> Generator[tuple[Daemon, ProtectedNginx], None, None]:
    with FixtureResources() as resources:
        store = resources.directory(prefix="kuna-profile-", parent=Path(".build").resolve())
        sockets = resources.directory(prefix="kuna-profile-sockets-")
        workspace = resources.directory(prefix="kuna-profile-nginx-")
        daemon = Daemon(
            store,
            entries_max=256,
            startup_attempts=3000,
            unix_socket=sockets / "data",
            operator_socket=sockets / "operator",
        )
        resources.callback(partial(daemon.stop, remove_socket=True))
        daemon.start()
        proxy = ProtectedNginx(
            executable, sockets / "data", operator_socket=sockets / "operator", workspace=workspace
        )
        resources.callback(proxy.stop)
        proxy.start()
        yield daemon, proxy


def baseline(evidence: Path) -> None:
    """Execute exactly two protected repetitions, with a shared twenty-minute execution budget."""
    from kuna_tooling.benchmark_evidence import verify_standalone

    executable = Path(os.environ["NGINX_BINARY"])
    affinity = sorted(os.sched_getaffinity(0))
    if len(affinity) < 2:
        raise RuntimeError("standalone baseline requires two available CPUs")
    started = time.monotonic()
    deadline = started + 1200
    configuration = {
        "entries_max": 256,
        "disk_bytes_max": 1073741824,
        "core_pool_bytes_max": 67108864,
        "repetitions": 2,
        "concurrency": [1, 4],
        "transport": "nginx TLS / private Unix data and operator sockets",
        "bcrypt_cost": 12,
        "request_budget_seconds": 5,
        "study_budget_seconds": 1200,
    }
    identity: dict[str, object] = dict(measurement_identity(evidence, configuration))
    identity.update(
        cpu_affinity=affinity[:2],
        nginx_sha256=hashlib.sha256(executable.read_bytes()).hexdigest(),
        nginx_template_sha256=hashlib.sha256(CONFIG.read_bytes()).hexdigest(),
        uname=list(platform.uname()),
        memory=Path("/proc/meminfo").read_text(),
        cgroup=Path("/proc/self/cgroup").read_text(),
        cgroup_root_limits={
            name: path.read_text().strip()
            for name in ("memory.max", "memory.swap.max", "cpu.max")
            if (path := Path("/sys/fs/cgroup") / name).is_file()
        },
    )
    repetitions: list[dict[str, object]] = []
    os.sched_setaffinity(0, affinity[:2])
    try:
        write_json(evidence / "standalone-identity.json", identity)
        for _repetition in range(2):
            operations: list[Operation] = []
            record: dict[str, object] = {"operations": operations, "captures": {}}
            repetitions.append(record)
            captures: dict[str, object] = {}
            record["captures"] = captures
            with profile(executable) as (daemon, proxy):
                store = daemon.root
                record["filesystem"] = subprocess.check_output(
                    ["findmnt", "--json", "--target", str(store)], text=True, timeout=5
                )
                if proxy.directory is None:
                    raise RuntimeError("protected fixture lost its workspace")
                record["rendered_configuration_sha256"] = hashlib.sha256(
                    (proxy.directory / "nginx.conf").read_bytes()
                ).hexdigest()
                capture(daemon, proxy, captures, "initial")
                expected: dict[str, Value] = {}
                population = [
                    Value(index, size)
                    for index, size in enumerate(
                        [8388608] * 112 + [1048576] * 96 + [65536] * 16 + [4096] * 16
                    )
                ]
                window = Window(proxy, "populate", deadline, operations)
                for offset in range(0, 240, 4):
                    values = population[offset : offset + 4]
                    window.batch([("PUT", value) for value in values], 4)
                    expected.update((value.key, value) for value in values)
                settled(daemon)
                populated = require_store(store, expected)
                if len(object_record(populated["objects"])) != 240:
                    raise RuntimeError("baseline population did not retain all 240 objects")
                record["populated"] = populated
                capture(daemon, proxy, captures, "populated")
                recent = population[-3:]
                inserted: list[Value] = []
                for concurrency in (1, 4):
                    window = Window(proxy, f"mixed-{concurrency}", deadline, operations)
                    for index in range(32):
                        new = Value(
                            1000 + len(inserted), (4096, 65536, 1048576, 8388608)[index % 4]
                        )
                        replacement = Value(
                            recent[2].index, recent[2].size_bytes, recent[2].version + 1
                        )
                        window.batch(
                            [
                                ("GET", recent[0]),
                                ("GET", recent[1]),
                                ("PUT", new),
                                ("PUT", replacement),
                            ],
                            concurrency,
                        )
                        expected.update(((new.key, new), (replacement.key, replacement)))
                        inserted.append(new)
                        window.batch([("GET", new), ("GET", replacement)], concurrency)
                        recent = [recent[1], new, replacement]
                    capture(daemon, proxy, captures, f"mixed-{concurrency}")
                retained = inserted[-16:]
                Window(proxy, "retention", deadline, operations).batch(
                    [("GET", value) for value in retained], 4
                )
                record["pinned"] = pin_replace(
                    daemon, Window(proxy, "pinned", deadline, operations), expected
                )
                record["cleanup"] = interrupt(daemon)
                capture(daemon, proxy, captures, "settled")
                before_restart = require_store(store, expected)
                record["before_restart"] = before_restart
                daemon.stop(crash=True, remove_socket=True)
                restart_started = time.monotonic()
                daemon.start()
                record["recovery_seconds"] = time.monotonic() - restart_started
                after_restart = require_store(store, expected)
                if after_restart != before_restart:
                    raise RuntimeError("baseline recovery changed its settled retained inventory")
                record["after_restart"] = after_restart
                Window(proxy, "recovered", deadline, operations).batch(
                    [("GET", value) for value in retained], 4
                )
                connection = proxy.connection(operator=True)
                probe_started = time.monotonic()
                response = request_with_deadline(
                    connection,
                    "GET",
                    "/_inspect",
                    None,
                    {"Authorization": proxy.authorization("operator")},
                    timeout_seconds=2,
                )
                record["operator_ms"] = (time.monotonic() - probe_started) * 1000
                if response.status != 200:
                    raise RuntimeError("protected baseline operator request failed")
                settled(daemon)
                capture(daemon, proxy, captures, "recovered")
            record["retired"] = True
            if time.monotonic() >= deadline:
                raise RuntimeError("standalone study exhausted its execution budget")
        verify_standalone(repetitions)
        write_json(evidence / "standalone-completed.json", {"completed": True, "repetitions": 2})
    finally:
        write_json(evidence / "standalone-baseline.json", repetitions)
        os.sched_setaffinity(0, affinity)
