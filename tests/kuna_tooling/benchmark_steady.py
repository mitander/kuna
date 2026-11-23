"""Drive a sustained window on the consumer host without reading server-local state."""

import hashlib
import json
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Literal, Protocol

from kuna_tooling.benchmark_capacity_evidence import check_resources, check_round
from kuna_tooling.benchmark_capacity_fixture import Operation, ProtectedRoute, Value
from kuna_tooling.evidence_json import object_record, require
from kuna_tooling.http_wire import bounded_connection

Pressure = Literal["byte", "entry"]
Work = tuple[str, Value]
OFFER_INTERVAL_SECONDS = 0.5


class Consumer(Protocol):
    def operation(self, item: Work, *, due: float | None = None) -> Operation: ...


class SteadyObserver(Protocol):
    """Observation deadlines use the scheduler's monotonic clock, not the server's epoch."""

    def resources(self) -> dict[str, object]: ...

    def sample(self, pressure: Pressure, due: float, initial_cpu: float) -> dict[str, object]: ...

    def observe_replacement_offer(self, key: str, deadline: float) -> None: ...

    def quiet(self, deadline: float) -> None: ...


def protected_inspection_seconds(route: ProtectedRoute, backend_pid: int, due: float) -> float:
    started = time.monotonic()
    with bounded_connection(route.connection(operator=True), 2) as conn:
        conn.request("GET", "/_inspect", headers={"Authorization": route.authorization("operator")})
        with conn.getresponse() as response:
            require(response.status == 200, "protected inspection failed")
            payload = response.read(65537)
            require(
                len(payload) <= 65536 and response.length in (None, 0),
                "incomplete operator response",
            )
            report = object_record(json.loads(payload))
    elapsed = time.monotonic() - started
    require(
        report["process_id"] == backend_pid
        and object_record(report["core"])["disk_bytes_max"] == 1024**3,
        "wrong protected inspection",
    )
    require(elapsed <= 2 and time.monotonic() < due + 3, "late round/operator observation")
    return elapsed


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
    for method, n, budget in (("GET", 800, 4000), ("PUT", 400, 2000)):
        times = [r["elapsed_ms"] for r in results if r["method"] == method]
        require(
            len(times) == n
            and all(0 <= elapsed <= 5000 for elapsed in times)
            and sorted(times)[99 * n // 100] <= budget,
            f"{method} inventory or latency breach",
        )


def steady(
    consumer: Consumer,
    observer: SteadyObserver,
    pressure: Pressure,
    plan: list[Work],
    record: dict[str, object],
) -> list[Operation]:
    require(len(plan) == 1200, "missing required work")
    initial = observer.resources()
    initial_cpu = check_resources(initial)
    origin = time.monotonic()
    offers: list[dict[str, object]] = []
    samples: list[dict[str, object]] = []
    pending: dict[Future[Operation], int] = {}
    probe: Future[dict[str, object]] | None = None
    ordered: dict[int, Operation] = {}
    record.update(initial=initial, offered=offers, samples=samples)

    # One observation worker is separate from the four data slots. Never enqueue a fifth request.
    def sample_round(sequence: int, due: float) -> dict[str, object]:
        row = observer.sample(pressure, due, initial_cpu)
        received = time.monotonic()
        require(due <= received < due + 3, "late round observation")
        check_round(row, pressure, initial_cpu)
        return {**row, "round": sequence // 6, "received_seconds": received - origin}

    def collect(future: Future[Operation], seq: int) -> Operation | None:
        # Called only after completion or executor retirement. Never copy exception text.
        if future.cancelled() or future.exception() is not None:
            offers[seq]["worker_failure"] = "cancelled" if future.cancelled() else "exception"
            return None
        ordered[seq] = result = future.result()
        offers[seq]["result"] = result
        return result

    with ThreadPoolExecutor(1) as observations:
        try:
            with ThreadPoolExecutor(4) as data:
                for i in range(1201):
                    due = origin + i * OFFER_INTERVAL_SECONDS
                    time.sleep(max(0, due - time.monotonic()))
                    for future in list(pending):
                        if future.done():
                            seq = pending.pop(future)
                            result = collect(future, seq)
                            require(
                                result is not None
                                and result["outcome"] == "success"
                                and result["elapsed_ms"] <= 5000,
                                f"required operation {seq} failed",
                            )
                    if probe is not None and probe.done():
                        samples.append(probe.result())
                        probe = None
                    if i and i % 6 == 0:
                        require(probe is None, "previous round observation unfinished")
                        probe = observations.submit(sample_round, i, due)
                    if i == 1200:
                        break
                    method, value = plan[i]
                    offered = time.monotonic()
                    offers.append(
                        {
                            "sequence": i,
                            "scheduled": i * OFFER_INTERVAL_SECONDS,
                            "offered": offered - origin,
                            "submitted": None,
                            "method": method,
                            "key": value.key,
                            "version": value.version,
                            "bytes": value.size_bytes,
                        }
                    )
                    offer_deadline = due + OFFER_INTERVAL_SECONDS
                    require(offered < offer_deadline and len(pending) < 4, f"missed offer {i}")
                    if method == "PUT" and value.version:
                        observer.observe_replacement_offer(value.key, offer_deadline)
                        require(time.monotonic() < offer_deadline, f"missed offer {i}")
                    submitted = time.monotonic()
                    require(submitted < offer_deadline, f"missed offer {i}")
                    future = data.submit(consumer.operation, plan[i], due=due)
                    offers[-1]["submitted"] = submitted - origin
                    pending[future] = i
        finally:
            for future, seq in pending.items():
                collect(future, seq)
        require(len(ordered) == len(plan), "required operation failed during retirement")
        require(time.monotonic() - origin <= 605, "window did not complete by 605 s")
        if probe is not None:
            samples.append(probe.result())
    final = observer.resources()
    record["final"] = final
    require(
        [row.get("round") for row in samples] == list(range(1, 201))
        and 0 <= check_resources(final) - initial_cpu <= 900,
        "missing round observations or CPU breach",
    )
    results = [ordered[i] for i in sorted(ordered)]
    check_service(plan, results)
    last_completion = origin + max(
        i * OFFER_INTERVAL_SECONDS + r["elapsed_ms"] / 1000 for i, r in ordered.items()
    )
    observer.quiet(last_completion + 5)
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
