"""Compare backends from the same build root using ClientSuite and the HTTP benchmark.

Dufs provides a small HTTP reference, Redis a memory-limited cache reference.
The test owns these loopback processes. It does not install services or provide a backend platform.
"""

import argparse
import base64
import concurrent.futures
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path

from benchmark import ExpectedValue, latency_summary, request, response_outcome, workload
from client import ClientSuite, measurement_identity, process_usage, write_json
from client_history import require_output, store_snapshot
from test_server import Daemon, object_path, unused_port

RESIDENT_COUNTS = (1024, 16384)
CHURN_QUOTA_BYTES = 16 * 1048576
RECOVERY_OBSERVER_POLLS = 3000
OBJECT_NAME = re.compile(r"[0-9a-f]{64}")


def redis_config_path(path: Path) -> str:
    """Quote one path using Redis configuration's byte-escape syntax."""
    escaped = []
    for character in str(path):
        if ord(character) < 32 or character in {'"', "\\", "\x7f"}:
            escaped.append(f"\\x{ord(character):02x}")
        else:
            escaped.append(character)
    return '"' + "".join(escaped) + '"'


class Baseline:
    def __init__(self, kind: str, root: Path, work: Path, evidence: Path, port: int):
        self.kind = kind
        self.root = root
        self.work = work
        self.evidence = evidence
        self.port = port
        self.password = secrets.token_hex(24)
        self.process = None
        self.log = None

    @property
    def headers(self) -> dict:
        token = base64.b64encode(f"cache:{self.password}".encode()).decode()
        return {"Authorization": f"Basic {token}"}

    def start(self) -> None:
        if self.kind == "dufs":
            configuration = (
                f"serve-path: {json.dumps(str(self.root))}\nbind: 127.0.0.1\nport: {self.port}\n"
                f"auth:\n  - 'cache:{self.password}@/:rw'\n"
                "allow-upload: true\nallow-delete: true\nlog-format: '$status'\n"
            )
            arguments = [os.environ["DUFS_BINARY"], "--config", str(self.work / "dufs.yaml")]
        else:
            configuration = (
                f"bind 127.0.0.1\nport {self.port}\nrequirepass {self.password}\n"
                f"dir {redis_config_path(self.root)}\nmaxmemory 64mb\nmaxmemory-policy allkeys-lru\n"
                'save ""\nappendonly no\nprotected-mode yes\n'
            )
            arguments = [os.environ["REDIS_BINARY"], str(self.work / "redis.conf")]
        config = Path(arguments[-1])
        config.touch(mode=0o600)
        config.write_text(configuration)

        # Save enough configuration to repeat the run, but leave out the temporary credential.
        redacted = configuration.replace(self.password, "<ephemeral-password>")
        (self.evidence / f"{self.kind}-config.txt").write_text(redacted)
        self.log = (self.evidence / f"{self.kind}-server.log").open("ab")
        self.process = subprocess.Popen(arguments, stdout=self.log, stderr=subprocess.STDOUT)
        for _ in range(200):
            if self.process.poll() is not None:
                raise RuntimeError(f"{self.kind} exited, inspect its server log")
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.1):
                    return
            except OSError:
                time.sleep(0.01)
        raise RuntimeError(f"{self.kind} did not listen")

    def stop(self, *, crash: bool = False) -> None:
        try:
            if self.process is not None:
                if crash:
                    self.process.kill()
                else:
                    self.process.terminate()
                try:
                    self.process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=10)
                self.process = None
        finally:
            if self.log is not None:
                self.log.close()
                self.log = None

    def redis(self, *arguments: str, authenticated: bool = True) -> bytes:
        environment = os.environ.copy()
        environment.pop("REDISCLI_AUTH", None)
        if authenticated:
            environment["REDISCLI_AUTH"] = self.password
        return subprocess.check_output(
            [os.environ["REDIS_CLI_BINARY"], "-p", str(self.port), "--raw", *arguments],
            env=environment,
            timeout=20,
        )


class ComparisonSuite(ClientSuite):
    def __init__(
        self, work: Path, evidence: Path, kind: str, socket_root: Path, *, mode: str = "direct"
    ):
        self.kind = kind
        self.backend_password = None
        super().__init__(work, evidence, mode=mode)

        # The queue checkout path is too long for a Linux Unix-socket name.
        self.environment["SCCACHE_SERVER_UDS"] = str(socket_root / "sccache.sock")

    def start_backend(self, root_name: str, *, capacity_bytes: int = 1024 * 1048576) -> None:
        if self.kind == "local":
            return
        if self.kind == "kuna":
            super().start_backend(root_name, capacity_bytes=capacity_bytes)
            return
        root = self.work / root_name
        root.mkdir(exist_ok=True)
        self.daemon = Baseline(self.kind, root, self.work, self.evidence, self.backend_port)
        self.backend_password = self.daemon.password
        self.daemon.start()

    def cache_environment(self) -> dict:
        if self.kind == "kuna":
            return super().cache_environment()
        environment = self.environment.copy()
        if self.kind == "dufs":
            environment.update(super().cache_environment())
            environment.update(
                SCCACHE_WEBDAV_USERNAME="cache", SCCACHE_WEBDAV_PASSWORD=self.backend_password
            )
        elif self.kind == "redis":
            environment.update(
                SCCACHE_REDIS_ENDPOINT=f"redis://127.0.0.1:{self.backend_port}",
                SCCACHE_REDIS_USERNAME="default",
                SCCACHE_REDIS_PASSWORD=self.backend_password,
                SCCACHE_REDIS_KEY_PREFIX="rust-ci/v1",
            )
        return environment


def file_store(root: Path, kind: str) -> dict:
    if kind == "kuna":
        snapshot = store_snapshot(root)
    else:
        objects = {}
        for path in root.rglob("*"):
            if path.is_file() and OBJECT_NAME.fullmatch(path.name):
                objects[path.name] = {"body_bytes": path.stat().st_size}
        snapshot = {
            "objects": objects,
            "body_bytes": sum(value["body_bytes"] for value in objects.values()),
        }

    # Count filesystem space the same way for each backend, including metadata and directories.
    file_bytes = 0
    directory_bytes = root.stat().st_blocks * 512
    for path in root.rglob("*"):
        allocated_bytes = path.stat().st_blocks * 512
        if path.is_dir():
            directory_bytes += allocated_bytes
        else:
            file_bytes += allocated_bytes
    snapshot["owned_file_allocated_bytes"] = file_bytes
    snapshot["directory_allocated_bytes"] = directory_bytes
    return snapshot


def require_trace_values(records: list[dict]) -> dict:
    uploads = {}
    methods = set()
    checked_gets = 0
    for record in records:
        methods.add(record["method"])
        key = record["path"].rsplit("/", 1)[-1]
        if OBJECT_NAME.fullmatch(key) is None:
            continue
        if record["path"] != object_path(key) or record["auth_scheme"] != "Basic":
            raise RuntimeError("client namespace or authentication differs")
        if record["method"] == "PUT" and record["status"] == 201:
            uploads[record["path"]] = (record["request_bytes"], record["request_sha256"])
        elif record["method"] == "GET" and record["status"] == 200:
            expected = uploads.get(record["path"])
            if expected != (record["response_bytes"], record["response_sha256"]):
                raise RuntimeError("trace returned a different complete value")
            checked_gets += 1
    if not {"GET", "PUT", "PROPFIND"} <= methods or checked_gets < 33:
        raise RuntimeError("trace did not exercise the released client profile")
    return {"methods": sorted(methods), "checked_gets": checked_gets, "uploaded_keys": len(uploads)}


def dufs_storage_failures(daemon: Baseline) -> list[dict]:
    observations = []
    for size_bytes in (4096, 48 * 1048576):
        path, body = independent_value(999999, size_bytes)
        with socket.create_connection(("127.0.0.1", daemon.port), timeout=5) as connection:
            head = (
                f"PUT {path} HTTP/1.1\r\nHost: localhost\r\nContent-Length: {len(body)}\r\n"
                f"Authorization: {daemon.headers['Authorization']}\r\n\r\n"
            )
            connection.sendall(head.encode())
            connection.sendall(body[: len(body) // 2])
            connection.shutdown(socket.SHUT_WR)
            try:
                connection.recv(4096)
            except TimeoutError:
                pass
        response = request(daemon.port, "GET", path, None, headers=daemon.headers)
        observations.append(
            {
                "declared_bytes": len(body),
                "sent_bytes": len(body) // 2,
                "get_status": response.status,
                "returned_bytes": response.body_bytes,
                "returned_sha256": response.body_sha256.hex(),
                "complete_sha256": hashlib.sha256(body).hexdigest(),
            }
        )
    path, body = independent_value(999998, 4096)
    if request(daemon.port, "PUT", path, body, headers=daemon.headers).status != 201:
        raise RuntimeError("corruption control population failed")
    with (daemon.root / path.lstrip("/")).open("r+b") as stored:
        stored.write(bytes([body[0] ^ 1]))
    response = request(daemon.port, "GET", path, None, headers=daemon.headers)
    observations.append(
        {
            "fault": "same-length stored-byte corruption",
            "get_status": response.status,
            "returned_bytes": response.body_bytes,
            "matches_expected": response.body_sha256 == hashlib.sha256(body).digest(),
        }
    )
    return observations


def qualify_dufs(work: Path, evidence: Path, socket_root: Path) -> None:
    evidence.mkdir()
    suite = ComparisonSuite(work, evidence, "dufs", socket_root, mode="trace")
    try:
        suite.start_backend("dufs-trace")
        if request(suite.backend_port, "GET", "/rust-ci/v1/.sccache_check", None).status != 401:
            raise RuntimeError("Dufs accepted an anonymous cache request")
        control = suite.build("uncached-clean", cached=False)["binary_sha256"]
        for phase, hits in (("populate", 0), ("warm", 33)):
            require_output(suite.build(phase, expected_hits=hits), control)
        suite.stop_backend()
        suite.start_backend("dufs-trace")
        require_output(suite.build("retained-restart", expected_hits=33), control)
        source = work / "probe.rs"
        source.write_text("pub fn cached_value() -> u32 { 42 }\n")
        interrupted = suite.probe("interrupted", interrupt=True)
        repaired = suite.probe("repaired")
        warm = suite.probe("probe-warm")
        if not (
            interrupted["artifact_sha256"] == repaired["artifact_sha256"] == warm["artifact_sha256"]
        ):
            raise RuntimeError("Dufs interruption changed compiler output")
        source.write_text("pub fn cached_value() -> u32 { not_valid_rust }\n")
        invalid = suite.probe("invalid-source", expect_success=False)
        if (
            invalid["exit_code"] == 0
            or invalid["artifact_sha256"] is not None
            or sum(invalid["stats"]["stats"]["cache_hits"]["counts"].values()) != 0
            or "E0425" not in (evidence / "invalid-source.log").read_text()
        ):
            raise RuntimeError("Dufs invalid source was not an independent compiler failure")
        source.write_text("pub fn cached_value() -> u32 { 42 }\n")
        storage_failures = dufs_storage_failures(suite.daemon)
        trace = require_trace_values(suite.proxy.records)
        unavailable = suite.probe("unavailable-runtime", stop_backend=True)
        if unavailable["artifact_sha256"] != warm["artifact_sha256"]:
            raise RuntimeError("Dufs runtime fallback output differs")
        startup = suite.command(
            [suite.sccache, "--start-server"],
            "unavailable-startup",
            environment=suite.cache_environment(),
            expect_success=False,
        )
        if startup["exit_code"] == 0:
            suite.is_cache_active = True
            raise RuntimeError("Dufs absence unexpectedly passed startup")
        write_json(
            evidence / "qualification.json",
            {
                "completed": True,
                "startup": startup,
                "trace": trace,
                "storage_failures": storage_failures,
                "outage_scope": "one compiler probe, not a whole-build outage bound",
            },
        )
    finally:
        suite.close()


def direct_builds(
    work: Path, evidence: Path, kinds: list[str], repetitions: int, socket_root: Path
) -> None:
    for repetition in range(repetitions):
        # Give every backend and control the same worker root and target path within each repetition.
        output = evidence / f"build-{repetition}"
        output.mkdir()
        control_suite = ComparisonSuite(work, output, "local", socket_root)
        control = control_suite.build("uncached-clean", cached=False)["binary_sha256"]
        order = kinds if repetition % 2 == 0 else list(reversed(kinds))
        for kind in order:
            results = output / kind
            results.mkdir()
            suite = ComparisonSuite(work, results, kind, socket_root)
            try:
                root_name = f"{kind}-{repetition}"
                if kind == "redis":
                    # Exercise config parsing without changing the shared compiler and target paths.
                    root_name += ' cache "å"\\files\n# literal directory'
                suite.start_backend(root_name)
                if kind == "redis":
                    expected_directory = b"dir\n" + os.fsencode(suite.daemon.root) + b"\n"
                    if suite.daemon.redis("CONFIG", "GET", "dir") != expected_directory:
                        raise RuntimeError("Redis configuration changed the storage path")
                    if b"NOAUTH" not in suite.daemon.redis("PING", authenticated=False):
                        raise RuntimeError("Redis accepted an anonymous request")
                for phase, hits in (("populate", 0), ("warm", 33)):
                    require_output(suite.build(phase, expected_hits=hits), control)
                if kind == "redis":
                    keys = suite.daemon.redis("KEYS", "*").decode().splitlines()
                    objects = [key for key in keys if OBJECT_NAME.fullmatch(key.rsplit("/", 1)[-1])]
                    if len(objects) != 33 or not all(key.startswith("rust-ci/v1/") for key in keys):
                        raise RuntimeError(
                            "Redis namespace differs from the selected client profile"
                        )
                    values = []
                    for key in objects:
                        body = suite.daemon.redis("GET", key)
                        if not body.endswith(b"\n"):
                            raise RuntimeError("redis-cli did not delimit its raw reply")
                        body = body[:-1]
                        values.append(
                            {
                                "key": key,
                                "body_bytes": len(body),
                                "sha256": hashlib.sha256(body).hexdigest(),
                            }
                        )
                    write_json(results / "redis-values.json", values)
                    (results / "redis-info.txt").write_bytes(suite.daemon.redis("INFO"))
            finally:
                suite.close()

        # Start local sccache fresh in each repetition, just like the remote stores.
        shutil.rmtree(work / "disk-cache", ignore_errors=True)


def independent_value(index: int, size_bytes: int) -> tuple[str, bytes]:
    identity = f"comparison-{index}-{size_bytes}".encode()
    return object_path(hashlib.sha256(identity).hexdigest()), hashlib.shake_256(identity).digest(
        size_bytes
    )


def churn_window(port: int, pid: int, headers: dict) -> dict:
    initial = [independent_value(index, 65536) for index in range(240)]
    for path, body in initial:
        if request(port, "PUT", path, body, headers=headers).status != 201:
            raise RuntimeError("near-full preparation failed")
    usage_before = process_usage(pid)
    client_before = process_usage(os.getpid())
    groups = {
        method: {name: [] for name in ("success", "miss", "rejection", "error", "timeout")}
        for method in ("GET", "PUT")
    }
    statuses = {method: {} for method in groups}
    operations = []
    for index in range(128):
        operations.append(("PUT", *independent_value(240 + index, 65536)))
        operations.append(("GET", *initial[index % len(initial)]))

    def operation(item: tuple) -> tuple:
        method, path, body = item
        started = time.monotonic()
        try:
            response = request(
                port, method, path, body if method == "PUT" else None, headers=headers
            )
            outcome = response_outcome(
                method, response, ExpectedValue(len(body), hashlib.sha256(body).digest())
            )
            status = response.status
        except TimeoutError:
            status, outcome = None, "timeout"
        except (OSError, http.client.HTTPException):
            status, outcome = None, "error"
        return method, status, outcome, (time.monotonic() - started) * 1000

    started = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for offset in range(0, len(operations), 8):
            for method, status, outcome, latency_ms in pool.map(
                operation, operations[offset : offset + 8]
            ):
                groups[method][outcome].append(latency_ms)
                counts = statuses[method]
                counts[str(status)] = counts.get(str(status), 0) + 1
    seconds = time.monotonic() - started
    usage_after = process_usage(pid)
    client_after = process_usage(os.getpid())
    retention = {"success": 0, "miss": 0}
    for path, body in initial:
        response = request(port, "GET", path, None, headers=headers)
        outcome = response_outcome(
            "GET", response, ExpectedValue(len(body), hashlib.sha256(body).digest())
        )
        if outcome not in retention:
            raise RuntimeError("retention probe failed")
        retention[outcome] += 1
    return {
        "seconds": seconds,
        "offered": {"GET": 128, "PUT": 128},
        "statuses": statuses,
        "successful": {method: len(outcomes["success"]) for method, outcomes in groups.items()},
        "rejected": {method: len(outcomes["rejection"]) for method, outcomes in groups.items()},
        "admitted": {
            method: {
                "confirmed": len(outcomes["success"]),
                "unknown": 128 - len(outcomes["success"]) - len(outcomes["rejection"]),
            }
            for method, outcomes in groups.items()
        },
        "latency_ms": {
            method: {name: latency_summary(values) for name, values in outcomes.items()}
            for method, outcomes in groups.items()
        },
        "successful_per_second": {
            method: len(outcomes["success"]) / seconds for method, outcomes in groups.items()
        },
        "retention": retention,
        "server": {
            **usage_after,
            "window_cpu_seconds": usage_after["cpu_seconds"] - usage_before["cpu_seconds"],
        },
        "client": {
            **client_after,
            "window_cpu_seconds": client_after["cpu_seconds"] - client_before["cpu_seconds"],
        },
        "load_model": "closed-loop batches of eight, one operation per worker; not fixed offered rate",
    }


def http_experiment(kind: str, work: Path, evidence: Path, repetitions: int) -> None:
    output = evidence / kind
    output.mkdir()
    for repetition in range(repetitions):
        results = output / f"repeat-{repetition}"
        results.mkdir()
        for count in RESIDENT_COUNTS:
            root = work / f"{kind}-{repetition}-{count}"
            root.mkdir()
            if kind == "kuna":
                daemon = Daemon(
                    root, entries_max=count + 512, startup_attempts=RECOVERY_OBSERVER_POLLS
                )
                headers = {}
            else:
                daemon = Baseline(kind, root, work, results, unused_port())
                headers = daemon.headers
            try:
                daemon.start()
                population_started = time.monotonic()
                for index in range(count):
                    path, body = independent_value(index, 4096)
                    if request(daemon.port, "PUT", path, body, headers=headers).status != 201:
                        raise RuntimeError("resident-count population failed")
                observation = {
                    "count": count,
                    "population_seconds": time.monotonic() - population_started,
                    "process": process_usage(daemon.process.pid),
                    "store": file_store(root, kind),
                }
                if len(observation["store"]["objects"]) != count:
                    raise RuntimeError("resident count differs from offered population")

                # Generate expected bytes from fixture inputs, never from the bodies under test.
                for index in (0, count // 2, count - 1):
                    path, body = independent_value(index, 4096)
                    response = request(daemon.port, "GET", path, None, headers=headers)
                    if (
                        response_outcome(
                            "GET", response, ExpectedValue(len(body), hashlib.sha256(body).digest())
                        )
                        != "success"
                    ):
                        raise RuntimeError("resident value unavailable")
                windows = []
                for concurrency in (1, 8):
                    for size_bytes in (4096, 1048576, 8 * 1048576):
                        windows.append(
                            workload(
                                daemon.port,
                                daemon.process.pid,
                                size_bytes,
                                concurrency,
                                16,
                                "GET",
                                key_count=8,
                                headers=headers,
                            )
                        )
                        windows.append(
                            workload(
                                daemon.port,
                                daemon.process.pid,
                                size_bytes,
                                concurrency,
                                16,
                                "PUT",
                                key_count=8,
                                headers=headers,
                            )
                        )
                windows.append(
                    workload(
                        daemon.port,
                        daemon.process.pid,
                        4096,
                        8,
                        128,
                        "GET",
                        key_count=16,
                        cold_pages_root=root,
                        headers=headers,
                    )
                )
                if any(window["successful"] != window["offered"] for window in windows):
                    raise RuntimeError("healthy transfer lost successful work")
                observation["windows"] = windows
                observation["restart_outcome"] = "pending"
                write_json(results / f"resident-{count}.json", observation)
                started = time.monotonic()
                try:
                    daemon.stop(crash=True)
                    daemon.start()
                    path, body = independent_value(0, 4096)
                    response = request(daemon.port, "GET", path, None, headers=headers)
                    if (
                        response_outcome(
                            "GET", response, ExpectedValue(len(body), hashlib.sha256(body).digest())
                        )
                        != "success"
                    ):
                        raise RuntimeError("restart lost a retained complete value")
                except Exception:
                    observation["restart_outcome"] = "failed"
                    raise
                else:
                    observation["restart_outcome"] = "verified_hit"
                finally:
                    observation["restart_seconds"] = time.monotonic() - started
                    write_json(results / f"resident-{count}.json", observation)
            finally:
                daemon.stop()
        root = work / f"{kind}-{repetition}-churn"
        root.mkdir()
        daemon = (
            Daemon(root, CHURN_QUOTA_BYTES, entries_max=512)
            if kind == "kuna"
            else Baseline(kind, root, work, results, unused_port())
        )
        headers = {} if kind == "kuna" else daemon.headers
        try:
            daemon.start()
            churn = churn_window(daemon.port, daemon.process.pid, headers)
            churn["store"] = file_store(root, kind)
            churn["configured_logical_budget_bytes"] = CHURN_QUOTA_BYTES if kind == "kuna" else None
            write_json(results / "churn.json", churn)
        finally:
            daemon.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", choices=("baseline", "all"), default="all")
    parser.add_argument("--repetitions", type=int, choices=range(1, 4), default=3)
    arguments = parser.parse_args()
    evidence = Path(os.environ["KUNA_ARTIFACT_DIR"]).resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    if any(evidence.iterdir()):
        parser.error("comparison evidence directory must be empty")
    affinity = sorted(os.sched_getaffinity(0))
    os.sched_setaffinity(0, affinity[:2])
    configuration = {
        **vars(arguments),
        "resident_counts": RESIDENT_COUNTS,
        "churn_quota_bytes": CHURN_QUOTA_BYTES,
        "recovery_observer_polls": RECOVERY_OBSERVER_POLLS,
        "original_cpu_affinity": affinity,
        "binaries": {
            name: hashlib.sha256(Path(os.environ[name]).read_bytes()).hexdigest()
            for name in ("DUFS_BINARY", "REDIS_BINARY", "REDIS_CLI_BINARY", "SCCACHE_BINARY")
        },
        "memory_conditions": "shared queue cgroup, no per-server memory cap; RSS excludes page cache",
    }
    identity = measurement_identity(evidence, configuration)
    identity["storage_mount"] = subprocess.check_output(
        ["findmnt", "-T", str(Path.cwd()), "-n", "-o", "SOURCE,FSTYPE,OPTIONS"], text=True
    ).strip()
    if identity["storage_mount"].split()[1] != "ext4":
        parser.error("comparison requires an owned local ext4 checkout, not tmpfs")
    cgroup = Path("/sys/fs/cgroup") / Path("/proc/self/cgroup").read_text().strip().split("::", 1)[
        1
    ].lstrip("/")
    identity["cgroup"] = {
        name: (cgroup / name).read_text() if (cgroup / name).is_file() else "unavailable"
        for name in ("memory.max", "memory.swap.max", "cpu.max", "memory.stat", "memory.current")
    }
    write_json(evidence / "identity.json", identity)
    kinds = ["dufs", "redis", "local"]
    if arguments.phase == "all":
        kinds.append("kuna")
    with (
        tempfile.TemporaryDirectory(prefix="kuna-comparison-", dir=Path.cwd()) as directory,
        tempfile.TemporaryDirectory(prefix="kuna-socket-") as runtime_directory,
    ):
        work = Path(directory)
        socket_root = Path(runtime_directory)
        qualify_dufs(work, evidence / "dufs-qualification", socket_root)
        direct_builds(work, evidence, kinds, arguments.repetitions, socket_root)
        for kind in ("dufs", "kuna") if arguments.phase == "all" else ("dufs",):
            http_experiment(kind, work, evidence, arguments.repetitions)
    write_json(evidence / "comparison-completed.json", {"completed": True, **vars(arguments)})


if __name__ == "__main__":
    main()
