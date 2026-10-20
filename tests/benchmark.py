"""Bounded Linux HTTP workloads over the exact Kuna binary, with owned storage."""

import concurrent.futures
import hashlib
import http.client
import json
import os
import tempfile
import time
from pathlib import Path
from typing import NamedTuple

from client import measurement_identity, process_usage, write_json
from test_server import Daemon, object_path

SUCCESS_STATUS = {"GET": 200, "PUT": 201}
READ_CHUNK_BYTES = 64 * 1024
TRANSFER_QUOTA_BYTES = 1024 * 1048576
PRESSURE_QUOTA_BYTES = 16 * 1048576

# The observer owns this literal rejection expectation, independently of server declarations.
EXPECTED_UPLOAD_REJECTION_SHA256 = hashlib.sha256(b"upload rejected\n").digest()


class ResponseObservation(NamedTuple):
    status: int
    body_bytes: int
    body_sha256: bytes


class ExpectedValue(NamedTuple):
    body_bytes: int
    body_sha256: bytes


def request(
    port: int, method: str, path: str, body: bytes | None, *, headers: dict | None = None
) -> ResponseObservation:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        connection.request(method, path, body, headers=headers or {})
        response = connection.getresponse()
        received_bytes = 0
        digest = hashlib.sha256()
        while block := response.read(READ_CHUNK_BYTES):
            received_bytes += len(block)
            digest.update(block)
        return ResponseObservation(response.status, received_bytes, digest.digest())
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
    include_inspection: bool = False,
    key_count: int | None = None,
    cold_pages_root: Path | None = None,
    headers: dict | None = None,
) -> dict:
    if method not in SUCCESS_STATUS:
        raise KeyError(method)
    key_count = operation_count if key_count is None else key_count
    if not 0 < key_count <= operation_count or concurrency < 1:
        raise ValueError("workload requires positive bounded keys, operations and concurrency")
    preparation_started_at = time.monotonic()
    payloads = {}
    for index in range(key_count):
        identity = f"{size_bytes}-{index}".encode()
        path = object_path(hashlib.sha256(identity).hexdigest())
        payloads[path] = hashlib.shake_256(identity).digest(size_bytes)
    expected_values = {
        path: ExpectedValue(size_bytes, hashlib.sha256(payload).digest())
        for path, payload in payloads.items()
    }
    if method == "GET":
        for path, payload in payloads.items():
            response = request(port, "PUT", path, payload, headers=headers)
            if response.status != SUCCESS_STATUS["PUT"]:
                raise RuntimeError("benchmark preparation failed")

    page_advice_files = 0
    if cold_pages_root is not None:
        for path in cold_pages_root.rglob("*"):
            if path.is_file():
                with path.open("rb") as source:
                    os.fsync(source.fileno())
                    os.posix_fadvise(source.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
                page_advice_files += 1
    preparation_seconds = time.monotonic() - preparation_started_at
    latency_groups = {name: [] for name in ("success", "miss", "rejection", "error", "timeout")}
    inspection_latencies_ms = []
    status_counts = {}
    server_usage_before = process_usage(pid)
    client_usage_before = process_usage(os.getpid())
    window_started_at = time.monotonic()

    def operation(path: str) -> tuple[float, int | None, str, float | None]:
        request_started_at = time.monotonic()
        try:
            response = request(
                port, method, path, payloads[path] if method == "PUT" else None, headers=headers
            )
        except TimeoutError:
            status, outcome = None, "timeout"
        except (OSError, http.client.HTTPException):
            status, outcome = None, "error"
        else:
            status = response.status
            outcome = response_outcome(method, response, expected_values[path])
        elapsed_ms = (time.monotonic() - request_started_at) * 1000
        inspection_latency_ms = None
        if include_inspection:
            inspection_started_at = time.monotonic()
            inspection_response = request(port, "GET", "/_inspect", None)
            if inspection_response.status != 200:
                raise RuntimeError("inspection failed under pressure")
            inspection_latency_ms = (time.monotonic() - inspection_started_at) * 1000

        return elapsed_ms, status, outcome, inspection_latency_ms

    paths = list(payloads)
    # Submit only one batch per worker. Do not retain an unbounded executor queue.
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        for offset in range(0, operation_count, concurrency):
            batch = [
                paths[index % key_count]
                for index in range(offset, min(offset + concurrency, operation_count))
            ]
            for latency_ms, status, outcome, inspection_latency_ms in pool.map(operation, batch):
                latency_groups[outcome].append(latency_ms)
                status_counts[str(status)] = status_counts.get(str(status), 0) + 1
                if inspection_latency_ms is not None:
                    inspection_latencies_ms.append(inspection_latency_ms)
    elapsed_seconds = time.monotonic() - window_started_at
    server_usage_after = process_usage(pid)
    client_usage_after = process_usage(os.getpid())

    successful_count = len(latency_groups["success"])
    rejected_count = len(latency_groups["rejection"])
    client_cpu_seconds = client_usage_after["cpu_seconds"] - client_usage_before["cpu_seconds"]
    service_seconds = sum(sum(values) for values in latency_groups.values()) / 1000
    return {
        "offered": operation_count,
        "admitted": {
            "confirmed": successful_count,
            "unknown": operation_count - successful_count - rejected_count,
        },
        "successful": successful_count,
        "rejected": rejected_count,
        "latency_ms": {name: latency_summary(values) for name, values in latency_groups.items()},
        "client": {
            **client_usage_after,
            "window_cpu_seconds": client_cpu_seconds,
            "cpu_cores_used": client_cpu_seconds / elapsed_seconds,
            "worker_occupancy": service_seconds / (elapsed_seconds * concurrency),
            "load_model": "closed loop, bounded batches; no offered-rate capacity claim",
        },
        "workload": {
            "unique_keys": key_count,
            "size_distribution": [{"body_bytes": size_bytes, "objects": key_count}],
            "unique_body_bytes": key_count * size_bytes,
            "retained_payload_bytes": sum(map(len, payloads.values())),
            "expected_digest_bytes": key_count * 32,
            "preparation_seconds": preparation_seconds,
            "reused_operations": operation_count - key_count,
            "first_offered_put_keys": key_count if method == "PUT" else 0,
            "repeated_put_attempts": operation_count - key_count if method == "PUT" else 0,
            "store_history": "transfer windows share a store; first offered does not mean newly stored",
            "page_cache": (
                "owned files synced then DONTNEED advised; eviction not verified"
                if cold_pages_root is not None
                else "GET prepopulated, likely warm; PUT cache uncontrolled"
            ),
            "page_advice_files": page_advice_files,
        },
        "size_bytes": size_bytes,
        "concurrency": concurrency,
        "operations": operation_count,
        "method": method,
        "pressure": pressure,
        "inspection": include_inspection,
        "seconds": elapsed_seconds,
        "successful_mib_per_second": successful_count * size_bytes / 1048576 / elapsed_seconds,
        "cpu_seconds": server_usage_after["cpu_seconds"] - server_usage_before["cpu_seconds"],
        "statuses": status_counts,
        "process": server_usage_after,
        "inspection_p99_ms": latency_summary(inspection_latencies_ms)["p99"],
    }


def latency_summary(values: list[float]) -> dict:
    ordered = sorted(values)
    return {
        "count": len(ordered),
        "p50": ordered[len(ordered) // 2] if ordered else None,
        "p99": ordered[min(len(ordered) - 1, int(len(ordered) * 0.99))] if ordered else None,
    }


def response_outcome(method: str, response: ResponseObservation, expected: ExpectedValue) -> str:
    status = response.status
    if status == SUCCESS_STATUS[method]:
        if method == "GET":
            if response.body_bytes != expected.body_bytes:
                raise RuntimeError("benchmark download length mismatch")
            if response.body_sha256 != expected.body_sha256:
                raise RuntimeError("benchmark download value mismatch")
        return "success"
    if 200 <= status < 300:
        raise RuntimeError(f"benchmark response violated its admission profile: {status}")
    if method == "GET" and status == 404:
        return "miss"
    # 507 also reports create/publication failures. Only the exact rejection body
    # proves pre-admission rejection, independently of candidate inspection counters.
    if status in {409, 413, 503} or (
        status == 507 and response.body_sha256 == EXPECTED_UPLOAD_REJECTION_SHA256
    ):
        return "rejection"
    return "error"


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
            capacity_bytes = PRESSURE_QUOTA_BYTES if pressure else TRANSFER_QUOTA_BYTES
            daemon = Daemon(root, disk_bytes_max=capacity_bytes)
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
                    if result["successful"] == 0 or (
                        not pressure and result["successful"] != operation_count
                    ):
                        raise RuntimeError("benchmark did not make expected healthy progress")
                    results.append(result)
                # Repeated reads and replacements over a bounded hot set.
                if not pressure:
                    for method in ("PUT", "GET"):
                        result = workload(
                            daemon.port, daemon.process.pid, 65536, 8, 128, method, key_count=16
                        )
                        if result["successful"] != 128:
                            raise RuntimeError("reuse benchmark did not make healthy progress")
                        results.append(result)
                    result = workload(
                        daemon.port, daemon.process.pid, 1048576, 1, 16, "GET", cold_pages_root=root
                    )
                    if result["successful"] != 16:
                        raise RuntimeError("cold-advised benchmark did not make healthy progress")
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
            daemon = Daemon(root, disk_bytes_max=PRESSURE_QUOTA_BYTES)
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
                    include_inspection=enabled,
                )
                if result["successful"] == 0:
                    raise RuntimeError("inspection workload did not make healthy progress")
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
    repetitions = int(os.environ.get("KUNA_BENCH_REPETITIONS", "3"))
    if not 1 <= repetitions <= 5:
        raise ValueError("KUNA_BENCH_REPETITIONS must be between 1 and 5")
    write_json(
        evidence / "benchmark-identity.json",
        measurement_identity(
            evidence,
            {
                "repetitions": repetitions,
                "transfer_quota_bytes": TRANSFER_QUOTA_BYTES,
                "pressure_quota_bytes": PRESSURE_QUOTA_BYTES,
                "response_hashing": True,
            },
        ),
    )
    for repetition in range(repetitions):
        output = evidence / f"bench-repeat-{repetition}"
        output.mkdir(exist_ok=True)
        benchmark(output)
    write_json(
        evidence / "benchmark-completed.json", {"completed": True, "repetitions": repetitions}
    )


if __name__ == "__main__":
    main()
