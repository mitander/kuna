"""Drive a sustained window on the consumer host without reading server-local state."""

import hashlib
import json
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Literal, Protocol

from kuna_tooling.benchmark_capacity_evidence import check_resources, check_round, check_steady_cpu
from kuna_tooling.benchmark_capacity_fixture import (
    Operation,
    ProtectedRoute,
    Value,
    capacity_interrupt_checkpoints,
)
from kuna_tooling.evidence_json import object_record, require
from kuna_tooling.http_wire import bounded_connection

Pressure = Literal["byte", "entry"]
Work = tuple[str, Value]
OFFER_INTERVAL_SECONDS = 0.5


class Consumer(Protocol):
    def operation(self, item: Work, *, scheduled_at_seconds: float | None = None) -> Operation: ...


class SteadyObserver(Protocol):
    """Observation deadlines use the scheduler's monotonic clock, not the server's epoch."""

    def resources(self) -> dict[str, object]: ...

    def sample(
        self, pressure: Pressure, scheduled_at_seconds: float, initial_cpu_seconds: float
    ) -> dict[str, object]: ...

    def observe_replacement_offer(self, key: str, deadline_at_seconds: float) -> None: ...

    def quiet(self, deadline_at_seconds: float) -> None: ...


def protected_inspection_seconds(
    route: ProtectedRoute, backend_pid: int, scheduled_at_seconds: float
) -> float:
    started_at_seconds = time.monotonic()
    with bounded_connection(route.connection(operator=True), 2) as conn:
        conn.request("GET", "/_inspect", headers={"Authorization": route.authorization("operator")})
        with conn.getresponse() as response:
            require(response.status == 200, "protected inspection failed")
            response_body_bytes_max = 65536
            body = response.read(response_body_bytes_max + 1)
            require(
                len(body) <= response_body_bytes_max and response.length in (None, 0),
                "incomplete operator response",
            )
            report = object_record(json.loads(body))

    elapsed_seconds = time.monotonic() - started_at_seconds
    require(
        report["process_id"] == backend_pid
        and object_record(report["core"])["disk_bytes_max"] == 1024**3,
        "wrong protected inspection",
    )
    require(
        elapsed_seconds <= 2 and time.monotonic() < scheduled_at_seconds + 3,
        "late round/operator observation",
    )
    return elapsed_seconds


def check_operations(plan: list[Work], results: list[Operation]) -> None:
    require(len(results) == len(plan), "missing required work")
    for (method, value), result in zip(plan, results, strict=True):
        require(
            (
                result["method"],
                result["key"],
                result["version"],
                result["body_bytes"],
                result["outcome"],
            )
            == (method, value.key, value.version, value.size_bytes, "success"),
            "wrong or unsuccessful scheduled work",
        )
        require(
            result["status"] == (200 if method == "GET" else 201)
            and result["response_bytes"] == (value.size_bytes if method == "GET" else 0)
            and isinstance(result["response_sha256"], str),
            "wrong HTTP response for scheduled work",
        )


def check_service(plan: list[Work], results: list[Operation]) -> None:
    require(len(results) == len(plan) == 1200, "missing required work")
    check_operations(plan, results)
    for method, expected_count, p99_ms_max in (("GET", 800, 4000), ("PUT", 400, 2000)):
        latencies_ms = [result["elapsed_ms"] for result in results if result["method"] == method]
        require(
            len(latencies_ms) == expected_count
            and all(0 <= elapsed_ms <= 5000 for elapsed_ms in latencies_ms)
            and sorted(latencies_ms)[99 * expected_count // 100] <= p99_ms_max,
            f"{method} inventory or latency breach",
        )


def steady(
    consumer: Consumer,
    observer: SteadyObserver,
    pressure: Pressure,
    plan: list[Work],
    record: dict[str, object],
) -> list[Operation]:
    scheduled_operation_count = 1200
    data_workers_max = 4
    require(len(plan) == scheduled_operation_count, "missing required work")
    initial = observer.resources()
    initial_cpu_seconds = check_resources(initial)
    window_started_at_seconds = time.monotonic()

    offers: list[dict[str, object]] = []
    samples: list[dict[str, object]] = []
    uncollected_operations: dict[Future[Operation], int] = {}
    round_sample: Future[dict[str, object]] | None = None
    completed_operations: dict[int, Operation] = {}
    record.update(initial=initial, offered=offers, samples=samples)

    def sample_round(sequence: int, scheduled_at_seconds: float) -> dict[str, object]:
        row = observer.sample(pressure, scheduled_at_seconds, initial_cpu_seconds)
        received_at_seconds = time.monotonic()
        require(
            scheduled_at_seconds <= received_at_seconds < scheduled_at_seconds + 3,
            "late round observation",
        )
        check_round(row, pressure, initial_cpu_seconds)
        return {
            **row,
            "round": sequence // 6,
            "received_seconds": received_at_seconds - window_started_at_seconds,
        }

    def collect_completed(future: Future[Operation], sequence: int) -> Operation | None:
        # Only collect after completion or executor retirement. Never copy exception text.
        if future.cancelled() or future.exception() is not None:
            offers[sequence]["worker_failure"] = "cancelled" if future.cancelled() else "exception"
            return None
        result = future.result()
        completed_operations[sequence] = result
        offers[sequence]["result"] = result
        return result

    # Keep handlers installed until both executors have joined. The observation
    # worker is separate so it cannot occupy a data slot.
    with (
        capacity_interrupt_checkpoints() as check_interrupt,
        ThreadPoolExecutor(1) as observation_worker,
    ):
        try:
            with ThreadPoolExecutor(data_workers_max) as data_workers:
                # The last tick samples the final round without offering another operation.
                for sequence in range(scheduled_operation_count + 1):
                    scheduled_offset_seconds = sequence * OFFER_INTERVAL_SECONDS
                    scheduled_at_seconds = window_started_at_seconds + scheduled_offset_seconds
                    time.sleep(max(0, scheduled_at_seconds - time.monotonic()))
                    check_interrupt()

                    for future in list(uncollected_operations):
                        if future.done():
                            completed_sequence = uncollected_operations.pop(future)
                            result = collect_completed(future, completed_sequence)
                            require(
                                result is not None
                                and result["outcome"] == "success"
                                and result["elapsed_ms"] <= 5000,
                                f"required operation {completed_sequence} failed",
                            )

                    if round_sample is not None and round_sample.done():
                        samples.append(round_sample.result())
                        round_sample = None
                    if sequence and sequence % 6 == 0:
                        require(round_sample is None, "previous round observation unfinished")
                        round_sample = observation_worker.submit(
                            sample_round, sequence, scheduled_at_seconds
                        )
                        check_interrupt()
                    if sequence == scheduled_operation_count:
                        break

                    method, value = plan[sequence]
                    offered_at_seconds = time.monotonic()
                    offer: dict[str, object] = {
                        "sequence": sequence,
                        "scheduled": scheduled_offset_seconds,
                        "offered": offered_at_seconds - window_started_at_seconds,
                        "submitted": None,
                        "method": method,
                        "key": value.key,
                        "version": value.version,
                        "bytes": value.size_bytes,
                    }
                    offers.append(offer)

                    offer_deadline_at_seconds = scheduled_at_seconds + OFFER_INTERVAL_SECONDS
                    # A missed slot is a failure, not work to queue for a later slot.
                    require(
                        offered_at_seconds < offer_deadline_at_seconds
                        and len(uncollected_operations) < data_workers_max,
                        f"missed offer {sequence}",
                    )
                    if method == "PUT" and value.version:
                        observer.observe_replacement_offer(value.key, offer_deadline_at_seconds)
                        require(
                            time.monotonic() < offer_deadline_at_seconds, f"missed offer {sequence}"
                        )

                    submitted_at_seconds = time.monotonic()
                    require(
                        submitted_at_seconds < offer_deadline_at_seconds, f"missed offer {sequence}"
                    )
                    future = data_workers.submit(
                        consumer.operation,
                        plan[sequence],
                        scheduled_at_seconds=scheduled_at_seconds,
                    )
                    offer["submitted"] = submitted_at_seconds - window_started_at_seconds
                    uncollected_operations[future] = sequence
                    check_interrupt()
        finally:
            # The data executor has retired even if the schedule failed mid-window.
            for future, sequence in uncollected_operations.items():
                collect_completed(future, sequence)

        check_interrupt()
        require(
            len(completed_operations) == len(plan), "required operation failed during retirement"
        )
        require(
            time.monotonic() - window_started_at_seconds <= 605, "window did not complete by 605 s"
        )
        if round_sample is not None:
            samples.append(round_sample.result())

    final = observer.resources()
    record["final"] = final
    require(
        [row.get("round") for row in samples] == list(range(1, 201)), "missing round observations"
    )
    check_steady_cpu(check_resources(final), baseline_seconds=initial_cpu_seconds)

    results = [completed_operations[sequence] for sequence in sorted(completed_operations)]
    check_service(plan, results)

    last_completed_at_seconds = window_started_at_seconds + max(
        sequence * OFFER_INTERVAL_SECONDS + result["elapsed_ms"] / 1000
        for sequence, result in completed_operations.items()
    )
    observer.quiet(last_completed_at_seconds + 5)
    return results


def check_body_digests(plan: list[Work], results: list[Operation]) -> None:
    """Check saved HTTP digests against the predeclared recipe, not the outcome label."""
    digests: dict[Value, str] = {}
    empty = hashlib.sha256(b"").hexdigest()
    for (method, value), result in zip(plan, results, strict=True):
        if value not in digests:
            source = f"standalone-v1/{value.index}/{value.version}".encode("ascii")
            digests[value] = hashlib.sha256(
                hashlib.shake_256(source).digest(value.size_bytes)
            ).hexdigest()
        require(
            result["request_sha256"] == (digests[value] if method == "PUT" else None),
            "wrong request digest for scheduled work",
        )
        require(
            result["response_sha256"] == (digests[value] if method == "GET" else empty),
            "wrong response digest for scheduled work",
        )
