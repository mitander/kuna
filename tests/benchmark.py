"""Bounded Linux HTTP workloads over the exact Kuna binary, with owned storage."""

import concurrent.futures
import hashlib
import http.client
import json
import os
import tempfile
import time
from pathlib import Path

from client import write_json
from test_server import Daemon, object_path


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


def capture(port: int) -> dict:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("GET", "/_inspect")
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError("inspection failed")
        return json.loads(response.read())
    finally:
        connection.close()


def require_stable_allocations(initial: dict, final: dict) -> None:
    for field in ("application_allocations", "application_allocated_bytes"):
        if initial[field] != final[field]:
            raise RuntimeError(
                f"steady allocator growth: {field}: {initial[field]} -> {final[field]}"
            )


def benchmark(evidence: Path) -> None:
    results = []
    with tempfile.TemporaryDirectory(prefix="kuna-bench-") as directory:
        for pressure in (False, True):
            root = Path(directory) / f"transfer-{pressure}"
            root.mkdir()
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
            daemon = Daemon(root, capacity=16 * 1048576 if pressure else 1024 * 1048576)
            try:
                daemon.start()
                initial = capture(daemon.port)
                write_json(evidence / f"bench-initial-capture-{pressure}.json", initial)
                for size, concurrency, count, method in scenarios:
                    result = workload(
                        daemon.port,
                        daemon.process.pid,
                        size,
                        concurrency,
                        count,
                        method,
                        pressure=pressure,
                    )
                    results.append(result)
                final = capture(daemon.port)
                require_stable_allocations(initial, final)
                write_json(evidence / f"bench-capture-{pressure}.json", final)
                write_json(evidence / "benchmark.json", results)
            finally:
                daemon.stop()

        # Match empty stores and offered uploads. This includes added HTTP round trips.
        for enabled in (False, True):
            root = Path(directory) / f"inspection-{enabled}"
            root.mkdir()
            daemon = Daemon(root, capacity=16 * 1048576)
            try:
                daemon.start()
                initial = capture(daemon.port)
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
                    {"comparison": "inspection_pair", "initial_store": "empty", **result}
                )
                final = capture(daemon.port)
                require_stable_allocations(initial, final)
                write_json(evidence / f"inspection-{enabled}-capture.json", final)
                write_json(evidence / "benchmark.json", results)
            finally:
                daemon.stop()


def main() -> None:
    evidence = Path(os.environ["INFRA_ARTIFACT_DIR"]).resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    benchmark(evidence)
    write_json(evidence / "benchmark-completed.json", {"completed": True})


if __name__ == "__main__":
    main()
