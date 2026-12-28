"""Drive a sustained window on the consumer host without reading server-local state."""

import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Protocol, TypedDict

from kuna_tooling.benchmark.capacity.evidence import (
    check_resources,
    check_round,
    check_service,
    check_steady_cpu,
)
from kuna_tooling.benchmark.capacity.fixture import capacity_interrupt_checkpoints
from kuna_tooling.benchmark.capacity.records import Operation, Pressure, Work
from kuna_tooling.evidence_json import object_record, require

OFFER_INTERVAL_SECONDS = 0.5


class _Outcome(TypedDict, total=False):
    result: Operation
    worker_failure: str


class _Offer(_Outcome):
    sequence: int
    scheduled: float
    offered: float
    submitted: float | None
    method: str
    key: str
    version: int
    bytes: int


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
    before = object_record(record["before_population"]) if "before_population" in record else None
    initial_cpu_seconds = check_resources(initial, previous=before)
    window_started_at_seconds = time.monotonic()

    offers: list[_Offer] = []
    samples: list[dict[str, object]] = []
    active: dict[Future[None], _Offer] = {}
    round_sample: Future[dict[str, object]] | None = None
    record.update(initial=initial, offered=offers, samples=samples)

    def sample_round(
        sequence: int, scheduled_at_seconds: float, previous: dict[str, object]
    ) -> dict[str, object]:
        row = observer.sample(pressure, scheduled_at_seconds, initial_cpu_seconds)
        received_at_seconds = time.monotonic()
        require(
            scheduled_at_seconds <= received_at_seconds < scheduled_at_seconds + 3,
            "late round observation",
        )
        check_round(row, pressure, initial_cpu_seconds, previous=previous)
        return {
            **row,
            "round": sequence // 6,
            "received_seconds": received_at_seconds - window_started_at_seconds,
        }

    def observe(offer: _Offer, item: Work, scheduled_at_seconds: float) -> None:
        # As in Window.batch, submit can raise after enqueueing work. Only the worker
        # can record what happened if the scheduler never receives its future.
        try:
            offer["result"] = consumer.operation(item, scheduled_at_seconds=scheduled_at_seconds)
        except BaseException:
            offer["worker_failure"] = "exception"
            raise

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

                    for future, completed in list(active.items()):
                        if future.done():
                            result = completed.get("result")
                            require(
                                not future.cancelled()
                                and future.exception() is None
                                and result is not None
                                and result["outcome"] == "success"
                                and result["elapsed_ms"] <= 5000,
                                f"required operation {completed['sequence']} failed",
                            )
                            del active[future]

                    if round_sample is not None and round_sample.done():
                        samples.append(round_sample.result())
                        round_sample = None
                    if sequence and sequence % 6 == 0:
                        require(round_sample is None, "previous round observation unfinished")
                        round_sample = observation_worker.submit(
                            sample_round,
                            sequence,
                            scheduled_at_seconds,
                            samples[-1] if samples else initial,
                        )
                        check_interrupt()
                    if sequence == scheduled_operation_count:
                        break

                    method, value = plan[sequence]
                    offered_at_seconds = time.monotonic()
                    offer: _Offer = {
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
                        and len(active) < data_workers_max,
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
                        observe, offer, plan[sequence], scheduled_at_seconds
                    )
                    offer["submitted"] = submitted_at_seconds - window_started_at_seconds
                    active[future] = offer
                    check_interrupt()
        finally:
            # The executor can cancel or fail work before observe runs. Don't mask the
            # initiating failure or retain exception text.
            for future, offer in active.items():
                if future.cancelled():
                    offer["worker_failure"] = "cancelled"
                elif future.exception() is not None:
                    offer["worker_failure"] = "exception"

        check_interrupt()
        results = [
            offer["result"]
            for offer in offers
            if "result" in offer and "worker_failure" not in offer
        ]
        require(len(results) == len(plan), "required operation failed during retirement")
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
    check_steady_cpu(
        check_resources(final, previous=samples[-1]), baseline_seconds=initial_cpu_seconds
    )

    check_service(plan, results)

    last_completed_at_seconds = window_started_at_seconds + max(
        sequence * OFFER_INTERVAL_SECONDS + result["elapsed_ms"] / 1000
        for sequence, result in enumerate(results)
    )
    observer.quiet(last_completed_at_seconds + 5)
    return results
