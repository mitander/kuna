"""Candidate conformance and matched HTTP experiment, reusing the client harness."""

import concurrent.futures
import hashlib
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cache-client"))
from run import Experiment, write_json
from test_server import BINARY, Daemon, object_path, unused_port


class CandidateExperiment(Experiment):
    def __init__(self, work: Path, evidence: Path):
        super().__init__(work, evidence)
        self.daemon = None

    def start_backend(self, root_name: str) -> None:
        root = self.work / root_name
        root.mkdir(exist_ok=True)
        self.daemon = Daemon(root)
        self.daemon.port = self.backend_port
        self.daemon.start()
        self.backend = self.daemon.process

    def stop_backend(self) -> None:
        if self.daemon is not None:
            self.daemon.stop(crash=True)
            self.daemon = None
        self.backend = None

    def build(self, name: str, mode: str | None, **options) -> None:
        super().build(name, mode, **options)
        if mode is None:
            return
        stats = self.results[-1]["stats"]["stats"]
        expected_hits = 33 if name in {"candidate-warm", "candidate-crash-restart"} else 0
        actual_hits = sum(stats["cache_hits"]["counts"].values())
        if stats["cache_write_errors"] or actual_hits != expected_hits:
            raise RuntimeError(f"{name}: client conformance failed, inspect stats and HTTP trace")

    def capture(self, name: str) -> None:
        status, body = self.daemon.request("GET", "/_inspect")
        if status != 200:
            raise RuntimeError("diagnostic capture failed")
        write_json(self.evidence / f"{name}-capture.json", json.loads(body))

    def run(self) -> None:
        self.start_backend("candidate-cache")
        self.build("uncached-clean", None)
        self.build("candidate-populate", "webdav")
        self.build("candidate-warm", "webdav")
        self.capture("warm")
        self.stop_backend()
        self.start_backend("candidate-cache")
        self.build("candidate-crash-restart", "webdav")
        self.stop_backend()
        self.start_backend("candidate-empty")
        self.build("candidate-empty-restart", "webdav")

        source = self.work / "probe.rs"
        source.write_text("pub fn cached_value() -> u32 { 42 }\n")
        interrupted = self.probe("candidate-interrupted", interrupt=True)
        if interrupted["stats"]["stats"]["cache_write_errors"] != 1:
            raise RuntimeError("interruption did not produce the expected client write failure")
        faults = [record for record in self.proxy.records if record.get("fault")]
        if len(faults) != 1:
            raise RuntimeError("expected one interrupted upload")
        fault = faults[0]
        status, body = self.daemon.request("GET", fault["path"])
        if status != 404:
            raise RuntimeError(f"incomplete object was visible: {status}, {len(body)} bytes")
        self.capture("interrupted")
        repaired = self.probe("candidate-repaired")
        warm = self.probe("candidate-probe-warm")
        if not (
            interrupted["artifact_sha256"] == repaired["artifact_sha256"] == warm["artifact_sha256"]
        ):
            raise RuntimeError("compiler output changed after interrupted upload")
        if sum(warm["stats"]["stats"]["cache_hits"]["counts"].values()) != 1:
            raise RuntimeError("repaired probe did not hit")
        source.write_text("pub fn cached_value() -> u32 { not_valid_rust }\n")
        invalid = self.probe("candidate-invalid-source", expect_success=False)
        invalid_log = (self.evidence / "candidate-invalid-source.log").read_text()
        invalid_hits = sum(invalid["stats"]["stats"]["cache_hits"]["counts"].values())
        if (
            invalid["exit_code"] == 0
            or invalid["artifact_sha256"] is not None
            or invalid_hits != 0
            or "E0425" not in invalid_log
        ):
            raise RuntimeError("invalid source did not produce an independent compiler failure")
        source.write_text("pub fn cached_value() -> u32 { 42 }\n")
        unavailable = self.probe("candidate-unavailable-runtime", stop_backend=True)
        if unavailable["artifact_sha256"] != warm["artifact_sha256"]:
            raise RuntimeError("runtime fallback output differs")
        startup = self.command(
            [self.sccache, "--start-server"],
            "candidate-unavailable-startup",
            environment=self.cache_environment("webdav"),
            expect_success=False,
        )
        if startup["exit_code"] == 0:
            self.cache_active = True
            raise RuntimeError("unexpected startup success against absent server")
        self.save_result("candidate-unavailable-startup", startup)
        clean = [result for result in self.results if "binary_sha256" in result]
        if len({result["binary_sha256"] for result in clean}) != 1:
            raise RuntimeError("clean-build executable hashes differ")
        for result in clean:
            if result["name"] in {"candidate-warm", "candidate-crash-restart"}:
                stats = result["stats"]["stats"]
                if sum(stats["cache_hits"]["counts"].values()) != 33:
                    raise RuntimeError(f"{result['name']}: expected 33 real compiler hits")
        write_json(
            self.evidence / "client-completed.json",
            {"completed": True, "builds": len(clean), "fault": fault},
        )


def process_usage(pid: int) -> dict:
    fields = Path(f"/proc/{pid}/stat").read_text().split()
    ticks = os.sysconf("SC_CLK_TCK")
    status = Path(f"/proc/{pid}/status").read_text().splitlines()
    memory = {}
    for line in status:
        name, _, value = line.partition(":")
        if name in {"VmRSS", "VmHWM", "RssAnon", "RssFile"}:
            memory[name + "_bytes"] = int(value.split()[0]) * 1024
    return {"cpu_seconds": (int(fields[13]) + int(fields[14])) / ticks, **memory}


def request(port: int, method: str, path: str, body: bytes | None) -> tuple[int, int]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        connection.request(method, path, body)
        response = connection.getresponse()
        count = 0
        while block := response.read(65536):
            count += len(block)
        return response.status, count
    finally:
        connection.close()


def workload(
    port: int,
    pid: int,
    size: int,
    concurrency: int,
    count: int,
    method: str,
    *,
    pressure: bool = False,
    inspect: bool = False,
) -> dict:
    payload = b"x" * size
    allowed_statuses = {200, 201, 204}
    if pressure:
        allowed_statuses.update({503, 507})
    paths = [
        object_path(hashlib.sha256(f"{size}-{index}".encode()).hexdigest())
        for index in range(count)
    ]
    if method == "GET":
        for path in paths:
            status, _ = request(port, "PUT", path, payload)
            if status not in (200, 201, 204):
                raise RuntimeError("benchmark preparation failed")
    latencies = []
    inspection_ms = []
    statuses = {}
    before = process_usage(pid)
    started = time.monotonic()

    def operation(path: str) -> tuple[float, int, int, float | None]:
        start = time.monotonic()
        status, received = request(port, method, path, payload if method == "PUT" else None)
        elapsed_ms = (time.monotonic() - start) * 1000
        inspect_ms = None
        if inspect:
            inspect_start = time.monotonic()
            inspection_status, _ = request(port, "GET", "/_inspect", None)
            if inspection_status != 200:
                raise RuntimeError("inspection failed under pressure")
            inspect_ms = (time.monotonic() - inspect_start) * 1000
        if status not in allowed_statuses:
            raise RuntimeError(f"benchmark response violated its admission profile: {status}")
        if method == "GET" and status == 200 and received != size:
            raise RuntimeError("short benchmark download")
        return elapsed_ms, status, received, inspect_ms

    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        for latency, status, _received, inspect_ms in pool.map(operation, paths):
            latencies.append(latency)
            statuses[str(status)] = statuses.get(str(status), 0) + 1
            if inspect_ms is not None:
                inspection_ms.append(inspect_ms)
    elapsed = time.monotonic() - started
    after = process_usage(pid)
    latencies.sort()
    succeeded = sum(value for status, value in statuses.items() if int(status) < 300)
    return {
        "size_bytes": size,
        "concurrency": concurrency,
        "operations": count,
        "method": method,
        "pressure": pressure,
        "inspection": inspect,
        "seconds": elapsed,
        "successful_mib_per_second": succeeded * size / 1048576 / elapsed,
        "cpu_seconds": after["cpu_seconds"] - before["cpu_seconds"],
        "p50_ms": latencies[len(latencies) // 2],
        "p99_ms": latencies[min(len(latencies) - 1, int(len(latencies) * 0.99))],
        "statuses": statuses,
        "process": after,
        "inspection_p99_ms": sorted(inspection_ms)[
            min(len(inspection_ms) - 1, int(len(inspection_ms) * 0.99))
        ]
        if inspection_ms
        else None,
    }


def candidate_capture(port: int) -> dict:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("GET", "/_inspect")
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError("candidate inspection failed")
        return json.loads(response.read())
    finally:
        connection.close()


def require_stable_allocations(initial: dict, final: dict) -> None:
    # Measure a warmed service window, not a language-specific startup allocation count.
    for field in ("application_allocations", "application_allocated_bytes"):
        if initial[field] != final[field]:
            raise RuntimeError(
                f"steady allocator growth: {field}: {initial[field]} -> {final[field]}"
            )


def benchmark(evidence: Path) -> None:
    results = []
    with tempfile.TemporaryDirectory(prefix="stuva-bench-") as directory:
        for backend in ("candidate", "rclone"):
            for pressure in (False, True):
                root = Path(directory) / f"{backend}-{pressure}"
                root.mkdir()
                port = unused_port()
                if backend == "candidate":
                    argv = [
                        str(BINARY),
                        str(root),
                        str(port),
                        str(16 * 1048576 if pressure else 1024 * 1048576),
                    ]
                else:
                    argv = [
                        os.environ["RCLONE_BINARY"],
                        "serve",
                        "webdav",
                        str(root),
                        "--addr",
                        f"127.0.0.1:{port}",
                        "--config",
                        "/dev/null",
                        "--vfs-cache-mode",
                        "off",
                    ]
                scenarios = (
                    [(65536, 8, 384, "PUT")]
                    if pressure
                    else [
                        (size, concurrency, count, method)
                        for size, count in ((4096, 64), (1048576, 32), (8388608, 16))
                        for concurrency in (1, 8)
                        for method in ("PUT", "GET")
                    ]
                )
                if backend == "rclone":
                    # Materialize virtual collections before rclone caches directory
                    # listings. This setup is outside the timed workload.
                    for size, _, count, _ in scenarios:
                        for index in range(count):
                            key = hashlib.sha256(f"{size}-{index}".encode()).hexdigest()
                            (root / object_path(key).lstrip("/")).parent.mkdir(
                                parents=True, exist_ok=True
                            )
                with (evidence / f"bench-{backend}-{pressure}.log").open("wb") as log:
                    process = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT)
                    try:
                        for _ in range(100):
                            if process.poll() is not None:
                                raise RuntimeError("benchmark server exited")
                            try:
                                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                                    break
                            except OSError:
                                time.sleep(0.05)
                        if backend == "candidate":
                            initial = candidate_capture(port)
                            write_json(evidence / f"bench-initial-capture-{pressure}.json", initial)
                        for size, concurrency, count, method in scenarios:
                            result = workload(
                                port,
                                process.pid,
                                size,
                                concurrency,
                                count,
                                method,
                                pressure=pressure,
                            )
                            results.append({"backend": backend, **result})
                        if backend == "candidate":
                            capture = candidate_capture(port)
                            require_stable_allocations(initial, capture)
                            write_json(evidence / f"bench-capture-{pressure}.json", capture)
                        write_json(evidence / "benchmark.json", results)
                    finally:
                        process.terminate()
                        process.wait(timeout=10)
        # Isolate inspection cost with identical empty stores and offered uploads.
        # This includes the added HTTP round trips, not only serialization CPU.
        for enabled in (False, True):
            root = Path(directory) / f"inspection-{enabled}"
            root.mkdir()
            daemon = Daemon(root, capacity=16 * 1048576)
            try:
                daemon.start()
                initial = candidate_capture(daemon.port)
                write_json(evidence / f"inspection-initial-{enabled}-capture.json", initial)
                result = workload(
                    daemon.port,
                    daemon.process.pid,
                    65536,
                    8,
                    384,
                    "PUT",
                    pressure=True,
                    inspect=enabled,
                )
                results.append(
                    {
                        "backend": "candidate",
                        "comparison": "inspection_pair",
                        "initial_store": "empty",
                        **result,
                    }
                )
                capture = candidate_capture(daemon.port)
                require_stable_allocations(initial, capture)
                write_json(evidence / f"inspection-{enabled}-capture.json", capture)
                write_json(evidence / "benchmark.json", results)
            finally:
                daemon.stop()


def main() -> None:
    evidence = Path(os.environ["INFRA_ARTIFACT_DIR"]).resolve()
    lane = os.environ.get("STUVA_EXPERIMENT", "all")
    if lane not in {"all", "client", "bench"}:
        raise ValueError("STUVA_EXPERIMENT must be all, client or bench")
    if lane in {"all", "client"}:
        with tempfile.TemporaryDirectory(prefix="stuva-candidate-") as directory:
            experiment = CandidateExperiment(Path(directory), evidence)
            try:
                experiment.run()
            finally:
                experiment.close()
    if lane in {"all", "bench"}:
        benchmark(evidence)
    write_json(evidence / "native-completed.json", {"completed": True})


if __name__ == "__main__":
    main()
