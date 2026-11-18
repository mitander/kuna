"""Measure one bounded HTTP window with independent expected response values.

Campaign selection, daemon ownership and completion evidence stay with benchmark.py.
"""

import concurrent.futures
import hashlib
import http.client
import os
import socket
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple, TypedDict

from kuna_tooling.measurement import ProcessUsage, process_usage
from kuna_tooling.server import object_path

SUCCESS_STATUS = {"GET": 200, "PUT": 201}
READ_CHUNK_BYTES = 64 * 1024

# Keep the expected rejection bytes independent of the server's response definitions.
EXPECTED_UPLOAD_REJECTION_SHA256 = hashlib.sha256(b"upload rejected\n").digest()


class ResponseObservation(NamedTuple):
    status: int
    body_bytes: int
    body_sha256: bytes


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
    inspection_p99_ms: float | None


def request(port: int, method: str, path: str, body: bytes | None) -> ResponseObservation:
    return request_connection(
        http.client.HTTPConnection("127.0.0.1", port, timeout=30), method, path, body
    )


def request_connection(
    connection: http.client.HTTPConnection,
    method: str,
    path: str,
    body: bytes | None,
    headers: dict[str, str] | None = None,
) -> ResponseObservation:
    """Consume and close one connection, hashing a streamed response without retaining its body."""
    try:
        connection.request(method, path, body, headers or {})
        response = connection.getresponse()

        response_body_bytes = 0
        response_body_digest = hashlib.sha256()
        while body_chunk := response.read(READ_CHUNK_BYTES):
            response_body_bytes += len(body_chunk)
            response_body_digest.update(body_chunk)
        if response.length not in (None, 0):
            raise http.client.IncompleteRead(b"", response.length)
        return ResponseObservation(
            response.status, response_body_bytes, response_body_digest.digest()
        )
    finally:
        connection.close()


def request_with_deadline(
    connection: http.client.HTTPConnection,
    method: str,
    path: str,
    body: bytes | None,
    headers: dict[str, str] | None = None,
    *,
    timeout_seconds: float = 5,
) -> ResponseObservation:
    """Bound a numeric-loopback HTTP(S) request, including slow headers and trickled bodies.

    TCP connection and TLS handshake each get at most half the remaining budget. Once connected,
    an owned duplicate can shut down the transport even after HTTPResponse takes over the socket.
    The watchdog retires before its descriptor closes. This cancels client waiting, not server I/O.
    """
    with bounded_connection(connection, timeout_seconds):
        return request_connection(connection, method, path, body, headers)


@contextmanager
def bounded_connection(
    connection: http.client.HTTPConnection, timeout_seconds: float
) -> Generator[http.client.HTTPConnection, None, None]:
    """Retain the deadline across split header, prefix and body observations."""
    if connection.host != "127.0.0.1" or timeout_seconds <= 0:
        raise ValueError("deadline requests require numeric loopback and a positive budget")
    deadline = time.monotonic() + timeout_seconds
    connection.timeout = timeout_seconds / 2
    try:
        connection.connect()
        if connection.sock is None:
            raise RuntimeError("deadline request did not acquire its transport")
        remaining_seconds = deadline - time.monotonic()
        if remaining_seconds <= 0:
            raise TimeoutError("absolute request deadline expired during connection")
        connection.sock.settimeout(remaining_seconds)
        with socket.socket(fileno=os.dup(connection.sock.fileno())) as cancellation:
            expired = threading.Event()

            def expire() -> None:
                expired.set()
                try:
                    cancellation.shutdown(socket.SHUT_RDWR)
                except OSError:
                    # A peer may already have closed. The request still owns closure and the error.
                    pass

            watchdog = threading.Timer(remaining_seconds, expire)
            watchdog.start()
            try:
                try:
                    yield connection
                finally:
                    if expired.is_set():
                        raise TimeoutError("absolute request deadline expired")
            finally:
                watchdog.cancel()
                watchdog.join()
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
) -> WorkloadResult:
    if method not in SUCCESS_STATUS:
        raise KeyError(method)
    key_count = operation_count if key_count is None else key_count
    if not 0 < key_count <= operation_count or concurrency < 1:
        raise ValueError("workload requires positive bounded keys, operations and concurrency")

    preparation_started_at_seconds = time.monotonic()
    payloads: dict[str, bytes] = {}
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
    server_usage_before = process_usage(pid)
    client_usage_before = process_usage(os.getpid())
    window_started_at_seconds = time.monotonic()

    def operation(path: str) -> tuple[float, int | None, str, float | None]:
        request_started_at_seconds = time.monotonic()
        try:
            response = request(port, method, path, payloads[path] if method == "PUT" else None)
        except TimeoutError:
            status, outcome = None, "timeout"
        except (OSError, http.client.HTTPException):
            status, outcome = None, "error"
        else:
            status = response.status
            outcome = response_outcome(method, response, expected_values[path])

        request_elapsed_ms = (time.monotonic() - request_started_at_seconds) * 1000

        inspection_latency_ms = None
        if include_inspection:
            inspection_started_at_seconds = time.monotonic()
            inspection_response = request(port, "GET", "/_inspect", None)
            if inspection_response.status != 200:
                raise RuntimeError("inspection failed under pressure")
            inspection_latency_ms = (time.monotonic() - inspection_started_at_seconds) * 1000

        return request_elapsed_ms, status, outcome, inspection_latency_ms

    paths = list(payloads)

    # Keep one batch at a time so the executor queue cannot grow without a bound.
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        for offset in range(0, operation_count, concurrency):
            batch_paths = [
                paths[index % key_count]
                for index in range(offset, min(offset + concurrency, operation_count))
            ]
            for latency_ms, status, outcome, inspection_latency_ms in pool.map(
                operation, batch_paths
            ):
                outcome_latencies_ms[outcome].append(latency_ms)
                status_counts[str(status)] = status_counts.get(str(status), 0) + 1
                if inspection_latency_ms is not None:
                    inspection_latencies_ms.append(inspection_latency_ms)

    elapsed_seconds = time.monotonic() - window_started_at_seconds
    server_usage_after = process_usage(pid)
    client_usage_after = process_usage(os.getpid())

    successful_count = len(outcome_latencies_ms["success"])
    rejected_count = len(outcome_latencies_ms["rejection"])
    client_cpu_seconds = client_usage_after["cpu_seconds"] - client_usage_before["cpu_seconds"]
    worker_service_seconds = sum(sum(values) for values in outcome_latencies_ms.values()) / 1000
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
            "cpu_cores_used": client_cpu_seconds / elapsed_seconds,
            "worker_occupancy": worker_service_seconds / (elapsed_seconds * concurrency),
            "load_model": "closed loop, bounded batches; no offered-rate capacity claim",
        },
        "workload": {
            "unique_keys": key_count,
            "size_distribution": [{"body_bytes": size_bytes, "objects": key_count}],
            "unique_body_bytes": key_count * size_bytes,
            "retained_payload_bytes": sum(map(len, payloads.values())),
            "expected_digest_bytes": key_count * 32,
            "preparation_seconds": preparation_elapsed_seconds,
            "reused_operations": operation_count - key_count,
            "first_offered_put_keys": key_count if method == "PUT" else 0,
            "repeated_put_attempts": operation_count - key_count if method == "PUT" else 0,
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
        "seconds": elapsed_seconds,
        "successful_mib_per_second": successful_count * size_bytes / 1048576 / elapsed_seconds,
        "cpu_seconds": server_usage_after["cpu_seconds"] - server_usage_before["cpu_seconds"],
        "statuses": status_counts,
        "process": server_usage_after,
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
