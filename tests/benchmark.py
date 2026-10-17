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

SUCCESS_STATUS = {"GET": 200, "PUT": 201}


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


def request(port: int, method: str, path: str, body: bytes | None) -> tuple[int, int, bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        connection.request(method, path, body)
        response = connection.getresponse()
        received_bytes = 0
        digest = hashlib.sha256()
        while block := response.read(65536):
            received_bytes += len(block)
            digest.update(block)
        return response.status, received_bytes, digest.digest()
    finally:
        connection.close()


def workload(
    port: int,
    pid: int,
    size_bytes: int,
    concurrency: int,
    operation_count: int,
    method: str,
    *,
    pressure: bool = False,
    inspect: bool = False,
) -> dict:
    success_status = SUCCESS_STATUS[method]
    allowed_statuses = {success_status}
    if pressure:
        allowed_statuses.update({503, 507})

    payloads = {}
    for index in range(operation_count):
        identity = f"{size_bytes}-{index}".encode()
        path = object_path(hashlib.sha256(identity).hexdigest())
        payloads[path] = hashlib.shake_256(identity).digest(size_bytes)
    expected_digests = {
        path: hashlib.sha256(payload).digest() for path, payload in payloads.items()
    }
    if method == "GET":
        for path, payload in payloads.items():
            status, _, _ = request(port, "PUT", path, payload)
            if status != SUCCESS_STATUS["PUT"]:
                raise RuntimeError("benchmark preparation failed")

    latencies_ms = []
    inspection_latencies_ms = []
    status_counts = {}
    server_usage_before = process_usage(pid)
    window_started_at = time.monotonic()

    def operation(path: str) -> tuple[float, int, float | None]:
        request_started_at = time.monotonic()
        status, received_bytes, digest = request(
            port, method, path, payloads[path] if method == "PUT" else None
        )
        elapsed_ms = (time.monotonic() - request_started_at) * 1000
        inspection_latency_ms = None
        if inspect:
            inspection_started_at = time.monotonic()
            inspection_status, _, _ = request(port, "GET", "/_inspect", None)
            if inspection_status != 200:
                raise RuntimeError("inspection failed under pressure")
            inspection_latency_ms = (time.monotonic() - inspection_started_at) * 1000

        if status not in allowed_statuses:
            raise RuntimeError(f"benchmark response violated its admission profile: {status}")
        if method == "GET" and status == success_status:
            if received_bytes != size_bytes:
                raise RuntimeError("benchmark download length mismatch")
            if digest != expected_digests[path]:
                raise RuntimeError("benchmark download value mismatch")
        return elapsed_ms, status, inspection_latency_ms

    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        for latency_ms, status, inspection_latency_ms in pool.map(operation, payloads):
            latencies_ms.append(latency_ms)
            status_counts[str(status)] = status_counts.get(str(status), 0) + 1
            if inspection_latency_ms is not None:
                inspection_latencies_ms.append(inspection_latency_ms)
    elapsed_seconds = time.monotonic() - window_started_at
    server_usage_after = process_usage(pid)

    latencies_ms.sort()
    succeeded = status_counts.get(str(success_status), 0)
    inspection_p99_ms = None
    if inspection_latencies_ms:
        inspection_latencies_ms.sort()
        index = min(len(inspection_latencies_ms) - 1, int(len(inspection_latencies_ms) * 0.99))
        inspection_p99_ms = inspection_latencies_ms[index]

    return {
        "size_bytes": size_bytes,
        "concurrency": concurrency,
        "operations": operation_count,
        "method": method,
        "pressure": pressure,
        "inspection": inspect,
        "seconds": elapsed_seconds,
        "successful_mib_per_second": succeeded * size_bytes / 1048576 / elapsed_seconds,
        "cpu_seconds": server_usage_after["cpu_seconds"] - server_usage_before["cpu_seconds"],
        "p50_ms": latencies_ms[len(latencies_ms) // 2],
        "p99_ms": latencies_ms[min(len(latencies_ms) - 1, int(len(latencies_ms) * 0.99))],
        "statuses": status_counts,
        "process": server_usage_after,
        "inspection_p99_ms": inspection_p99_ms,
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
                    (size_bytes, concurrency, operation_count, method)
                    for size_bytes, operation_count in ((4096, 64), (1048576, 32), (8388608, 16))
                    for concurrency in (1, 8)
                    for method in ("PUT", "GET")
                ]
            )
            daemon = Daemon(root, capacity=16 * 1048576 if pressure else 1024 * 1048576)
            try:
                daemon.start()
                initial = capture(daemon.port)
                write_json(evidence / f"bench-initial-capture-{pressure}.json", initial)
                for size_bytes, concurrency, operation_count, method in scenarios:
                    result = workload(
                        daemon.port,
                        daemon.process.pid,
                        size_bytes,
                        concurrency,
                        operation_count,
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
    evidence = Path(os.environ["KUNA_ARTIFACT_DIR"]).resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    benchmark(evidence)
    write_json(evidence / "benchmark-completed.json", {"completed": True})


if __name__ == "__main__":
    main()
