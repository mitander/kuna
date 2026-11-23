"""Check the inputs and decisions of the sustained trial without simulating a campaign."""

import hashlib
import json
import tempfile
import unittest
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import replace
from pathlib import Path
from typing import TypeVar
from unittest.mock import patch

from kuna_tooling.benchmark_capacity import capacity, save_workload_plan, workload
from kuna_tooling.benchmark_capacity_evidence import check_plan, check_windows
from kuna_tooling.benchmark_capacity_fixture import Operation
from kuna_tooling.benchmark_steady import (
    Pressure,
    Work,
    check_body_digests,
    check_operations,
    check_service,
    steady,
)


class ManualClock:
    now = 10.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


T = TypeVar("T")


class ImmediateWorkers:
    """Use deterministic work completion to check offers without ten minutes of sleeps."""

    def __init__(self, _workers: int) -> None:
        pass

    def __enter__(self) -> "ImmediateWorkers":
        return self

    def __exit__(self, *_exception: object) -> None:
        pass

    def submit(self, job: Callable[..., T], *args: object, **kwargs: object) -> Future[T]:
        result: Future[T] = Future()
        try:
            result.set_result(job(*args, **kwargs))
        except Exception as error:
            result.set_exception(error)
        return result


class HeldFuture(Future[T]):
    """Publish a finished worker's result at the scripted release or when joined."""

    def __init__(self, value: T) -> None:
        super().__init__()
        self.value = value

    def release(self) -> None:
        if not self.done():
            self.set_result(self.value)

    def result(self, timeout: float | None = None) -> T:
        self.release()
        return super().result(timeout)


class HeldWorkers(ImmediateWorkers):
    def __init__(self) -> None:
        super().__init__(4)
        self.releases: list[Callable[[], None]] = []
        self.finished: list[Callable[[], bool]] = []

    def submit(self, job: Callable[..., T], *args: object, **kwargs: object) -> Future[T]:
        future = HeldFuture(job(*args, **kwargs))
        self.releases.append(future.release)
        self.finished.append(future.done)
        return future

    def __exit__(self, *_exception: object) -> None:
        for release in self.releases:
            release()


class ConsumerFixture:
    def __init__(self) -> None:
        self.attempts: list[tuple[Work, float | None]] = []

    def operation(self, item: Work, *, due: float | None = None) -> Operation:
        self.attempts.append((item, due))
        method, value = item
        return {
            "phase": "steady",
            "method": method,
            "key": value.key,
            "version": value.version,
            "body_bytes": value.size_bytes,
            "status": 200 if method == "GET" else 201,
            "response_bytes": value.size_bytes if method == "GET" else 0,
            "request_sha256": hashlib.sha256(value.payload()).hexdigest()
            if method == "PUT"
            else None,
            "response_sha256": hashlib.sha256(
                value.payload() if method == "GET" else b""
            ).hexdigest(),
            "outcome": "success",
            "elapsed_ms": 100,
        }


class ObserverFixture:
    def __init__(self, clock: ManualClock, replacement_delay: float = 0) -> None:
        self.clock = clock
        self.replacement_delay = replacement_delay
        self.rounds: list[tuple[Pressure, float, float]] = []
        self.replacements: list[tuple[str, float]] = []
        self.quiet_deadline: float | None = None

    def resources(self) -> dict[str, object]:
        return {
            "cpu": 42,
            "time": self.clock.monotonic(),
            "processes": {
                name: {"cpu_seconds": 21, "VmHWM_bytes": 65536} for name in ("kuna", "nginx")
            },
            "free_bytes": 2**31,
            "free_inodes": 5000,
        }

    def sample(self, pressure: Pressure, due: float, initial_cpu: float) -> dict[str, object]:
        self.rounds.append((pressure, due, initial_cpu))
        return {
            **self.resources(),
            "live_bytes": 2**30,
            "live_entries": 250,
            "operator_seconds": 0.1,
        }

    def observe_replacement_offer(self, key: str, deadline: float) -> None:
        self.replacements.append((key, deadline))
        self.clock.sleep(self.replacement_delay)

    def quiet(self, deadline: float) -> None:
        self.quiet_deadline = deadline


class CapacityPlanTests(unittest.TestCase):
    def test_offers_and_retention_name_the_declared_publications(self) -> None:
        pressures: tuple[Pressure, ...] = ("byte", "entry")
        for pressure in pressures:
            generated = workload(pressure)
            check_plan(pressure, generated)
            seed, plan, retained = generated
            seed_sizes = (
                [8388608] * 124 + [1048576, 65536, 4096] if pressure == "byte" else [65536] * 256
            )
            self.assertEqual(
                [(v.index, v.version, v.size_bytes) for v in seed],
                [(index, 0, size) for index, size in enumerate(seed_sizes)],
            )
            arrival_sizes = (
                (8388608, 8388608, 8388608, 1048576)
                if pressure == "byte"
                else (4096, 65536, 1048576)
            )
            # Each slot names a publication by age in rounds, independent of the generated plan.
            slots = (
                ("GET", 4, 0),
                ("GET", 5, 0),
                ("PUT", 0, 0),
                ("PUT", 8, 1),
                ("GET", 4, 0),
                ("GET", 5, 0),
            )
            self.assertEqual(len(plan), 1200)
            for turn in range(200):
                expected: list[tuple[str, int, int, int]] = []
                for method, age, version in slots:
                    arrival = turn - age
                    if arrival < 0:
                        index, size = len(seed_sizes) + arrival, seed_sizes[arrival]
                    else:
                        index, size = 1000 + arrival, arrival_sizes[arrival % len(arrival_sizes)]
                    expected.append((method, index, version, size))
                with self.subTest(pressure=pressure, turn=turn):
                    offers = plan[turn * 6 : (turn + 1) * 6]
                    self.assertEqual(
                        [(m, v.index, v.version, v.size_bytes) for m, v in offers], expected
                    )

            self.assertEqual(
                [(v.index, v.version) for v in retained],
                [(i, 1 if i < 1192 else 0) for i in range(1184, 1200)],
            )

    def test_invalid_entry_plan_stops_before_any_consumer_call(self) -> None:
        seed, plan, retained = workload("entry")
        one_key = [(method, seed[0]) for method, _ in plan]
        method, first = plan[0]
        wrong_version = [(method, replace(first, version=1)), *plan[1:]]
        wrong_size = [(method, replace(first, size_bytes=1)), *plan[1:]]
        for offers in (one_key, wrong_version, wrong_size):
            with (
                tempfile.TemporaryDirectory() as root,
                patch(
                    "kuna_tooling.benchmark_capacity.workload",
                    side_effect=[workload("byte"), (seed, offers, retained)],
                ),
                patch("kuna_tooling.benchmark_capacity.Window.operation") as operation,
            ):
                with self.assertRaisesRegex(ValueError, "entry steady offer"):
                    capacity(Path(root))
                operation.assert_not_called()

    def test_plan_is_saved_before_offers_and_includes_both_windows(self) -> None:
        pressures: tuple[Pressure, ...] = ("byte", "entry")
        with tempfile.TemporaryDirectory() as root:
            output = Path(root) / "workload.json"
            digest = save_workload_plan(
                output, {pressure: workload(pressure) for pressure in pressures}
            )
            blob = output.read_bytes()
        self.assertEqual(digest, hashlib.sha256(blob).hexdigest())
        decoded = json.loads(blob)
        for pressure, n in (("byte", 127), ("entry", 256)):
            window = decoded["windows"][pressure]
            self.assertEqual(len(window["population"]), n)
            self.assertEqual(len(window["retention"]), 16)
            self.assertEqual(
                [(row["sequence"], row["scheduled_seconds"]) for row in window["steady"]],
                [(i, i / 2) for i in range(1200)],
            )

    def test_no_observations_cannot_pass_as_completed_service(self) -> None:
        _, plan, _ = workload("entry")
        with self.assertRaisesRegex(ValueError, "missing required work"):
            check_service(plan, [])

    def test_observer_uses_the_same_round_boundaries_as_the_consumer(self) -> None:
        _, plan, _ = workload("entry")
        clock = ManualClock()
        consumer, observer = ConsumerFixture(), ObserverFixture(clock)
        record: dict[str, object] = {}
        with (
            patch("kuna_tooling.benchmark_steady.time", clock),
            patch("kuna_tooling.benchmark_steady.ThreadPoolExecutor", ImmediateWorkers),
        ):
            steady(consumer, observer, "entry", plan, record)
        self.assertEqual(consumer.attempts, [(item, 10 + i / 2) for i, item in enumerate(plan)])
        self.assertEqual(observer.rounds, [("entry", 10 + 3 * i, 42) for i in range(1, 201)])
        self.assertEqual(
            observer.replacements,
            [(plan[i][1].key, 10 + (i + 1) / 2) for i in range(3, 1200, 6)],
        )
        if observer.quiet_deadline is None:
            self.fail("window did not require settlement")
        self.assertAlmostEqual(observer.quiet_deadline, 614.6)

    def test_missing_or_below_floor_sample_fails_the_running_window(self) -> None:
        _, plan, _ = workload("entry")
        clock = ManualClock()
        observer = ObserverFixture(clock)
        for row in ({"time": 13}, {**observer.sample("entry", 13, 42), "live_entries": 243}):
            consumer = ConsumerFixture()
            with (
                patch("kuna_tooling.benchmark_steady.time", clock),
                patch("kuna_tooling.benchmark_steady.ThreadPoolExecutor", ImmediateWorkers),
                patch.object(observer, "sample", return_value=row),
                self.assertRaises(ValueError),
            ):
                steady(consumer, observer, "entry", plan, {})
            self.assertLess(len(consumer.attempts), 12)
            self.assertIsNone(observer.quiet_deadline)

    def test_missing_retired_window_fails_campaign(self) -> None:
        with self.assertRaisesRegex(ValueError, "missing or duplicate"):
            check_windows([(0, "byte"), (0, "entry"), (1, "byte"), (1, "entry"), (2, "byte")])

    def test_bad_status_and_digest_cannot_pass_as_success(self) -> None:
        _, plan, _ = workload("entry")
        consumer = ConsumerFixture()
        results = [consumer.operation(item) for item in plan]
        results[0]["status"] = 500
        with self.assertRaisesRegex(ValueError, "wrong HTTP response"):
            check_service(plan, results)
        results[0]["status"] = 200
        results[0]["response_sha256"] = hashlib.sha256(bytes(plan[0][1].size_bytes)).hexdigest()
        with self.assertRaisesRegex(ValueError, "wrong response digest"):
            check_body_digests(plan, results)

    def test_old_bytes_do_not_qualify_as_replacement_puts(self) -> None:
        _, plan, _ = workload("entry")
        replacement = plan[3]
        old = replace(replacement[1], version=0).payload()
        with patch.object(type(replacement[1]), "payload", return_value=old):
            observation = ConsumerFixture().operation(replacement)
        with self.assertRaisesRegex(ValueError, "wrong request digest"):
            check_body_digests([replacement], [observation])

    def test_sixteen_reads_of_one_retained_object_do_not_qualify(self) -> None:
        _, _, retained = workload("entry")
        plan = [("GET", value) for value in retained]
        result = ConsumerFixture().operation(plan[0])
        with self.assertRaisesRegex(ValueError, "wrong or unsuccessful"):
            check_operations(plan, [result] * 16)

    def test_offer_five_requires_a_free_worker(self) -> None:
        _, plan, _ = workload("entry")

        def run(free_one: bool) -> None:
            data = HeldWorkers()
            clock = ManualClock()
            consumer, observer = ConsumerFixture(), ObserverFixture(clock)
            record: dict[str, object] = {}
            sleep = clock.sleep

            def advance(seconds: float) -> None:
                sleep(seconds)
                if free_one and clock.now == 12 and len(data.releases) == 4:
                    data.releases[0]()

            accepted = 5 if free_one else 4
            with (
                patch.object(clock, "sleep", advance),
                patch("kuna_tooling.benchmark_steady.time", clock),
                patch(
                    "kuna_tooling.benchmark_steady.ThreadPoolExecutor",
                    side_effect=[data, ImmediateWorkers(1)],
                ),
                self.assertRaisesRegex(ValueError, f"missed offer {accepted}"),
            ):
                steady(consumer, observer, "entry", plan, record)
            self.assertEqual(consumer.attempts, [(plan[i], 10 + i / 2) for i in range(accepted)])
            self.assertTrue(all(done() for done in data.finished))
            self.assertNotIn("final", record)
            self.assertIsNone(observer.quiet_deadline)

        run(False)
        run(True)

    def test_late_replacement_observation_cannot_move_the_offer(self) -> None:
        _, plan, _ = workload("byte")
        clock = ManualClock()
        consumer, observer = ConsumerFixture(), ObserverFixture(clock, replacement_delay=0.5)
        record: dict[str, object] = {}
        with (
            patch("kuna_tooling.benchmark_steady.time", clock),
            patch("kuna_tooling.benchmark_steady.ThreadPoolExecutor", ImmediateWorkers),
            self.assertRaisesRegex(ValueError, "missed offer 3"),
        ):
            steady(consumer, observer, "byte", plan, record)
        self.assertEqual(len(consumer.attempts), 3)
        self.assertNotIn("final", record)
        self.assertIsNone(observer.quiet_deadline)
