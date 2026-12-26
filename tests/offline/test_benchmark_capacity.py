"""Check the inputs and decisions of the sustained trial without simulating a campaign."""

import hashlib
import json
import signal
import tempfile
import threading
import unittest
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import TypeVar
from unittest.mock import Mock, patch

from kuna_tooling.benchmark.capacity.evidence import (
    check_body_digests,
    check_operations,
    check_plan,
    check_resources,
    check_round,
    check_service,
    check_steady_cpu,
    check_windows,
)
from kuna_tooling.benchmark.capacity.records import Operation, Pressure, Value, Work, Workload
from kuna_tooling.benchmark.capacity.steady import steady
from kuna_tooling.benchmark.capacity.trial import capacity, sample, save_workload_plan, workload
from kuna_tooling.evidence_json import array, object_record

from offline.import_isolation import assert_import_isolated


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


class HeldWorkers:
    def __init__(self, failures: tuple[int, ...]) -> None:
        self.failures = failures
        self.completed = 0
        self.held_completions: list[tuple[Future[Operation], Operation]] = []

    def __enter__(self) -> "HeldWorkers":
        return self

    def submit(
        self, job: Callable[..., Operation], item: Work, *, scheduled_at_seconds: float
    ) -> Future[Operation]:
        future: Future[Operation] = Future()
        self.held_completions.append((future, job(item, scheduled_at_seconds=scheduled_at_seconds)))
        return future

    def complete_first(self) -> None:
        future, observation = self.held_completions.pop(0)
        if self.completed in self.failures:
            future.set_exception(RuntimeError("synthetic-worker-text"))
        else:
            future.set_result(observation)
        self.completed += 1

    def __exit__(self, *_exception: object) -> None:
        while self.held_completions:
            self.complete_first()


def timing_observation(item: Work) -> Operation:
    method, value = item
    return {
        "phase": "steady",
        "method": method,
        "key": value.key,
        "version": value.version,
        "body_bytes": value.size_bytes,
        "status": 200 if method == "GET" else 201,
        "response_bytes": value.size_bytes if method == "GET" else 0,
        "request_sha256": None,
        "response_sha256": "timing observation",
        "outcome": "success",
        "elapsed_ms": 100,
    }


class ConsumerFixture:
    def __init__(self, clock: ManualClock) -> None:
        self.clock = clock
        self.started_operations: list[tuple[Work, float | None, float]] = []

    def operation(self, item: Work, *, scheduled_at_seconds: float | None = None) -> Operation:
        self.started_operations.append((item, scheduled_at_seconds, self.clock.now))
        return timing_observation(item)


def resource_sample(now: float) -> dict[str, object]:
    return {
        "cpu": 42,
        "time": now,
        "processes": {
            name: {"pid": pid, "start_ticks": 100, "cpu_seconds": 14, "VmHWM_bytes": 65536}
            for pid, name in enumerate(("kuna", "nginx", "verifier"), 101)
        },
        "free_bytes": 2**31,
        "free_inodes": 5000,
    }


def round_sample(now: float) -> dict[str, object]:
    return {
        **resource_sample(now),
        "live_bytes": 2**30,
        "live_entries": 250,
        "operator_seconds": 0.1,
    }


class ObserverFixture:
    def __init__(self, clock: ManualClock, replacement_delay_seconds: float = 0) -> None:
        self.clock = clock
        self.replacement_delay_seconds = replacement_delay_seconds
        self.rounds: list[tuple[Pressure, float, float]] = []
        self.replacements: list[tuple[str, float]] = []
        self.quiet_deadline_at_seconds: float | None = None

    def resources(self) -> dict[str, object]:
        return resource_sample(self.clock.monotonic())

    def sample(
        self, pressure: Pressure, scheduled_at_seconds: float, initial_cpu_seconds: float
    ) -> dict[str, object]:
        self.rounds.append((pressure, scheduled_at_seconds, initial_cpu_seconds))
        return round_sample(self.clock.monotonic())

    def observe_replacement_offer(self, key: str, deadline_at_seconds: float) -> None:
        self.replacements.append((key, deadline_at_seconds))
        self.clock.sleep(self.replacement_delay_seconds)

    def quiet(self, deadline_at_seconds: float) -> None:
        self.quiet_deadline_at_seconds = deadline_at_seconds


class CapacityPlanTests(unittest.TestCase):
    def test_capacity_evidence_import_does_not_load_live_work(self) -> None:
        assert_import_isolated(
            "import kuna_tooling.benchmark.capacity.evidence",
            forbidden={
                "kuna_tooling.benchmark.capacity.trial",
                "kuna_tooling.benchmark.capacity.steady",
                "kuna_tooling.benchmark.capacity.fixture",
                "kuna_tooling.benchmark.campaign",
                "kuna_tooling.benchmark.workload",
                "kuna_tooling.server",
                "kuna_tooling.protected_access",
            },
        )

    def test_entry_plan_requires_the_declared_keys_versions_sizes_and_lengths(self) -> None:
        seed, plan, retained = workload("entry")
        method, first = plan[0]
        mutations: dict[str, tuple[Workload, str]] = {
            "single key": ((seed, [(m, seed[0]) for m, _ in plan], retained), "entry steady offer"),
            "population size": (
                ([replace(seed[0], size_bytes=1), *seed[1:]], plan, retained),
                "entry population",
            ),
            "read age": ((seed, [plan[1], *plan[1:]], retained), "entry steady offer"),
            "wrong version": (
                (seed, [(method, replace(first, version=1)), *plan[1:]], retained),
                "entry steady offer",
            ),
            "wrong size": (
                (seed, [(method, replace(first, size_bytes=1)), *plan[1:]], retained),
                "entry steady offer",
            ),
            "missing population": ((seed[:-1], plan, retained), "wrong workload lengths"),
            "missing offer": ((seed, plan[:-1], retained), "wrong workload lengths"),
            "missing retention": ((seed, plan, retained[:-1]), "wrong workload lengths"),
            "retained object": ((seed, plan, [retained[1], *retained[1:]]), "entry retention"),
        }
        for mutation, (invalid, message) in mutations.items():
            with self.subTest(mutation=mutation), self.assertRaisesRegex(ValueError, message):
                check_plan("entry", invalid)

    def test_invalid_second_plan_stops_before_any_consumer_call(self) -> None:
        seed, plan, retained = workload("entry")
        with (
            tempfile.TemporaryDirectory() as root,
            patch(
                "kuna_tooling.benchmark.capacity.trial.workload",
                side_effect=[workload("byte"), (seed, plan[:-1], retained)],
            ),
            patch("kuna_tooling.benchmark.capacity.trial.Window.operation") as operation,
            self.assertRaisesRegex(ValueError, "wrong workload lengths"),
        ):
            capacity(Path(root))
        operation.assert_not_called()

    def test_saved_windows_preserve_the_declared_publications_and_schedule(self) -> None:
        population_counts: dict[Pressure, int] = {"byte": 127, "entry": 256}
        plans: dict[Pressure, Workload] = {p: workload(p) for p in population_counts}
        for pressure, count in population_counts.items():
            seed, offers, retained = plans[pressure]
            self.assertEqual((len(seed), len(offers), len(retained)), (count, 1200, 16))
            check_plan(pressure, plans[pressure])
        self._check_saved_windows(plans)

    def test_saved_plan_preserves_small_bodies_and_versions_beyond_the_trial(self) -> None:
        first, second = Value(3, 5, 1), Value(7, 4, 2)
        self._check_saved_windows({"entry": ([first], [("GET", first), ("PUT", second)], [second])})

    def _check_saved_windows(self, plans: dict[Pressure, Workload]) -> None:
        with tempfile.TemporaryDirectory() as root:
            output = Path(root) / "workload.json"
            digest = save_workload_plan(output, deepcopy(plans))
            blob = output.read_bytes()
        self.assertEqual(digest, hashlib.sha256(blob).hexdigest())
        windows = json.loads(blob)["windows"]
        for pressure, (seed, offers, retained) in plans.items():
            window = windows[pressure]
            self.assertEqual(
                [(row["sequence"], row["scheduled_seconds"]) for row in window["steady"]],
                [(i, i / 2) for i in range(len(offers))],
            )
            for phase, requests in (
                ("population", [("PUT", value) for value in seed]),
                ("steady", offers),
                ("retention", [("GET", value) for value in retained]),
            ):
                with self.subTest(pressure=pressure, phase=phase):
                    for row, (method, value) in zip(window[phase], requests, strict=True):
                        key = hashlib.sha256(f"standalone-v1/{value.index}".encode()).hexdigest()
                        self.assertEqual(
                            (row["method"], row["key"], row["body_bytes"], row["version"]),
                            (method, key, value.size_bytes, value.version),
                        )

    def test_no_observations_cannot_pass_as_completed_service(self) -> None:
        _, plan, _ = workload("entry")
        with self.assertRaisesRegex(ValueError, "missing required work"):
            check_service(plan, [])

    def test_service_p99_uses_the_fourth_slowest_put_and_eighth_slowest_get(self) -> None:
        _, plan, _ = workload("entry")
        for method, rank_from_end, limit_ms in (("PUT", 4, 2000), ("GET", 8, 4000)):
            for slow_count in (rank_from_end - 1, rank_from_end, rank_from_end + 1):
                with self.subTest(method=method, slow_count=slow_count):
                    results = [timing_observation(item) for item in plan]
                    slow = [row for row in results if row["method"] == method][:slow_count]
                    for row in slow:
                        row["elapsed_ms"] = limit_ms
                    check_service(plan, results)

                    for row in slow:
                        row["elapsed_ms"] += 1
                    if slow_count < rank_from_end:
                        check_service(plan, results)
                    else:
                        with self.assertRaisesRegex(ValueError, f"{method} inventory or latency"):
                            check_service(plan, results)

    def test_observer_uses_the_same_round_boundaries_as_the_consumer(self) -> None:
        _, plan, _ = workload("entry")
        clock = ManualClock()
        consumer, observer = ConsumerFixture(clock), ObserverFixture(clock)
        record: dict[str, object] = {}
        with (
            patch("kuna_tooling.benchmark.capacity.steady.time", clock),
            patch("kuna_tooling.benchmark.capacity.steady.ThreadPoolExecutor", ImmediateWorkers),
        ):
            steady(consumer, observer, "entry", plan, record)
        self.assertEqual(
            consumer.started_operations,
            [(item, 10 + i / 2, 10 + i / 2) for i, item in enumerate(plan)],
        )
        offers = [object_record(row) for row in array(record["offered"])]
        self.assertEqual(
            [(row["scheduled"], row["offered"], row["submitted"]) for row in offers],
            [(i / 2, i / 2, i / 2) for i in range(1200)],
        )
        samples = [object_record(row) for row in array(record["samples"])]
        self.assertEqual(
            [(row["round"], row["time"], row["received_seconds"]) for row in samples],
            [(i, 10 + i * 3, i * 3) for i in range(1, 201)],
        )
        self.assertEqual(observer.rounds, [("entry", 10 + 3 * i, 42) for i in range(1, 201)])
        self.assertEqual(
            observer.replacements,
            [(plan[i][1].key, 10 + (i + 1) / 2) for i in range(3, 1200, 6)],
        )
        if observer.quiet_deadline_at_seconds is None:
            self.fail("window did not require settlement")
        self.assertAlmostEqual(observer.quiet_deadline_at_seconds, 614.6)

    def test_missing_or_below_floor_sample_fails_the_running_window(self) -> None:
        _, plan, _ = workload("entry")
        clock = ManualClock()
        observer = ObserverFixture(clock)
        for row in ({"time": 13}, {**round_sample(13), "live_entries": 243}):
            consumer = ConsumerFixture(clock)
            with (
                patch("kuna_tooling.benchmark.capacity.steady.time", clock),
                patch(
                    "kuna_tooling.benchmark.capacity.steady.ThreadPoolExecutor", ImmediateWorkers
                ),
                patch.object(observer, "sample", return_value=row),
                self.assertRaises(ValueError),
            ):
                steady(consumer, observer, "entry", plan, {})
            self.assertLess(len(consumer.started_operations), 12)
            self.assertIsNone(observer.quiet_deadline_at_seconds)

    def test_steady_cpu_budget_counts_only_time_since_the_window_started(self) -> None:
        check_steady_cpu(937, baseline_seconds=37)
        for total in (937.01, 36.99):
            with self.subTest(total=total), self.assertRaisesRegex(ValueError, "steady CPU breach"):
                check_steady_cpu(total, baseline_seconds=37)

    def test_cpu_breach_stops_sampling_before_inventory(self) -> None:
        with (
            patch("kuna_tooling.benchmark.capacity.trial.resources", return_value={"cpu": 938}),
            patch("kuna_tooling.benchmark.capacity.trial.inventory") as inventory,
            self.assertRaisesRegex(ValueError, "steady CPU breach"),
        ):
            sample(Mock(), Mock(), "entry", scheduled_at_seconds=13, initial_cpu_seconds=37)
        inventory.assert_not_called()

    def test_final_cpu_sample_can_fail_after_all_rounds_pass(self) -> None:
        clock = ManualClock()
        consumer, observer = ConsumerFixture(clock), ObserverFixture(clock)
        initial = resource_sample(10)
        final = resource_sample(610)
        final["cpu"] = 943
        processes = object_record(final["processes"])
        for role, seconds in (("kuna", 600), ("nginx", 300), ("verifier", 43)):
            object_record(processes[role])["cpu_seconds"] = seconds

        _, plan, _ = workload("entry")
        record: dict[str, object] = {}
        with (
            patch("kuna_tooling.benchmark.capacity.steady.time", clock),
            patch("kuna_tooling.benchmark.capacity.steady.ThreadPoolExecutor", ImmediateWorkers),
            patch.object(observer, "resources", side_effect=[initial, final]),
            self.assertRaisesRegex(ValueError, "steady CPU breach"),
        ):
            steady(consumer, observer, "entry", plan, record)
        self.assertEqual(len(array(record["samples"])), 200)
        self.assertIsNone(observer.quiet_deadline_at_seconds)

    def test_service_identity_and_combined_limits_include_the_verifier(self) -> None:
        row = resource_sample(10)
        processes = object_record(row["processes"])
        verifier = object_record(processes["verifier"])
        for change, reason in (
            ({"pid": 102}, "duplicate service PID"),
            ({"pid": 104}, "identity changed"),
            ({"start_ticks": 101}, "identity changed"),
            ({"VmHWM_bytes": 256 * 2**20}, "RSS breach"),
        ):
            modified = {**processes, "verifier": {**verifier, **change}}
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, reason):
                check_resources({**row, "processes": modified}, previous=row)
        swapped = {**processes, "verifier": processes["nginx"], "nginx": verifier}
        with self.assertRaisesRegex(ValueError, "identity changed"):
            check_resources({**row, "processes": swapped}, previous=row)
        with self.assertRaisesRegex(ValueError, "missing service process"):
            check_resources({**row, "processes": {k: processes[k] for k in ("kuna", "nginx")}})
        with self.assertRaisesRegex(ValueError, "CPU total"):
            check_resources({**row, "cpu": 28})

    def test_headroom_requires_both_space_and_inodes_at_each_floor(self) -> None:
        for population, free_bytes, inodes in (
            (True, 2304 * 2**20, 2000),
            (False, 1280 * 2**20, 1000),
        ):
            row = {**resource_sample(10), "free_bytes": free_bytes, "free_inodes": inodes}
            check_resources(row, population=population)
            for field, floor in (("free_bytes", free_bytes), ("free_inodes", inodes)):
                with (
                    self.subTest(population=population, field=field),
                    self.assertRaisesRegex(ValueError, "insufficient filesystem headroom"),
                ):
                    check_resources({**row, field: floor - 1}, population=population)

    def test_rising_total_cpu_cannot_hide_a_verifier_regression_between_rounds(self) -> None:
        clock = ManualClock()
        observer = ObserverFixture(clock)
        first = round_sample(13)
        second = round_sample(16)

        # All counters start at 14. Only comparison with the previous round catches 15 → 14.
        first_processes = object_record(first["processes"])
        second_processes = object_record(second["processes"])
        object_record(first_processes["verifier"])["cpu_seconds"] = 15
        object_record(second_processes["kuna"])["cpu_seconds"] = 16
        first["cpu"] = 43
        second["cpu"] = 44

        _, plan, _ = workload("entry")
        with (
            patch("kuna_tooling.benchmark.capacity.steady.time", clock),
            patch("kuna_tooling.benchmark.capacity.steady.ThreadPoolExecutor", ImmediateWorkers),
            patch.object(observer, "sample", side_effect=[first, second]),
            self.assertRaisesRegex(ValueError, "CPU counter regressed"),
        ):
            steady(ConsumerFixture(clock), observer, "entry", plan, {})

    def test_entry_round_floor_of_256(self) -> None:
        row = round_sample(13)
        with self.assertRaisesRegex(ValueError, "insufficient steady occupancy"):
            check_round({**row, "live_entries": 243}, "entry", 42)
        check_round({**row, "live_entries": 244}, "entry", 42)

    def test_round_requires_process_occupancy_headroom_and_inspection(self) -> None:
        row = round_sample(13)
        for field in (
            "processes",
            "live_entries",
            "live_bytes",
            "free_bytes",
            "free_inodes",
            "operator_seconds",
        ):
            incomplete = row.copy()
            del incomplete[field]
            with self.subTest(field=field), self.assertRaises(ValueError):
                check_round(incomplete, "entry", 42)
        with self.assertRaisesRegex(ValueError, "missing service process"):
            check_round(
                {**row, "processes": {"kuna": {"cpu_seconds": 42, "VmHWM_bytes": 65536}}},
                "entry",
                42,
            )
        with self.assertRaisesRegex(ValueError, "late protected inspection"):
            check_round({**row, "operator_seconds": 2.1}, "entry", 42)

    def test_all_six_retired_windows_are_required(self) -> None:
        windows: list[tuple[int, Pressure]] = [
            (0, "byte"),
            (0, "entry"),
            (1, "byte"),
            (1, "entry"),
            (2, "byte"),
            (2, "entry"),
        ]
        check_windows(windows)
        for window in windows:
            with (
                self.subTest(missing=window),
                self.assertRaisesRegex(ValueError, "missing or duplicate"),
            ):
                check_windows([w for w in windows if w != window])

    def test_bad_status_and_digest_cannot_pass_as_success(self) -> None:
        plan = [("GET", Value(7, 4))]
        result = timing_observation(plan[0])
        body = hashlib.shake_256(b"standalone-v1/7/0").digest(4)
        result["response_sha256"] = hashlib.sha256(body).hexdigest()
        check_operations(plan, [result])
        with patch.object(Value, "payload", side_effect=AssertionError("producer recipe called")):
            check_body_digests(plan, [result])
        result["status"] = 500
        with self.assertRaisesRegex(ValueError, "wrong HTTP response"):
            check_operations(plan, [result])
        result["status"] = 200
        result["response_sha256"] = hashlib.sha256(b"oops").hexdigest()
        with self.assertRaisesRegex(ValueError, "wrong response digest"):
            check_body_digests(plan, [result])

    def test_old_bytes_do_not_qualify_as_replacement_puts(self) -> None:
        replacement = ("PUT", Value(7, 4, version=1))
        observation = timing_observation(replacement)
        observation["request_sha256"] = hashlib.sha256(Value(7, 4).payload()).hexdigest()
        observation["response_sha256"] = hashlib.sha256(b"").hexdigest()
        with self.assertRaisesRegex(ValueError, "wrong request digest"):
            check_body_digests([replacement], [observation])

    def test_sixteen_reads_of_one_retained_object_do_not_qualify(self) -> None:
        _, _, retained = workload("entry")
        plan = [("GET", value) for value in retained]
        result = timing_observation(plan[0])
        with self.assertRaisesRegex(ValueError, "wrong or unsuccessful"):
            check_operations(plan, [result] * 16)

    def test_four_busy_workers_retain_every_outcome_and_the_initiating_failure(self) -> None:
        _, plan, _ = workload("entry")

        def check(
            release_first: bool,
            failures: tuple[int, ...],
            submitted: list[float | None],
            error: str,
        ) -> None:
            data = HeldWorkers(failures)
            clock = ManualClock()
            consumer, observer = ConsumerFixture(clock), ObserverFixture(clock)
            record: dict[str, object] = {}
            sleep = clock.sleep

            def advance(seconds: float) -> None:
                sleep(seconds)
                if release_first and clock.now == 12:
                    data.complete_first()

            with (
                patch.object(clock, "sleep", advance),
                patch("kuna_tooling.benchmark.capacity.steady.time", clock),
                patch(
                    "kuna_tooling.benchmark.capacity.steady.ThreadPoolExecutor",
                    side_effect=[ImmediateWorkers(1), data],
                ),
                self.assertRaisesRegex(ValueError, error),
            ):
                steady(consumer, observer, "entry", plan, record)

            offers = [object_record(row) for row in array(record["offered"])]
            self.assertEqual([row["submitted"] for row in offers], submitted)
            self.assertEqual(
                consumer.started_operations,
                [(plan[i], 10 + t, 10 + t) for i, t in enumerate(submitted) if t is not None],
            )
            for i, row in enumerate(offers):
                if i in failures:
                    self.assertEqual(row["worker_failure"], "exception")
                if i in failures or submitted[i] is None:
                    self.assertNotIn("result", row)
                else:
                    self.assertEqual(row["result"], timing_observation(plan[i]))
            self.assertFalse(data.held_completions)
            self.assertNotIn("synthetic-worker-text", json.dumps(record))
            self.assertNotIn("final", record)
            self.assertIsNone(observer.quiet_deadline_at_seconds)

        for release_first, failures, submitted, error in (
            (False, (), [0, 0.5, 1, 1.5, None], "missed offer 4"),
            (True, (), [0, 0.5, 1, 1.5, 2, None], "missed offer 5"),
            (False, (1,), [0, 0.5, 1, 1.5, None], "missed offer 4"),
            (True, (0, 1), [0, 0.5, 1, 1.5], "required operation 0 failed"),
        ):
            with self.subTest(release_first=release_first, failures=failures):
                check(release_first, failures, submitted, error)

    def test_interrupt_after_thread_start_still_retires_both_kinds_of_executor(self) -> None:
        _, plan, _ = workload("entry")
        start_thread = threading.Thread.start
        join_thread = threading.Thread.join
        for interrupt_observer in (False, True):
            with self.subTest(interrupt_observer=interrupt_observer):
                clock = ManualClock()
                consumer, observer = ConsumerFixture(clock), ObserverFixture(clock)
                record: dict[str, object] = {}
                started: list[threading.Thread] = []
                joined: list[threading.Thread] = []

                def start(
                    thread: threading.Thread, observed: list[threading.Thread] = started
                ) -> None:
                    start_thread(thread)
                    observed.append(thread)
                    self.addCleanup(join_thread, thread, 2)
                    signal.raise_signal(signal.SIGINT)

                def join(
                    thread: threading.Thread,
                    timeout: float | None = None,
                    observed: list[threading.Thread] = joined,
                ) -> None:
                    join_thread(thread, timeout)
                    observed.append(thread)

                data = ImmediateWorkers(4) if interrupt_observer else ThreadPoolExecutor(4)
                observation = ThreadPoolExecutor(1) if interrupt_observer else ImmediateWorkers(1)
                with (
                    patch("kuna_tooling.benchmark.capacity.steady.time", clock),
                    patch(
                        "kuna_tooling.benchmark.capacity.steady.ThreadPoolExecutor",
                        side_effect=[observation, data],
                    ),
                    patch.object(threading.Thread, "start", start),
                    patch.object(threading.Thread, "join", join),
                    self.assertRaises(KeyboardInterrupt),
                ):
                    steady(consumer, observer, "entry", plan, record)

                self.assertEqual(len(started), 1)
                self.assertEqual(joined, started)
                self.assertFalse(started[0].is_alive())
                if interrupt_observer:
                    self.assertEqual(len(observer.rounds), 1)
                else:
                    offer = object_record(array(record["offered"])[0])
                    self.assertEqual(offer["result"], timing_observation(plan[0]))

    def test_alarm_at_shutdown_entry_cannot_skip_a_held_observation(self) -> None:
        _, plan, _ = workload("entry")
        clock = ManualClock()
        consumer, observer = ConsumerFixture(clock), ObserverFixture(clock)
        sampling, release, finished = threading.Event(), threading.Event(), threading.Event()
        observation_pool = ThreadPoolExecutor(1)
        sample_round = observer.sample
        sleep = clock.sleep
        shutdown = observation_pool.shutdown
        get_handler = signal.getsignal
        retirement_observed = threading.Event()

        def hold_sample(
            pressure: Pressure, scheduled_at_seconds: float, baseline_seconds: float
        ) -> dict[str, object]:
            sampling.set()
            if not release.wait(3):
                raise RuntimeError("test did not release held observation")
            result = sample_round(pressure, scheduled_at_seconds, baseline_seconds)
            finished.set()
            return result

        def fail_after_sample_starts(seconds: float) -> None:
            if clock.now == 13:
                self.assertTrue(sampling.wait(2))
                raise RuntimeError("abort while observation is held")
            sleep(seconds)

        def interrupt_shutdown(*, wait: bool) -> None:
            self.assertTrue(wait)
            self.assertTrue(sampling.is_set())
            self.assertFalse(finished.is_set())
            try:
                signal.raise_signal(signal.SIGALRM)
            finally:
                release.set()
            shutdown(wait=wait)
            self.assertTrue(finished.is_set())
            retirement_observed.set()

        def get_handler_before_workers(signum: int) -> object:
            self.assertFalse(sampling.is_set(), "interrupt guard installed after worker start")
            return get_handler(signum)

        def alarm(_signum: int, _frame: object) -> None:
            raise KeyboardInterrupt("campaign alarm")

        previous = signal.signal(signal.SIGALRM, alarm)
        try:
            with (
                patch.object(clock, "sleep", fail_after_sample_starts),
                patch.object(observer, "sample", hold_sample),
                patch.object(observation_pool, "shutdown", interrupt_shutdown),
                patch.object(signal, "getsignal", get_handler_before_workers),
                patch("kuna_tooling.benchmark.capacity.steady.time", clock),
                patch(
                    "kuna_tooling.benchmark.capacity.steady.ThreadPoolExecutor",
                    side_effect=[observation_pool, ImmediateWorkers(4)],
                ),
                self.assertRaisesRegex(KeyboardInterrupt, "campaign alarm"),
            ):
                steady(consumer, observer, "entry", plan, {})
            self.assertTrue(retirement_observed.is_set())
            self.assertIs(signal.getsignal(signal.SIGALRM), alarm)
        finally:
            release.set()
            shutdown(wait=True)
            signal.signal(signal.SIGALRM, previous)

    def test_late_replacement_observation_cannot_move_the_offer(self) -> None:
        _, plan, _ = workload("byte")
        clock = ManualClock()
        consumer, observer = (
            ConsumerFixture(clock),
            ObserverFixture(clock, replacement_delay_seconds=0.5),
        )
        record: dict[str, object] = {}
        with (
            patch("kuna_tooling.benchmark.capacity.steady.time", clock),
            patch("kuna_tooling.benchmark.capacity.steady.ThreadPoolExecutor", ImmediateWorkers),
            self.assertRaisesRegex(ValueError, "missed offer 3"),
        ):
            steady(consumer, observer, "byte", plan, record)
        self.assertEqual(len(consumer.started_operations), 3)
        offers = [object_record(row) for row in array(record["offered"])]
        self.assertEqual([row["submitted"] for row in offers], [0, 0.5, 1, None])
        self.assertNotIn("final", record)
        self.assertIsNone(observer.quiet_deadline_at_seconds)
