"""Check sustained trial decisions and scheduling without a live service."""

import hashlib
import json
import signal
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import TypeVar
from unittest.mock import MagicMock, Mock, call, patch

import pytest
from kuna_tooling.capacity import operations, steady, trial
from kuna_tooling.capacity.evidence import (
    check_campaign,
    check_plan,
    check_resources,
    check_round,
    check_service,
    check_steady_cpu,
    check_trial,
)
from kuna_tooling.capacity.records import Operation, Pressure, Value, Work, Workload
from kuna_tooling.evidence_json import object_record, records
from kuna_tooling.http_wire import ResponseObservation


def test_entry_plan_requires_exact_keys_versions_sizes_and_counts() -> None:
    seed, plan, retained = trial.workload("entry")
    method, first = plan[0]
    for wrong in (
        plan[1],
        (method, replace(first, version=1)),
        (method, replace(first, size_bytes=1)),
    ):
        with pytest.raises(ValueError, match="entry steady offer"):
            check_plan("entry", (seed, [wrong, *plan[1:]], retained))
    with pytest.raises(ValueError, match="entry steady offer"):
        check_plan("entry", (seed, [(m, seed[0]) for m, _ in plan], retained))
    with pytest.raises(ValueError, match="entry population"):
        check_plan("entry", ([replace(seed[0], size_bytes=1), *seed[1:]], plan, retained))
    with pytest.raises(ValueError, match="entry retention"):
        check_plan("entry", (seed, plan, [retained[1], *retained[1:]]))
    for incomplete in ((seed[:-1], plan, retained), (seed, plan, retained[:-1])):
        with pytest.raises(ValueError, match="wrong workload lengths"):
            check_plan("entry", incomplete)


def test_trial_validates_both_plans_before_issuing_requests(tmp_path: Path) -> None:
    seed, plan, retained = trial.workload("entry")
    plans = [trial.workload("byte"), (seed, plan[:-1], retained)]
    with (
        patch.object(trial, "workload", side_effect=plans),
        patch.object(operations.Window, "operation") as operation,
        pytest.raises(ValueError, match="wrong workload lengths"),
    ):
        trial.capacity(tmp_path)
    operation.assert_not_called()
    assert not (tmp_path / "capacity-completed.json").exists()


def test_saved_workload_preserves_window_schedule_and_versions(tmp_path: Path) -> None:
    plans: dict[Pressure, Workload] = {
        "byte": trial.workload("byte"),
        "entry": trial.workload("entry"),
    }
    path = tmp_path / "workload.json"
    digest = trial.save_workload_plan(path, deepcopy(plans))
    blob = path.read_bytes()
    assert digest == hashlib.sha256(blob).hexdigest()
    windows = json.loads(blob)["windows"]
    for pressure, planned in plans.items():
        check_plan(pressure, planned)
        seed, offers, retained = planned
        assert len(seed) == (127 if pressure == "byte" else 256)
        assert len(offers) == 1200 and len(retained) == 16
        saved = windows[pressure]
        assert [(row["sequence"], row["scheduled_seconds"]) for row in saved["steady"]] == [
            (i, i / 2) for i in range(1200)
        ]
        for phase, requests in (
            ("population", [("PUT", v) for v in seed]),
            ("steady", offers),
            ("retention", [("GET", v) for v in retained]),
        ):
            for row, (method, value) in zip(saved[phase], requests, strict=True):
                assert (row["method"], row["key"], row["body_bytes"], row["version"]) == (
                    method,
                    hashlib.sha256(f"standalone-v1/{value.index}".encode()).hexdigest(),
                    value.size_bytes,
                    value.version,
                )

    # The real plan can't expose a serializer that clamps versions to one or pads short bodies.
    trial.save_workload_plan(path, {"entry": ([], [("PUT", Value(7, 4, version=2))], [])})
    (tiny,) = json.loads(path.read_bytes())["windows"]["entry"]["steady"]
    assert (tiny["body_bytes"], tiny["version"]) == (4, 2)


def test_campaign_requires_multi_victim_and_six_distinct_retired_windows() -> None:
    trials = ["multi-victim", "0-byte", "0-entry", "1-byte", "1-entry", "2-byte", "2-entry"]
    check_campaign(trials)
    for missing in trials:
        with pytest.raises(ValueError, match="missing or duplicate"):
            check_campaign([name for name in trials if name != missing])
    with pytest.raises(ValueError, match="missing or duplicate"):
        check_campaign([*trials[:-1], "0-entry"])


_MULTI = ["multi-victim"]
_WINDOW = ["population", "steady", "retention"]
_FIRST = ["restart ready", f"recovered {Value(22000, 65536).key}"]
_PARTIAL_GET = f"partial GET {Value(9000, 8388608, 1).key}"
_ENTRY = [*_WINDOW, *_FIRST]
_BYTE = [
    *_WINDOW,
    "pinned replacement",
    _PARTIAL_GET,
    "partial GET settled",
    "partial PUT",
    "failed unlink",
    "paused GET settled",
    "repair",
    "fresh work",
    *_FIRST,
    "restart ready",
    f"recovered {Value(22001, 65536).key}",
]


def test_trial_rejects_missing_or_repeated_outcomes() -> None:
    for name, outcomes in (("multi-victim", _MULTI), ("0-byte", _BYTE), ("0-entry", _ENTRY)):
        check_trial(name, outcomes)
        for index, outcome in enumerate(outcomes):
            with pytest.raises(ValueError, match="capacity work"):
                check_trial(name, outcomes[:index] + outcomes[index + 1 :])
            with pytest.raises(ValueError, match="capacity work"):
                check_trial(name, [*outcomes, outcome])
    with pytest.raises(ValueError, match="capacity work"):
        check_trial("0-byte", [*_BYTE[:-2], *_FIRST])


def test_readiness_without_a_new_process_does_not_count_as_recovery() -> None:
    daemon = Mock()
    observer = trial.LoopbackObserver(daemon, Mock())
    with patch.object(trial, "restart_seconds", return_value=1.5) as restart:
        daemon.process.returncode = None
        with pytest.raises(ValueError, match="missing process crash"):
            observer.crash_and_restart()
        restart.assert_not_called()
        daemon.process.returncode = -signal.SIGKILL
        with pytest.raises(ValueError, match="missing restarted process"):
            observer.crash_and_restart()
        assert not observer.completed

        def start(*_args: object) -> float:
            daemon.process = Mock()
            return 1.5

        restart.side_effect = start
        assert observer.crash_and_restart() == 1.5
        assert observer.completed == ["restart ready"]


@pytest.fixture(scope="module")
def fault_requests() -> list[Operation]:
    window = operations.Window(Mock(), "faults", float("inf"), [])
    with patch.object(operations, "request_with_deadline") as wire:
        for value, statuses in (
            (Value(9000, 8388608), [201]),
            (Value(9000, 8388608, 1), [201, 200, 504]),
            (Value(9002, 4096), [201, 500]),
            (Value(9002, 4096, 1), [201, 200]),
            (Value(9005, 65536), [201, 200]),
        ):
            for status in statuses:
                body = value.payload() if status == 200 else b""
                wire.return_value = ResponseObservation(
                    status, len(body), hashlib.sha256(body).digest()
                )
                if status >= 500:
                    window.operation(("GET", value))
                else:
                    window.batch([("PUT" if status == 201 else "GET", value)], 1)
    return window.observations


@pytest.mark.parametrize(
    "case", ["complete", "restart", "retirement", "partial", "extra-504", "extra-500", "same-count"]
)
def test_capacity_requires_recovery_and_retirement_before_completion(
    tmp_path: Path, case: str, fault_requests: list[Operation]
) -> None:
    executable = tmp_path / "nginx"
    executable.write_bytes(b"nginx")
    settings = b"entries_max=256 disk_bytes_max=1073741824 core_pool_bytes=1024 core_pool_bytes_max=67108864"
    profiles = [MagicMock() for _ in range(7)]
    for profile in profiles:
        profile.__enter__.return_value = (Mock(), Mock())

    byte = _BYTE.copy()
    last_entry = _ENTRY
    requests = fault_requests.copy()
    if case == "restart":
        last_entry = _WINDOW
        expected = pytest.raises(ValueError, match="capacity work: 2-entry")
    elif case == "retirement":
        profiles[-1].__exit__.side_effect = RuntimeError("could not reap")
        expected = pytest.raises(RuntimeError, match="could not reap")
    elif case == "partial":
        byte.remove(_PARTIAL_GET)  # Leave settlement intact.
        expected = pytest.raises(ValueError, match="capacity work: 0-byte")
    elif case in ("extra-504", "extra-500"):
        index = 3 if case == "extra-504" else 5
        requests.insert(index, requests[index])
        expected = pytest.raises(ValueError, match="duplicate fault request")
    elif case == "same-count":
        requests[5] = requests[3]  # Repeat the paused GET instead of observing corruption.
        expected = pytest.raises(ValueError, match="wrong fault response")
    else:
        expected = nullcontext()

    windows: list[Pressure] = []

    def multi(observer: trial.LoopbackObserver, *_args: object) -> None:
        observer.completed.extend(_MULTI)

    def window(observer: trial.LoopbackObserver, pressure: Pressure, *_args: object) -> None:
        windows.append(pressure)
        if pressure == "byte":
            observer.completed.extend(byte)
            observer.fault_operations.extend(requests)
        else:
            observer.completed.extend(last_entry if len(windows) == 6 else _ENTRY)

    with (
        patch.dict(trial.os.environ, NGINX_BINARY=str(executable)),
        patch.object(trial, "_guest_profile", return_value={}),
        patch.object(trial, "measurement_identity", return_value={}),
        patch.object(trial, "profile", side_effect=profiles) as acquire,
        patch.object(trial.os, "pread", return_value=settings),
        patch.object(trial, "resources", return_value={}),
        patch.object(trial, "multi_victim", multi),
        patch.object(trial, "trial", window),
        expected,
    ):
        trial.capacity(tmp_path)

    assert windows == (
        ["byte", "entry"] * 3 if case in ("complete", "restart", "retirement") else ["byte"]
    )
    assert acquire.call_count == len(windows) + 1
    for profile in profiles[: acquire.call_count]:
        profile.__exit__.assert_called_once()
    assert (tmp_path / "capacity-completed.json").exists() == (case == "complete")


def round_sample(*, kuna: int = 14, verifier: int = 14) -> dict[str, object]:
    return {
        "cpu": kuna + 14 + verifier,
        "processes": {
            name: {"pid": pid, "start_ticks": 100, "cpu_seconds": cpu, "VmHWM_bytes": 65536}
            for name, pid, cpu in (
                ("kuna", 101, kuna),
                ("nginx", 102, 14),
                ("verifier", 103, verifier),
            )
        },
        "free_bytes": 2**31,
        "free_inodes": 5000,
        "live_bytes": 2**30,
        "live_entries": 244,
        "operator_seconds": 2,
    }


def test_cpu_budget_excludes_usage_before_window_start() -> None:
    check_steady_cpu(937, cpu_seconds_initial=37)
    for cpu_seconds_total in (937.01, 36.99):
        with pytest.raises(ValueError, match="steady CPU breach"):
            check_steady_cpu(cpu_seconds_total, cpu_seconds_initial=37)


def test_cpu_budget_breach_stops_sampling_before_inventory() -> None:
    with (
        patch.object(trial, "resources", return_value={"cpu": 938}),
        patch.object(trial, "inventory") as inventory,
        pytest.raises(ValueError, match="steady CPU breach"),
    ):
        trial.sample(Mock(), Mock(), "entry", scheduled_at_seconds=13, cpu_seconds_initial=37)
    inventory.assert_not_called()


def test_service_limits_and_process_identity_include_verifier() -> None:
    row = round_sample()
    processes = object_record(row["processes"])
    verifier = object_record(processes["verifier"])
    for change, reason in (
        ({"pid": 102}, "duplicate service PID"),
        ({"pid": 104}, "identity changed"),
        ({"start_ticks": 101}, "identity changed"),
        ({"VmHWM_bytes": 256 * 2**20}, "RSS breach"),
    ):
        modified = {**processes, "verifier": {**verifier, **change}}
        with pytest.raises(ValueError, match=reason):
            check_resources({**row, "processes": modified}, previous=row)
    swapped = {**processes, "verifier": processes["nginx"], "nginx": verifier}
    with pytest.raises(ValueError, match="identity changed"):
        check_resources({**row, "processes": swapped}, previous=row)
    with pytest.raises(ValueError, match="missing service process"):
        check_resources({**row, "processes": {k: processes[k] for k in ("kuna", "nginx")}})
    with pytest.raises(ValueError, match="CPU total"):
        check_resources({**row, "cpu": 28})


def test_headroom_requires_free_space_and_inodes() -> None:
    for population, free_bytes, inodes in ((True, 2304 * 2**20, 2000), (False, 1280 * 2**20, 1000)):
        row = {**round_sample(), "free_bytes": free_bytes, "free_inodes": inodes}
        check_resources(row, population=population)
        for field, floor in (("free_bytes", free_bytes), ("free_inodes", inodes)):
            with pytest.raises(ValueError, match="insufficient filesystem headroom"):
                check_resources({**row, field: floor - 1}, population=population)


def test_round_requires_process_occupancy_headroom_and_inspection() -> None:
    row = round_sample()
    check_round(row, "entry", 42)
    for field in row:
        incomplete = row.copy()
        del incomplete[field]
        with pytest.raises(ValueError, match=r"expected JSON|invalid observation"):
            check_round(incomplete, "entry", 42)
    with pytest.raises(ValueError, match="late protected inspection"):
        check_round({**row, "operator_seconds": 2.1}, "entry", 42)


class ManualClock:
    now = 10.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.mark.parametrize(
    ("changes", "remaining_bytes", "reply_seconds", "failure"),
    [
        pytest.param({}, 0, 0.5, None, id="ready"),
        pytest.param({}, 0, 1, "readiness budget", id="deadline-expired"),
        pytest.param({"readiness": "degraded"}, 0, 0.95, "readiness budget", id="degraded"),
        pytest.param(
            {"data_admission_open": False}, 0, 0.95, "readiness budget", id="admission-closed"
        ),
        pytest.param(
            {"data_admission_open": 1}, 0, 0.95, "readiness budget", id="invalid-admission-type"
        ),
        pytest.param({"process_id": 24681}, 0, 0.5, "wrong protected inspection", id="wrong-pid"),
        pytest.param({}, 1, 0.5, "incomplete operator response", id="truncated-response"),
    ],
)
def test_restart_requires_owned_readiness_by_launch_deadline(
    changes: dict[str, object], remaining_bytes: int, reply_seconds: float, failure: str | None
) -> None:
    clock = ManualClock()
    daemon = Mock()
    daemon.start.side_effect = lambda: clock.sleep(28)
    daemon.process.pid = 24680
    route = Mock()
    connection = MagicMock()
    response = connection.getresponse.return_value.__enter__.return_value
    response.status, response.length = 200, 0

    ready: dict[str, object] = {
        "process_id": 24680,
        "core": {"reserved_bytes": 0, "stored_bytes": 51, "disk_bytes_max": 1024**3},
        "readiness": "ready",
        "data_admission_open": True,
    }

    def reply(_limit: int) -> bytes:
        if response.read.call_count == 1:
            clock.sleep(1)
            return json.dumps({**ready, "readiness": "saturated"}).encode()
        clock.sleep(reply_seconds)
        response.length = remaining_bytes
        return json.dumps({**ready, **changes}).encode()

    response.read.side_effect = reply
    with (
        patch.object(operations, "time", clock),
        patch.object(operations, "bounded_connection") as bound,
    ):
        bound.return_value.__enter__.return_value = connection
        if failure is None:
            assert operations.restart_seconds(daemon, route) == pytest.approx(29.55)
        else:
            with pytest.raises((TimeoutError, ValueError), match=failure):
                operations.restart_seconds(daemon, route)
    assert route.connection.call_args_list == [call(operator=True)] * 2
    assert bound.call_args_list == [
        call(route.connection.return_value, 2),
        call(route.connection.return_value, pytest.approx(0.95)),
    ]


T = TypeVar("T")


class ImmediateWorkers:
    """Use deterministic work completion to check offers without ten minutes of sleeps."""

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
    def __init__(self) -> None:
        self.completed = 0
        self.issued: list[tuple[Future[None], Exception | None]] = []

    def __enter__(self) -> "HeldWorkers":
        return self

    def submit(self, job: Callable[..., None], *args: object) -> Future[None]:
        future: Future[None] = Future()
        try:
            job(*args)
        except Exception as error:
            self.issued.append((future, error))
        else:
            self.issued.append((future, None))
        return future

    def complete_first(self) -> None:
        future, error = self.issued[self.completed]
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(None)
        self.completed += 1

    def __exit__(self, *_exception: object) -> None:
        while self.completed < len(self.issued):
            self.complete_first()


class _SteadyWindow:
    def __init__(
        self, pressure: Pressure = "entry", *, replacement_delay_seconds: float = 0.125
    ) -> None:
        self.pressure: Pressure = pressure
        # Keep the actual keys and versions. Empty responses isolate scheduling from payload cost.
        _, plan, _ = trial.workload(pressure)
        self.plan = [(method, replace(value, size_bytes=0)) for method, value in plan]
        self.clock = ManualClock()
        self.replacement_delay_seconds = replacement_delay_seconds
        self.record: dict[str, object] = {}
        self.starts: list[tuple[float, float]] = []
        self.failures: tuple[int, ...] = ()
        self.consumer = operations.Window(Mock(), "steady", 1000, [])
        self.returned: dict[float, Operation] = {}
        self.rounds: list[tuple[Pressure, float, float]] = []
        self.replacements: list[tuple[str, float]] = []
        self.quiet_deadline_at_seconds: float | None = None

    def request(
        self, _connection: object, method: str, *_args: object, timeout_seconds: float
    ) -> ResponseObservation:
        self.starts.append((self.clock.now, timeout_seconds))
        self.clock.now += 0.125
        if len(self.starts) - 1 in self.failures:
            raise ValueError("synthetic-worker-text")
        return ResponseObservation(200 if method == "GET" else 201, 0, hashlib.sha256(b"").digest())

    def operation(self, item: Work, *, scheduled_at_seconds: float | None = None) -> Operation:
        assert scheduled_at_seconds is not None
        row = self.consumer.operation(item, scheduled_at_seconds=scheduled_at_seconds)
        self.returned[scheduled_at_seconds] = row.copy()
        return row

    def run(
        self,
        *,
        observation: ThreadPoolExecutor | None = None,
        data: HeldWorkers | ThreadPoolExecutor | None = None,
    ) -> list[Operation]:
        workers = [observation or ImmediateWorkers(), data or ImmediateWorkers()]
        with (
            patch.object(steady, "time", self.clock),
            patch.object(operations, "time", self.clock),
            patch.object(operations, "request_with_deadline", self.request),
            patch.object(steady, "ThreadPoolExecutor", side_effect=workers),
        ):
            return steady.steady(self, self, self.pressure, self.plan, self.record)

    def resources(self) -> dict[str, object]:
        return round_sample()

    def sample(
        self, pressure: Pressure, scheduled_at_seconds: float, cpu_seconds_initial: float
    ) -> dict[str, object]:
        assert self.clock.now == scheduled_at_seconds
        self.rounds.append((pressure, scheduled_at_seconds, cpu_seconds_initial))
        return round_sample()

    def observe_replacement_offer(self, key: str, deadline_at_seconds: float) -> None:
        self.replacements.append((key, deadline_at_seconds))
        self.clock.sleep(self.replacement_delay_seconds)

    def quiet(self, deadline_at_seconds: float) -> None:
        self.quiet_deadline_at_seconds = deadline_at_seconds


def test_window_keeps_original_deadlines_when_observation_delays_requests() -> None:
    window = _SteadyWindow()
    results = window.run()
    assert [(row["method"], row["key"], row["version"]) for row in results] == [
        (method, value.key, value.version) for method, value in window.plan
    ]
    assert len(window.starts) == 1200
    for i, (start, remaining) in enumerate(window.starts):
        delay = 0.125 if i % 6 == 3 else 0
        assert (start, remaining) == (10 + i / 2 + delay, 5 - delay)
    assert window.rounds == [("entry", 10 + 3 * i, 42) for i in range(1, 201)]
    assert [row["received_seconds"] for row in records(window.record["samples"])] == list(
        range(3, 601, 3)
    )
    assert window.replacements == [
        (window.plan[i][1].key, 10 + (i + 1) / 2) for i in range(3, 1200, 6)
    ]
    assert window.quiet_deadline_at_seconds == 614.625


def test_service_p99_uses_fourth_slowest_put_and_eighth_slowest_get() -> None:
    window = _SteadyWindow()
    results = window.run()
    with pytest.raises(ValueError, match="missing required work"):
        check_service(window.plan, [])
    for method, rank, p99_ms_max in (("PUT", 4, 2000), ("GET", 8, 4000)):
        boundary, *slower = [row for row in results if row["method"] == method][:rank]
        for row in slower:
            row["elapsed_ms"] = 5000
        boundary["elapsed_ms"] = p99_ms_max
        check_service(window.plan, results)
        boundary["elapsed_ms"] += 1
        with pytest.raises(ValueError, match=f"{method} inventory or latency"):
            check_service(window.plan, results)
        boundary["elapsed_ms"] = p99_ms_max

        # The p99 still passes when a single slower request exceeds the absolute limit.
        slower[0]["elapsed_ms"] = 5001
        with pytest.raises(ValueError, match=f"{method} inventory or latency"):
            check_service(window.plan, results)
        slower[0]["elapsed_ms"] = 5000


def test_window_stops_on_missing_or_below_floor_sample() -> None:
    for row, reason in (
        ({}, "expected JSON"),
        ({**round_sample(), "live_entries": 243}, "insufficient steady occupancy"),
    ):
        window = _SteadyWindow()
        with (
            patch.object(window, "sample", return_value=row),
            pytest.raises(ValueError, match=reason),
        ):
            window.run()
        assert len(window.starts) < 12
        assert window.quiet_deadline_at_seconds is None


def test_window_checks_cpu_budget_after_last_round() -> None:
    window = _SteadyWindow()
    samples = [round_sample(), round_sample(kuna=900, verifier=29)]
    with (
        patch.object(window, "resources", side_effect=samples),
        pytest.raises(ValueError, match="steady CPU breach"),
    ):
        window.run()
    assert len(window.rounds) == 200
    assert window.quiet_deadline_at_seconds is None


def test_cpu_sampling_rejects_verifier_counter_regression() -> None:
    window = _SteadyWindow()
    # All counters start at 14. Only comparison with the previous round catches 15 → 14.
    samples = [round_sample(verifier=15), *(round_sample(kuna=16) for _ in range(199))]
    with (
        patch.object(window, "sample", side_effect=samples) as sample,
        pytest.raises(ValueError, match="CPU counter regressed"),
    ):
        window.run()
    assert sample.call_count == 2


def test_window_rejects_late_replacement_without_shifting_offer() -> None:
    window = _SteadyWindow("byte", replacement_delay_seconds=0.5)
    with pytest.raises(ValueError, match="missed offer 3"):
        window.run()
    assert len(window.starts) == 3
    assert [row["submitted"] for row in records(window.record["offered"])] == [0, 0.5, 1, None]
    assert "final" not in window.record
    assert window.quiet_deadline_at_seconds is None


@pytest.mark.parametrize(
    ("release_first", "failures", "submitted", "error"),
    [
        pytest.param(False, (), [0, 0.5, 1, 1.625, None], "missed offer 4", id="all-workers-busy"),
        pytest.param(
            True, (), [0, 0.5, 1, 1.625, 2, None], "missed offer 5", id="one-worker-released"
        ),
        pytest.param(
            False, (1,), [0, 0.5, 1, 1.625, None], "missed offer 4", id="miss-before-worker-error"
        ),
        pytest.param(
            True, (0, 1), [0, 0.5, 1, 1.625], "required operation 0 failed", id="two-worker-errors"
        ),
    ],
)
def test_window_preserves_worker_outcomes_and_first_failure_at_capacity(
    release_first: bool, failures: tuple[int, ...], submitted: list[float | None], error: str
) -> None:
    data = HeldWorkers()
    window = _SteadyWindow()
    window.failures = failures
    sleep = window.clock.sleep

    def advance(seconds: float) -> None:
        sleep(seconds)
        if release_first and window.clock.now == 12:
            data.complete_first()

    with patch.object(window.clock, "sleep", advance), pytest.raises(ValueError, match=error):
        window.run(data=data)

    offers = records(window.record["offered"])
    assert [row["submitted"] for row in offers] == submitted
    assert [start - 10 for start, _ in window.starts] == [t for t in submitted if t is not None]
    assert data.completed == len(data.issued) == len(window.starts)
    for i, row in enumerate(offers):
        if i in failures:
            assert row["worker_failure"] == "exception"
        if i in failures or submitted[i] is None:
            assert "result" not in row
        else:
            assert row["result"] == window.returned[10 + i / 2]
    assert "synthetic-worker-text" not in json.dumps(window.record)
    assert "final" not in window.record
    assert window.quiet_deadline_at_seconds is None


@pytest.mark.parametrize("fail_put", [False, True], ids=["created", "worker-exception"])
def test_window_keeps_queued_put_outcome_when_worker_start_fails(fail_put: bool) -> None:
    window = _SteadyWindow()
    release = threading.Event()
    threads: list[threading.Thread] = []
    start = threading.Thread.start
    request = window.request

    def fail_third_start(thread: threading.Thread) -> None:
        if len(threads) == 2:
            release.set()
            raise RuntimeError("cannot start PUT worker")
        start(thread)
        threads.append(thread)

    def hold_reads(
        connection: object, method: str, *args: object, timeout_seconds: float
    ) -> ResponseObservation:
        assert release.wait(3)
        if method == "PUT" and fail_put:
            raise ValueError("synthetic-put-worker-text")
        return request(connection, method, *args, timeout_seconds=timeout_seconds)

    with (
        patch.object(window, "request", hold_reads),
        patch.object(threading.Thread, "start", fail_third_start),
        pytest.raises(RuntimeError, match="cannot start PUT worker"),
    ):
        window.run(data=ThreadPoolExecutor(4))

    assert len(threads) == 2 and not any(thread.is_alive() for thread in threads)
    first, second, put = records(window.record["offered"])
    assert put["submitted"] is None
    assert [first["result"], second["result"]] == [window.returned[10], window.returned[10.5]]
    if fail_put:
        assert put["worker_failure"] == "exception"
        assert "result" not in put
        assert "synthetic-put-worker-text" not in json.dumps(window.record)
    else:
        assert put["result"] == window.returned[11]
        assert window.returned[11]["status"] == 201
    assert "final" not in window.record
    assert window.quiet_deadline_at_seconds is None


@pytest.mark.parametrize("interrupt_observer", [False, True], ids=["consumer", "observer"])
def test_window_joins_threads_on_start_interrupt(interrupt_observer: bool) -> None:
    window = _SteadyWindow()
    start_thread = threading.Thread.start
    started: list[threading.Thread] = []

    def start(thread: threading.Thread) -> None:
        start_thread(thread)
        started.append(thread)
        signal.raise_signal(signal.SIGINT)

    try:
        with (
            patch.object(threading.Thread, "start", start),
            patch.object(
                threading.Thread, "join", autospec=True, side_effect=threading.Thread.join
            ) as join,
            pytest.raises(KeyboardInterrupt),
        ):
            window.run(
                observation=ThreadPoolExecutor(1) if interrupt_observer else None,
                data=None if interrupt_observer else ThreadPoolExecutor(4),
            )
        (thread,) = started
        join.assert_any_call(thread)
        assert not thread.is_alive()
        if interrupt_observer:
            assert len(window.rounds) == 1
        else:
            result = object_record(records(window.record["offered"])[0]["result"])
            assert (result["key"], result["outcome"]) == (window.plan[0][1].key, "success")
    finally:
        for thread in started:
            thread.join(timeout=2)


def test_window_finishes_pending_observation_before_delivering_alarm() -> None:
    window = _SteadyWindow()
    sampling, release, finished = threading.Event(), threading.Event(), threading.Event()
    pool = ThreadPoolExecutor(1)
    sleep = window.clock.sleep
    shutdown = pool.shutdown

    def hold_sample(*_args: object) -> dict[str, object]:
        sampling.set()
        if not release.wait(3):
            raise RuntimeError("test did not release held observation")
        finished.set()
        return round_sample()

    def fail_after_sample_starts(seconds: float) -> None:
        if window.clock.now >= 13:
            assert sampling.wait(2)
            assert signal.getsignal(signal.SIGALRM) is not alarm
            raise RuntimeError("abort while observation is held")
        sleep(seconds)

    def interrupt_shutdown(*, wait: bool) -> None:
        assert wait and sampling.is_set() and not finished.is_set()
        signal.raise_signal(signal.SIGALRM)
        release.set()
        shutdown(wait=wait)
        assert finished.is_set()

    def alarm(_signum: int, _frame: object) -> None:
        assert finished.is_set()
        raise KeyboardInterrupt("campaign alarm")

    previous = signal.signal(signal.SIGALRM, alarm)
    try:
        with (
            patch.object(window.clock, "sleep", fail_after_sample_starts),
            patch.object(window, "sample", hold_sample),
            patch.object(pool, "shutdown", interrupt_shutdown),
            pytest.raises(KeyboardInterrupt, match="campaign alarm"),
        ):
            window.run(observation=pool)
        assert signal.getsignal(signal.SIGALRM) is alarm
    finally:
        release.set()
        shutdown(wait=True)
        signal.signal(signal.SIGALRM, previous)
