"""Measure one bounded HTTP window with independent expected response values.

Campaign selection, daemon ownership and completion evidence stay with the campaign.
"""

import concurrent.futures
import hashlib
import http.client
import os
import time
from pathlib import Path
from typing import NamedTuple, TypedDict

from kuna_tooling.http_wire import ResponseObservation, request_connection
from kuna_tooling.measurement import ProcessUsage, process_usage
from kuna_tooling.server import object_path

SUCCESS_STATUS = {"GET": 200, "PUT": 201}

# Keep the expected rejection bytes independent of the server's response definitions.
EXPECTED_UPLOAD_REJECTION_SHA256 = hashlib.sha256(b"upload rejected\n").digest()


class ExpectedValue(NamedTuple):
    body_bytes: int
    body_sha256: bytes


class LatencySummary(TypedDict):
    count: int
    p50: float | None
    p99: float | None


class AdmissionCounts(TypedDict):
    confirmed: int
    unknown: int


class SizeCount(TypedDict):
    body_bytes: int
    objects: int


class WorkloadDescription(TypedDict):
    unique_keys: int
    size_distribution: list[SizeCount]
    unique_body_bytes: int
    retained_payload_bytes: int
    expected_digest_bytes: int
    preparation_seconds: float
    reused_operations: int
    first_offered_put_keys: int
    repeated_put_attempts: int
    store_history: str
    page_cache: str
    page_advice_files: int


class ClientWindowUsage(ProcessUsage):
    window_cpu_seconds: float
    cpu_cores_used: float
    worker_occupancy: float
    load_model: str


class WorkloadResult(TypedDict):
    offered: int
    admitted: AdmissionCounts
    successful: int
    rejected: int
    latency_ms: dict[str, LatencySummary]
    client: ClientWindowUsage
    workload: WorkloadDescription
    size_bytes: int
    concurrency: int
    operations: int
    method: str
    pressure: bool
    inspection: bool
    seconds: float
    successful_mib_per_second: float
    cpu_seconds: float
    statuses: dict[str, int]
    process: ProcessUsage
    inspection_count: int
    inspection_p99_ms: float | None


def request(port: int, method: str, path: str, body: bytes | None) -> ResponseObservation:
    return request_connection(
        http.client.HTTPConnection("127.0.0.1", port, timeout=30), method, path, body
    )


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
) -> WorkloadResult:
    if method not in SUCCESS_STATUS:
        raise KeyError(method)
    key_count = operation_count if key_count is None else key_count
    if not 0 < key_count <= operation_count or concurrency < 1:
        raise ValueError("workload requires positive bounded keys, operations and concurrency")

    preparation_started_at_seconds = time.monotonic()
    payloads_by_path: dict[str, bytes] = {}
    for index in range(key_count):
        identity = f"{size_bytes}-{index}".encode()
        path = object_path(hashlib.sha256(identity).hexdigest())
        payloads_by_path[path] = hashlib.shake_256(identity).digest(size_bytes)
    expected_values_by_path = {
        path: ExpectedValue(size_bytes, hashlib.sha256(payload).digest())
        for path, payload in payloads_by_path.items()
    }

    if method == "GET":
        for path, payload in payloads_by_path.items():
            response = request(port, "PUT", path, payload)
            if response.status != SUCCESS_STATUS["PUT"]:
                raise RuntimeError("benchmark preparation failed")

    page_advice_file_count = 0
    if cold_pages_root is not None:
        for path in cold_pages_root.rglob("*"):
            if path.is_file():
                with path.open("rb") as source:
                    os.fsync(source.fileno())
                    os.posix_fadvise(source.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
                page_advice_file_count += 1
    preparation_elapsed_seconds = time.monotonic() - preparation_started_at_seconds

    outcome_latencies_ms: dict[str, list[float]] = {
        name: [] for name in ("success", "miss", "rejection", "error", "timeout")
    }
    inspection_latencies_ms: list[float] = []
    status_counts: dict[str, int] = {}
    attempted_paths: set[str] = set()

    server_usage_before = process_usage(pid)
    client_usage_before = process_usage(os.getpid())
    window_started_at_seconds = time.monotonic()

    def execute_operation(path: str) -> tuple[str, float, int | None, str, float | None]:
        request_started_at_seconds = time.monotonic()
        try:
            response = request(
                port, method, path, payloads_by_path[path] if method == "PUT" else None
            )
        except TimeoutError:
            status, outcome = None, "timeout"
        except (OSError, http.client.HTTPException):
            status, outcome = None, "error"
        else:
            status = response.status
            outcome = response_outcome(method, response, expected_values_by_path[path])

        request_elapsed_ms = (time.monotonic() - request_started_at_seconds) * 1000

        inspection_latency_ms = None
        if include_inspection:
            inspection_started_at_seconds = time.monotonic()
            inspection_response = request(port, "GET", "/_inspect", None)
            if inspection_response.status != 200:
                raise RuntimeError("inspection failed under pressure")
            inspection_latency_ms = (time.monotonic() - inspection_started_at_seconds) * 1000

        return path, request_elapsed_ms, status, outcome, inspection_latency_ms

    paths = list(payloads_by_path)
    # Drain each batch before submitting the next so the executor queue stays bounded.
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as workers:
        for batch_start in range(0, operation_count, concurrency):
            batch_end = min(batch_start + concurrency, operation_count)
            batch_paths = [paths[index % key_count] for index in range(batch_start, batch_end)]
            for path, request_elapsed_ms, status, outcome, inspection_latency_ms in workers.map(
                execute_operation, batch_paths
            ):
                attempted_paths.add(path)
                outcome_latencies_ms[outcome].append(request_elapsed_ms)
                status_counts[str(status)] = status_counts.get(str(status), 0) + 1
                if inspection_latency_ms is not None:
                    inspection_latencies_ms.append(inspection_latency_ms)

    window_elapsed_seconds = time.monotonic() - window_started_at_seconds
    server_usage_after = process_usage(pid)
    client_usage_after = process_usage(os.getpid())

    attempted_key_count = len(attempted_paths)
    reused_operation_count = sum(status_counts.values()) - attempted_key_count
    successful_count = len(outcome_latencies_ms["success"])
    rejected_count = len(outcome_latencies_ms["rejection"])
    successful_body_bytes = successful_count * size_bytes
    client_cpu_seconds = client_usage_after["cpu_seconds"] - client_usage_before["cpu_seconds"]
    worker_service_seconds = (
        sum(sum(latencies) for latencies in outcome_latencies_ms.values()) / 1000
    )

    return {
        "offered": operation_count,
        "admitted": {
            "confirmed": successful_count,
            "unknown": operation_count - successful_count - rejected_count,
        },
        "successful": successful_count,
        "rejected": rejected_count,
        "latency_ms": {
            name: latency_summary(values) for name, values in outcome_latencies_ms.items()
        },
        "client": {
            **client_usage_after,
            "window_cpu_seconds": client_cpu_seconds,
            "cpu_cores_used": client_cpu_seconds / window_elapsed_seconds,
            "worker_occupancy": worker_service_seconds / (window_elapsed_seconds * concurrency),
            "load_model": "closed loop, bounded batches; no offered-rate capacity claim",
        },
        "workload": {
            "unique_keys": attempted_key_count,
            "size_distribution": [{"body_bytes": size_bytes, "objects": attempted_key_count}],
            "unique_body_bytes": attempted_key_count * size_bytes,
            "retained_payload_bytes": sum(map(len, payloads_by_path.values())),
            "expected_digest_bytes": len(expected_values_by_path) * 32,
            "preparation_seconds": preparation_elapsed_seconds,
            "reused_operations": reused_operation_count,
            "first_offered_put_keys": attempted_key_count if method == "PUT" else 0,
            "repeated_put_attempts": reused_operation_count if method == "PUT" else 0,
            "store_history": "transfer windows share a store; first offered does not mean newly stored",
            "page_cache": (
                "owned files synced then DONTNEED advised; eviction not verified"
                if cold_pages_root is not None
                else "GET prepopulated, likely warm; PUT cache uncontrolled"
            ),
            "page_advice_files": page_advice_file_count,
        },
        "size_bytes": size_bytes,
        "concurrency": concurrency,
        "operations": operation_count,
        "method": method,
        "pressure": pressure,
        "inspection": include_inspection,
        "seconds": window_elapsed_seconds,
        "successful_mib_per_second": successful_body_bytes / 1048576 / window_elapsed_seconds,
        "cpu_seconds": server_usage_after["cpu_seconds"] - server_usage_before["cpu_seconds"],
        "statuses": status_counts,
        "process": server_usage_after,
        "inspection_count": len(inspection_latencies_ms),
        "inspection_p99_ms": latency_summary(inspection_latencies_ms)["p99"],
    }


def latency_summary(values: list[float]) -> LatencySummary:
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

    # 507 can also mean file creation or publication failed. Only the exact rejection body
    # proves rejection before admission, without trusting the server's inspection counters.
    if status in {409, 413, 503} or (
        status == 507 and response.body_sha256 == EXPECTED_UPLOAD_REJECTION_SHA256
    ):
        return "rejection"
    return "error"
