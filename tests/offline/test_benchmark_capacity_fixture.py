"""Challenge live capacity byte observations without sockets."""

import hashlib
import http.client
import io
import signal
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from kuna_tooling.benchmark.capacity import fixture
from kuna_tooling.benchmark.capacity.evidence import check_body_digests, check_operations
from kuna_tooling.benchmark.capacity.fixture import Window
from kuna_tooling.benchmark.capacity.records import Value, Work
from kuna_tooling.benchmark.capacity.trial import exercise_recovered_store
from kuna_tooling.http_wire import ResponseObservation, request_connection
from kuna_tooling.protected_access import ProtectedNginx


def wire_response(status: int, body: bytes = b"") -> ResponseObservation:
    return ResponseObservation(status, len(body), hashlib.sha256(body).digest())


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGALRM])
def test_interrupt_between_restores_cannot_leak_a_handler(signum: signal.Signals) -> None:
    alarm = Mock(side_effect=KeyboardInterrupt("alarm"))
    interrupt = Mock(side_effect=KeyboardInterrupt("interrupt"))
    set_handler = signal.signal
    previous_alarm = set_handler(signal.SIGALRM, alarm)
    previous_interrupt = set_handler(signal.SIGINT, interrupt)
    fired = False

    def signal_during_restore(number: int, handler: Callable[..., object]) -> object:
        nonlocal fired
        previous = set_handler(number, handler)
        if handler is alarm and not fired:
            fired = True
            assert signal.getsignal(signal.SIGINT) is not interrupt
            signal.raise_signal(signum)
        return previous

    try:
        expected = "alarm" if signum == signal.SIGALRM else "interrupt"
        with (
            patch.object(signal, "signal", signal_during_restore),
            pytest.raises(KeyboardInterrupt, match=expected),
            fixture.capacity_interrupt_checkpoints(),
        ):
            pass
        assert signal.getsignal(signal.SIGALRM) is alarm
        assert signal.getsignal(signal.SIGINT) is interrupt
    finally:
        set_handler(signal.SIGALRM, previous_alarm)
        set_handler(signal.SIGINT, previous_interrupt)


def test_split_put_keeps_the_507_distinction_without_saving_the_body() -> None:
    for body, outcome in ((b"upload rejected\n", "rejection"), (b"storage failed\n", "error")):
        record: dict[str, object] = {}
        response = Mock(status=507, length=0)
        response.read.return_value = body
        with pytest.raises(ValueError, match="multi-victim PUT failed"):
            fixture.check_split_put(response, "key", record)
        assert record["split_put"] == {
            "method": "PUT",
            "key": "key",
            "status": 507,
            "outcome": outcome,
            "response_bytes": len(body),
            "response_sha256": hashlib.sha256(body).hexdigest(),
        }


def test_truncated_response_cannot_pass_even_if_expected_bytes_arrived() -> None:
    sock = Mock()
    sock.makefile.return_value = io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nabc")
    response = http.client.HTTPResponse(sock)
    response.begin()
    connection = Mock()
    connection.getresponse.return_value = response
    with pytest.raises(http.client.IncompleteRead):
        request_connection(connection, "GET", "/", None)
    connection.close.assert_called_once()


def test_request_counts_and_hashes_streamed_bytes() -> None:
    source = io.BytesIO(b"abc")

    def short_read(size: int) -> bytes:
        assert 0 < size <= 64 * 1024
        return source.read(1)

    connection = Mock()
    response = connection.getresponse.return_value
    response.status, response.length = 200, 0
    response.read.side_effect = short_read
    assert request_connection(connection, "GET", "/", None) == wire_response(200, b"abc")
    connection.close.assert_called_once()


@pytest.fixture
def wire() -> Iterator[Mock]:
    with patch.object(fixture, "request_with_deadline") as transport:
        yield transport


@pytest.fixture
def window() -> Window:
    proxy = Mock(spec=ProtectedNginx)
    proxy.authorization.side_effect = "token:{}".format
    return Window(proxy, "trial", time.monotonic() + 5, [])


def test_planned_version_and_role_and_independent_digest_checks(window: Window, wire: Mock) -> None:
    value = Value(7, 4, version=2)
    key = hashlib.sha256(b"standalone-v1/7").hexdigest()
    path = f"/rust-ci/v1/b/a/2/{key}"
    payload = hashlib.shake_256(b"standalone-v1/7/2").digest(4)
    plan: list[Work] = [("PUT", value), ("GET", value)]
    wire.side_effect = [wire_response(201), wire_response(200, payload)]
    window.batch(plan, 1)
    assert [call.args[1:] for call in wire.call_args_list] == [
        ("PUT", path, payload, {"Authorization": "token:writer"}),
        ("GET", path, None, {"Authorization": "token:reader"}),
    ]
    rows = window.observations
    check_operations(plan, rows)
    with patch.object(Value, "payload", side_effect=AssertionError("producer recipe called")):
        check_body_digests(plan, rows)

    put, get = rows
    with pytest.raises(ValueError, match="wrong HTTP response"):
        check_operations(plan, [put, {**get, "status": 500}])
    stale = hashlib.sha256(hashlib.shake_256(b"standalone-v1/7/0").digest(4)).hexdigest()
    with pytest.raises(ValueError, match="wrong response digest"):
        check_body_digests(plan, [put, {**get, "response_sha256": stale}])
    with pytest.raises(ValueError, match="wrong request digest"):
        check_body_digests(plan, [{**put, "request_sha256": stale}, get])


def test_sixteen_reads_of_one_retained_object_do_not_qualify(window: Window, wire: Mock) -> None:
    # Only the keys distinguish these reads, not their versions or lengths.
    plan: list[Work] = [("GET", Value(i, 4)) for i in range(16)]
    wire.return_value = wire_response(200, plan[0][1].payload())
    row = window.operation(plan[0])
    check_operations(plan[:1], [row])
    with pytest.raises(ValueError, match="wrong or unsuccessful"):
        check_operations(plan, [row] * 16)


def test_failed_batch_retains_the_wire_outcome(window: Window, wire: Mock) -> None:
    value = Value(1, 4)
    for method, status, body, outcome in (
        ("GET", 200, b"", "error"),
        ("GET", 200, b"xxxx", "error"),
        ("GET", 206, value.payload(), "error"),
        ("GET", 404, b"", "miss"),
        ("GET", 503, b"", "rejection"),
        ("PUT", 201, b"unexpected", "error"),
        ("PUT", 200, b"", "error"),
        ("PUT", 404, b"", "error"),
        ("PUT", 409, b"", "rejection"),
        ("PUT", 413, b"", "rejection"),
        ("PUT", 504, b"", "error"),
        ("PUT", 507, b"upload rejected\n", "rejection"),
        ("PUT", 507, b"storage failed\n", "error"),
    ):
        wire.return_value = wire_response(status, body)
        with pytest.raises(RuntimeError, match="required successful work"):
            window.batch([(method, value)], 1)
        (row,) = window.observations
        window.observations.clear()
        assert (row["status"], row["outcome"]) == (status, outcome)
        assert row["response_bytes"] == len(body)
        assert row["response_sha256"] == hashlib.sha256(body).hexdigest()


def test_batch_preserves_completed_siblings_of_a_raised_operation(
    window: Window, wire: Mock
) -> None:
    first, middle, last = (Value(i, 4) for i in range(3))
    wire.side_effect = [wire_response(201), ValueError("middle operation"), wire_response(201)]
    with pytest.raises(ValueError, match="middle operation"):
        window.batch([("PUT", value) for value in (first, middle, last)], 1)
    assert [(row["key"], row["outcome"]) for row in window.observations] == [
        (first.key, "success"),
        (last.key, "success"),
    ]


def test_interrupted_submission_keeps_returned_rows_after_retirement(
    window: Window, wire: Mock, request: pytest.FixtureRequest
) -> None:
    participants: set[threading.Thread] = set()
    submit = ThreadPoolExecutor.submit
    submitted = 0

    def interrupt_second(
        pool: ThreadPoolExecutor, job: Callable[..., None], *args: object
    ) -> Future[None]:
        nonlocal submitted
        if not submitted:
            request.addfinalizer(pool.shutdown)
        future = submit(pool, job, *args)
        submitted += 1
        if submitted == 2:
            raise KeyboardInterrupt("submission interrupted")
        return future

    def receive(*_args: object, **_kwargs: object) -> ResponseObservation:
        participants.add(threading.current_thread())
        return wire_response(201)

    wire.side_effect = receive
    plan: list[Work] = [("PUT", Value(i, 4)) for i in range(3)]
    with (
        patch.object(ThreadPoolExecutor, "submit", interrupt_second),
        pytest.raises(KeyboardInterrupt, match="submission interrupted"),
    ):
        window.batch(plan, 1)
    assert [row["key"] for row in window.observations] == [value.key for _, value in plan[:2]]
    assert participants and not any(thread.is_alive() for thread in participants)


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGALRM])
def test_interrupt_during_worker_start(window: Window, wire: Mock, signum: signal.Signals) -> None:
    entered, release = threading.Event(), threading.Event()
    threads: list[threading.Thread] = []
    start = threading.Thread.start

    def hold_request(*_args: object, **_kwargs: object) -> ResponseObservation:
        entered.set()
        if not release.wait(5):
            raise RuntimeError("control did not release the request")
        return wire_response(201)

    def start_with_signal(thread: threading.Thread) -> None:
        threads.append(thread)
        start(thread)
        assert entered.wait(2)
        # Interrupt before the executor has registered the live thread for shutdown.
        signal.raise_signal(signum)
        release.set()

    wire.side_effect = hold_request
    interrupt = Mock(side_effect=KeyboardInterrupt("batch interrupted"))
    previous = signal.signal(signum, interrupt)
    try:
        value = Value(1, 4)
        with (
            patch.object(threading.Thread, "start", start_with_signal),
            pytest.raises(KeyboardInterrupt, match="batch interrupted"),
        ):
            window.batch([("PUT", value), ("GET", value)], 1)
        assert signal.getsignal(signum) is interrupt
        assert [(row["method"], row["outcome"]) for row in window.observations] == [
            ("PUT", "success")
        ]
        assert threads and not any(thread.is_alive() for thread in threads)
    finally:
        signal.signal(signum, previous)
        release.set()
        for thread in threads:
            thread.join(timeout=2)
            assert not thread.is_alive()


def test_recovery_requires_settled_inventory_then_fresh_put_and_get(
    window: Window, wire: Mock
) -> None:
    values = [Value(i, 4) for i in range(5)]
    by_key = {v.key: v for v in values}
    stored: dict[str, object] = {
        v.key: {"body_bytes": 4, "sha256": hashlib.sha256(v.payload()).hexdigest()} for v in values
    }
    fresh = Value(99, 4)
    responses = {v.key: wire_response(200, v.payload()) for v in values}

    def exchange(
        _conn: object,
        method: str,
        target: str,
        body: bytes | None,
        *_args: object,
        **_kwargs: object,
    ) -> ResponseObservation:
        key = target.rsplit("/", 1)[1]
        if method == "PUT":
            assert key == fresh.key and body is not None and body == fresh.payload()
            responses[key] = wire_response(200, body)
            return wire_response(201)
        assert method == "GET"
        return responses[key]

    wire.side_effect = exchange
    exercise_recovered_store(window, stored, by_key, fresh)
    assert sorted(row["key"] for row in window.observations[:-2]) == sorted(by_key)
    check_operations([("PUT", fresh), ("GET", fresh)], window.observations[-2:])

    # Five successful GETs aren't enough if two read the same key.
    first, *_, last = sorted(by_key)
    window.observations.clear()
    with pytest.raises(ValueError, match="recovery GETs differ from settled inventory"):
        exercise_recovered_store(window, stored, {**by_key, last: by_key[first]}, fresh)
    assert [row["outcome"] for row in window.observations] == ["success"] * 5

    batch = window.batch

    def skip_fresh_read(items: list[Work], concurrency: int) -> None:
        if items != [("GET", fresh)]:
            batch(items, concurrency)

    with (
        patch.object(window, "batch", skip_fresh_read),
        pytest.raises(ValueError, match="missing required work"),
    ):
        exercise_recovered_store(window, stored, by_key, fresh)


def test_physical_store_requires_the_independently_expected_version(tmp_path: Path) -> None:
    value = Value(5, 32)
    wrong_version = Value(5, 32, 1)
    payload = wrong_version.payload()
    (tmp_path / value.key).write_bytes(
        b"KUNA0001"
        + len(payload).to_bytes(8, "little")
        + hashlib.sha256(payload).digest()
        + payload
    )
    with pytest.raises(RuntimeError, match="independently expected bytes"):
        fixture.require_store(tmp_path, {value.key: value})
    fixture.require_store(tmp_path, {wrong_version.key: wrong_version})
