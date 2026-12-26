"""Challenge live capacity byte observations without sockets."""

import hashlib
import http.client
import io
import signal
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from unittest.mock import ANY, Mock, patch

from kuna_tooling.benchmark.capacity.fixture import (
    Window,
    capacity_interrupt_checkpoints,
    check_split_put,
    require_store,
)
from kuna_tooling.benchmark.capacity.records import Operation, Value
from kuna_tooling.benchmark.capacity.trial import exercise_recovered_store
from kuna_tooling.http_wire import ResponseObservation, request_connection
from kuna_tooling.protected_access import ProtectedNginx


def wire_response(status: int, body: bytes = b"") -> ResponseObservation:
    return ResponseObservation(status, len(body), hashlib.sha256(body).digest())


class InterruptTests(unittest.TestCase):
    def test_both_handlers_are_restored_before_ctrl_c_is_delivered(self) -> None:
        self.check_interrupted_restore(signal.SIGINT)

    def test_one_shot_alarm_between_restores_cannot_leak_the_ctrl_c_handler(self) -> None:
        self.check_interrupted_restore(signal.SIGALRM)

    def check_interrupted_restore(self, signum: signal.Signals) -> None:
        alarm = Mock(side_effect=KeyboardInterrupt("alarm"))
        interrupt = Mock(side_effect=KeyboardInterrupt("interrupt"))
        set_handler = signal.signal
        previous_alarm = set_handler(signal.SIGALRM, alarm)
        previous_interrupt = set_handler(signal.SIGINT, interrupt)
        restored: list[int] = []

        def signal_during_restore(number: int, handler: Callable[..., object]) -> object:
            previous = set_handler(number, handler)
            if handler in (alarm, interrupt):
                restored.append(number)
                if len(restored) == 1:
                    self.assertIs(signal.getsignal(signal.SIGALRM), alarm)
                    self.assertIsNot(signal.getsignal(signal.SIGINT), interrupt)
                    signal.raise_signal(signum)
            return previous

        try:
            with (
                patch.object(signal, "signal", signal_during_restore),
                self.assertRaisesRegex(
                    KeyboardInterrupt, "alarm" if signum == signal.SIGALRM else "interrupt"
                ),
                capacity_interrupt_checkpoints(),
            ):
                pass
            self.assertIs(signal.getsignal(signal.SIGALRM), alarm)
            self.assertIs(signal.getsignal(signal.SIGINT), interrupt)
            self.assertEqual(restored[0], signal.SIGALRM)
            self.assertEqual(restored[-1], signal.SIGINT)
        finally:
            set_handler(signal.SIGALRM, previous_alarm)
            set_handler(signal.SIGINT, previous_interrupt)


class WireTests(unittest.TestCase):
    def test_split_put_keeps_the_507_distinction_without_saving_the_body(self) -> None:
        for body, outcome in ((b"upload rejected\n", "rejection"), (b"storage failed\n", "error")):
            record: dict[str, object] = {}
            response = Mock(status=507, length=0)
            response.read.return_value = body
            with self.assertRaisesRegex(ValueError, "multi-victim PUT failed"):
                check_split_put(response, "key", record)
            self.assertEqual(
                record["split_put"],
                {
                    "method": "PUT",
                    "key": "key",
                    "status": 507,
                    "outcome": outcome,
                    "response_bytes": len(body),
                    "response_sha256": hashlib.sha256(body).hexdigest(),
                },
            )

    def test_truncated_response_cannot_pass_even_if_expected_bytes_arrived(self) -> None:
        sock = Mock()
        sock.makefile.return_value = io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nabc")
        response = http.client.HTTPResponse(sock)
        response.begin()
        connection = Mock()
        connection.getresponse.return_value = response
        with self.assertRaises(http.client.IncompleteRead):
            request_connection(connection, "GET", "/", None)
        connection.close.assert_called_once()

    def test_request_counts_and_hashes_streamed_bytes(self) -> None:
        source = io.BytesIO(b"abc")

        def short_read(size: int) -> bytes:
            self.assertGreater(size, 0)
            self.assertLessEqual(size, 64 * 1024)
            return source.read(min(size, 1))

        connection = Mock()
        response = connection.getresponse.return_value
        response.status, response.length = 200, 0
        response.read.side_effect = short_read
        self.assertEqual(
            request_connection(connection, "GET", "/", None), wire_response(200, b"abc")
        )
        connection.close.assert_called_once()


class WindowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.rows: list[Operation] = []
        self.proxy = Mock(spec=ProtectedNginx)
        self.window = Window(self.proxy, "trial", time.monotonic() + 5, self.rows)
        transport = patch("kuna_tooling.benchmark.capacity.fixture.request_with_deadline")
        self.request = transport.start()
        self.addCleanup(transport.stop)

    def test_wrong_length_and_same_length_wrong_bytes_fail_the_live_window(self) -> None:
        value = Value(1, 4)
        for body in (b"", b"xxxx"):
            with self.subTest(body=body):
                self.rows.clear()
                self.request.return_value = wire_response(200, body)
                with self.assertRaisesRegex(RuntimeError, "required successful work"):
                    self.window.batch([("GET", value)], 1)
                self.assertEqual([row["outcome"] for row in self.rows], ["error"])

    def test_requests_use_planned_version_and_role_and_record_the_wire_outcome(self) -> None:
        value = Value(7, 4, version=2)
        key = hashlib.sha256(b"standalone-v1/7").hexdigest()
        payload = hashlib.shake_256(b"standalone-v1/7/2").digest(4)
        self.proxy.authorization.side_effect = {
            "reader": "read credential",
            "writer": "write credential",
        }.__getitem__

        for method, status, body, outcome in (
            ("GET", 200, payload, "success"),
            ("PUT", 201, b"", "success"),
            ("PUT", 201, b"unexpected", "error"),
            ("GET", 206, payload, "error"),
            ("GET", 404, b"", "miss"),
            ("PUT", 200, b"", "error"),
            ("PUT", 404, b"", "error"),
            ("PUT", 409, b"", "rejection"),
            ("PUT", 413, b"", "rejection"),
            ("GET", 503, b"", "rejection"),
            ("PUT", 504, b"", "error"),
            ("PUT", 507, b"upload rejected\n", "rejection"),
            ("PUT", 507, b"storage failed\n", "error"),
        ):
            with self.subTest(method=method, status=status, body=body):
                self.request.reset_mock()
                self.request.return_value = wire_response(status, body)
                row = self.window.operation((method, value))
                self.request.assert_called_once_with(
                    self.proxy.connection.return_value,
                    method,
                    f"/rust-ci/v1/b/a/2/{key}",
                    payload if method == "PUT" else None,
                    {"Authorization": "write credential" if method == "PUT" else "read credential"},
                    timeout_seconds=ANY,
                )
                self.assertEqual(
                    (row["key"], row["version"], row["request_sha256"]),
                    (key, 2, hashlib.sha256(payload).hexdigest() if method == "PUT" else None),
                )
                self.assertEqual(
                    (row["status"], row["response_bytes"], row["response_sha256"], row["outcome"]),
                    (status, len(body), hashlib.sha256(body).hexdigest(), outcome),
                )

    def test_batch_preserves_both_completed_siblings_of_a_raised_operation(self) -> None:
        first, middle, last = (Value(i, 4) for i in range(3))
        self.request.side_effect = [
            wire_response(201),
            ValueError("middle operation"),
            wire_response(201),
        ]
        with self.assertRaisesRegex(ValueError, "middle operation"):
            self.window.batch([("PUT", value) for value in (first, middle, last)], 1)
        self.assertEqual(
            [(row["key"], row["outcome"]) for row in self.rows],
            [(first.key, "success"), (last.key, "success")],
        )

    def test_interrupted_submission_keeps_only_returned_rows_after_workers_retire(self) -> None:
        participants: set[threading.Thread] = set()
        submit = ThreadPoolExecutor.submit
        submitted = 0

        def interrupt_second(
            pool: ThreadPoolExecutor, job: Callable[..., None], *args: object
        ) -> Future[None]:
            nonlocal submitted
            if not submitted:
                self.addCleanup(pool.shutdown)
            future = submit(pool, job, *args)
            submitted += 1
            if submitted == 2:
                raise KeyboardInterrupt("submission interrupted")
            return future

        def receive(*_args: object, **_kwargs: object) -> ResponseObservation:
            participants.add(threading.current_thread())
            return wire_response(201)

        self.request.side_effect = receive
        values = [Value(i, 4) for i in range(3)]
        with (
            patch.object(ThreadPoolExecutor, "submit", interrupt_second),
            self.assertRaisesRegex(KeyboardInterrupt, "submission interrupted"),
        ):
            self.window.batch([("PUT", value) for value in values], 1)
        self.assertEqual([row["key"] for row in self.rows], [value.key for value in values[:2]])
        self.assertFalse(any(thread.is_alive() for thread in participants))

    def test_campaign_alarm_during_worker_start(self) -> None:
        self.check_interrupted_start(signal.SIGALRM)

    def test_ctrl_c_during_worker_start(self) -> None:
        self.check_interrupted_start(signal.SIGINT)

    def check_interrupted_start(self, signum: signal.Signals) -> None:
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
            self.assertTrue(entered.wait(2))
            # Interrupt before the executor has registered the live thread for shutdown.
            signal.raise_signal(signum)
            release.set()

        self.request.side_effect = hold_request
        interrupt = Mock(side_effect=KeyboardInterrupt("batch interrupted"))
        previous = signal.signal(signum, interrupt)
        try:
            value = Value(1, 4)
            with (
                patch.object(threading.Thread, "start", start_with_signal),
                self.assertRaisesRegex(KeyboardInterrupt, "batch interrupted"),
            ):
                self.window.batch([("PUT", value), ("GET", value)], 1)
            self.assertIs(signal.getsignal(signum), interrupt)
            self.assertEqual(
                [(row["method"], row["outcome"]) for row in self.rows], [("PUT", "success")]
            )
            self.assertFalse(threads[0].is_alive())
        finally:
            signal.signal(signum, previous)
            release.set()
            for thread in threads:
                thread.join(timeout=2)
                self.assertFalse(thread.is_alive())

    def test_recovery_requires_the_settled_inventory_then_fresh_publication_and_read(self) -> None:
        values = [Value(index, 4) for index in range(5)]
        by_key = {value.key: value for value in values}
        bodies = {value.key: value.payload() for value in values}
        stored: dict[str, object] = {
            key: {"body_bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}
            for key, body in bodies.items()
        }
        fresh = Value(99, 4)

        def exchange(
            _connection: object,
            method: str,
            target: str,
            body: bytes | None,
            *_args: object,
            **_kwargs: object,
        ) -> ResponseObservation:
            key = target.rsplit("/", 1)[1]
            if method == "PUT":
                self.assertEqual((key, body), (fresh.key, fresh.payload()))
                bodies[key] = body or b""
                return wire_response(201)
            self.assertEqual(method, "GET")
            return wire_response(200, bodies[key])

        self.request.side_effect = exchange
        exercise_recovered_store(self.window, stored, by_key, fresh)
        self.assertCountEqual([row["key"] for row in self.rows[:-2]], by_key.keys())
        self.assertEqual(
            [(row["method"], row["key"]) for row in self.rows[-2:]],
            [("PUT", fresh.key), ("GET", fresh.key)],
        )

        # Five successful GETs aren't enough if two read the same key.
        first, *_, last = sorted(by_key)
        self.rows.clear()
        with self.assertRaisesRegex(ValueError, "recovery GETs differ from settled inventory"):
            exercise_recovered_store(self.window, stored, {**by_key, last: by_key[first]}, fresh)
        self.assertEqual([row["outcome"] for row in self.rows], ["success"] * 5)

        batch = self.window.batch

        def skip_fresh_read(items: list[tuple[str, Value]], concurrency: int) -> None:
            if items != [("GET", fresh)]:
                batch(items, concurrency)

        with (
            patch.object(self.window, "batch", skip_fresh_read),
            self.assertRaisesRegex(ValueError, "missing required work"),
        ):
            exercise_recovered_store(self.window, stored, by_key, fresh)


class CapacityFixtureTests(unittest.TestCase):
    def test_physical_store_requires_the_independently_expected_version(self) -> None:
        value = Value(5, 32)
        wrong_version = Value(5, 32, 1)
        payload = wrong_version.payload()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / value.key).write_bytes(
                b"KUNA0001"
                + len(payload).to_bytes(8, "little")
                + hashlib.sha256(payload).digest()
                + payload
            )

            with self.assertRaisesRegex(RuntimeError, "independently expected bytes"):
                require_store(root, {value.key: value})
            require_store(root, {wrong_version.key: wrong_version})


if __name__ == "__main__":
    unittest.main()
