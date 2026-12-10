"""Test the benchmark's measurements and checks without opening sockets or reading /proc."""

import hashlib
import http.client
import io
import itertools
import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

from kuna_tooling.benchmark.campaign import (
    AllocationCapture,
    benchmark,
    capture,
    require_bounded_allocations,
)
from kuna_tooling.benchmark.campaign import (
    main as benchmark_main,
)
from kuna_tooling.benchmark.evidence import verify_benchmark
from kuna_tooling.benchmark.workload import (
    ExpectedValue,
    WorkloadResult,
    response_outcome,
    workload,
)
from kuna_tooling.evidence_json import object_record
from kuna_tooling.http_wire import ResponseObservation, request_connection


class BenchmarkScheduleTests(unittest.TestCase):
    def test_campaign_import_does_not_load_client_or_capacity_scenarios(self) -> None:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; import kuna_tooling.benchmark.campaign; "
                "unexpected = {'kuna_tooling.client', 'kuna_tooling.trace_proxy', "
                "'kuna_tooling.benchmark.capacity.trial'} & sys.modules.keys(); "
                "raise SystemExit(str(unexpected) if unexpected else 0)",
            ],
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_allocation_failure_retains_captures_and_retires_the_daemon(self) -> None:
        initial: AllocationCapture = {
            "application_allocations": 100,
            "application_allocated_bytes": 1000,
        }
        final: AllocationCapture = {
            "application_allocations": 105,
            "application_allocated_bytes": 1256,
        }

        def successful(
            _port: int,
            _pid: int,
            _size_bytes: int,
            _concurrency: int,
            operation_count: int,
            _method: str,
            **_options: object,
        ) -> dict[str, object]:
            return {"successful": operation_count}

        with tempfile.TemporaryDirectory() as directory:
            evidence = Path(directory)
            with (
                patch("kuna_tooling.benchmark.campaign.Daemon") as daemon,
                patch("kuna_tooling.benchmark.campaign.capture", side_effect=[initial, final]),
                patch(
                    "kuna_tooling.benchmark.campaign.workload", side_effect=successful
                ) as workloads,
                self.assertRaisesRegex(
                    RuntimeError, "allocator delta outside bounded runtime budget"
                ),
            ):
                benchmark(evidence)

            # All 15 non-pressure windows share one daemon and one total allocation budget.
            self.assertEqual(workloads.call_count, 15)
            daemon.return_value.stop.assert_called_once()
            self.assertEqual(
                json.loads((evidence / "bench-initial-capture-False.json").read_text()), initial
            )
            self.assertEqual(json.loads((evidence / "bench-capture-False.json").read_text()), final)
            self.assertFalse((evidence / "benchmark.json").exists())

    def test_allocation_budget_allows_only_bounded_cached_worker_contexts(self) -> None:
        initial: AllocationCapture = {
            "application_allocations": 100,
            "application_allocated_bytes": 1000,
        }
        for allocation_count_delta, allocated_bytes_delta in ((0, 0), (3, 192), (4, 256)):
            with self.subTest(
                count_delta=allocation_count_delta, bytes_delta=allocated_bytes_delta
            ):
                require_bounded_allocations(
                    initial,
                    {
                        "application_allocations": 100 + allocation_count_delta,
                        "application_allocated_bytes": 1000 + allocated_bytes_delta,
                    },
                )
        for allocation_count_delta, allocated_bytes_delta in ((5, 256), (4, 257), (-1, 0), (0, -1)):
            with (
                self.subTest(count_delta=allocation_count_delta, bytes_delta=allocated_bytes_delta),
                self.assertRaisesRegex(
                    RuntimeError, "allocator delta outside bounded runtime budget"
                ),
            ):
                require_bounded_allocations(
                    initial,
                    {
                        "application_allocations": 100 + allocation_count_delta,
                        "application_allocated_bytes": 1000 + allocated_bytes_delta,
                    },
                )


class BenchmarkCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        cleanup = ExitStack()
        self.addCleanup(cleanup.close)
        self.root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        cleanup.enter_context(
            patch.dict(os.environ, {"KUNA_BENCH_REPETITIONS": "1", "KUNA_BENCH_STANDALONE": "0"})
        )
        self.daemon = cleanup.enter_context(patch("kuna_tooling.benchmark.campaign.Daemon"))
        cleanup.enter_context(
            patch(
                "kuna_tooling.benchmark.campaign.capture",
                return_value={"application_allocations": 0, "application_allocated_bytes": 0},
            )
        )
        cleanup.enter_context(
            patch("kuna_tooling.benchmark.campaign.workload", side_effect=self.observed)
        )
        cleanup.enter_context(
            patch("kuna_tooling.benchmark.campaign.measurement_identity", return_value={})
        )

    def observed(
        self,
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
    ) -> dict[str, object]:
        # Reflect one requested workload, not another campaign inventory. The real
        # driver chooses work and the independent observer decides what was required.
        unique_key_count = operation_count if key_count is None else key_count
        rejected_count = 1 if pressure else 0
        successful_count = operation_count - rejected_count
        statuses = {"201" if method == "PUT" else "200": successful_count}
        if rejected_count:
            statuses["503"] = rejected_count
        outcome_counts = {"success": successful_count, "rejection": rejected_count}
        return {
            "method": method,
            "size_bytes": size_bytes,
            "concurrency": concurrency,
            "operations": operation_count,
            "pressure": pressure,
            "inspection": include_inspection,
            "inspection_count": operation_count if include_inspection else 0,
            "inspection_p99_ms": 1.0 if include_inspection else None,
            "offered": operation_count,
            "successful": successful_count,
            "rejected": rejected_count,
            "admitted": {"confirmed": successful_count, "unknown": 0},
            "statuses": statuses,
            "latency_ms": {
                name: {"count": outcome_counts.get(name, 0)}
                for name in ("success", "rejection", "miss", "error", "timeout")
            },
            "workload": {
                "unique_keys": unique_key_count,
                "size_distribution": [{"body_bytes": size_bytes, "objects": unique_key_count}],
                "unique_body_bytes": size_bytes * unique_key_count,
                "retained_payload_bytes": size_bytes * unique_key_count,
                "expected_digest_bytes": unique_key_count * 32,
                "reused_operations": operation_count - unique_key_count,
                "first_offered_put_keys": unique_key_count if method == "PUT" else 0,
                "repeated_put_attempts": operation_count - unique_key_count
                if method == "PUT"
                else 0,
                "page_advice_files": 1 if cold_pages_root is not None else 0,
            },
        }

    def run_command(self, name: str = "run") -> Path:
        evidence = self.root / name
        with patch.dict(os.environ, {"KUNA_ARTIFACT_DIR": str(evidence)}):
            benchmark_main()
        return evidence

    def test_completion_follows_live_acceptance_and_all_daemon_retirement(self) -> None:
        accepted: list[int] = []

        def accept(
            repetitions: Sequence[Sequence[Mapping[str, object]]],
            configuration: Mapping[str, object],
        ) -> None:
            self.assertEqual(self.daemon.return_value.start.call_count, 3)
            self.assertEqual(self.daemon.return_value.stop.call_count, 3)
            self.assertFalse((self.root / "run/benchmark-completed.json").exists())
            verify_benchmark(repetitions, configuration)
            accepted.append(len(repetitions))

        with (
            patch("kuna_tooling.benchmark.campaign.verify_benchmark", side_effect=accept),
            patch("kuna_tooling.benchmark.capacity.trial.capacity") as capacity,
        ):
            del os.environ["KUNA_BENCH_STANDALONE"]
            evidence = self.run_command()
        capacity.assert_not_called()

        self.assertEqual(accepted, [1])
        self.assertEqual(
            json.loads((evidence / "benchmark-completed.json").read_text()),
            {"completed": True, "repetitions": 1},
        )
        repetition = evidence / "bench-repeat-0"
        windows = json.loads((repetition / "benchmark.json").read_text())
        self.assertEqual(len(windows), 17)
        self.assertEqual(
            [
                (window["inspection"], window["inspection_count"])
                for window in windows
                if window["pressure"]
            ],
            [(False, 0), (True, 384)],
        )
        for arm in (False, True):
            self.assertTrue((repetition / f"inspection-initial-{arm}-capture.json").exists())
            self.assertTrue((repetition / f"inspection-{arm}-capture.json").exists())

    def test_retired_baseline_fails_before_work(self) -> None:
        with (
            patch.dict(os.environ, {"KUNA_BENCH_STANDALONE": "1"}),
            self.assertRaisesRegex(ValueError, "retired closed-loop baseline"),
        ):
            self.run_command("retired")
        self.daemon.assert_not_called()
        self.assertEqual(list((self.root / "retired").iterdir()), [])

    def test_capacity_extension_finishes_before_completion(self) -> None:
        def extension(evidence: Path) -> None:
            self.assertEqual(self.daemon.return_value.stop.call_count, 3)
            self.assertFalse((evidence / "benchmark-completed.json").exists())

        with (
            patch.dict(os.environ, {"KUNA_BENCH_STANDALONE": "capacity"}),
            patch(
                "kuna_tooling.benchmark.capacity.trial.capacity", side_effect=extension
            ) as capacity,
        ):
            evidence = self.run_command("capacity")
        capacity.assert_called_once_with(evidence.resolve())
        self.assertTrue((evidence / "benchmark-completed.json").exists())

    def test_failed_capacity_window_prevents_benchmark_completion(self) -> None:
        with (
            patch.dict(os.environ, {"KUNA_BENCH_STANDALONE": "capacity"}),
            patch(
                "kuna_tooling.benchmark.capacity.trial.capacity",
                side_effect=ValueError("missed offer"),
            ),
            self.assertRaisesRegex(ValueError, "missed offer"),
        ):
            self.run_command("failed-capacity")
        self.assertFalse((self.root / "failed-capacity/benchmark-completed.json").exists())

    def test_default_and_explicit_repetitions_execute_the_complete_work(self) -> None:
        for value, expected in ((None, 3), ("1", 1), ("2", 2), ("4", 4), ("5", 5)):
            with self.subTest(value=value), patch.dict(os.environ):
                if value is None:
                    os.environ.pop("KUNA_BENCH_REPETITIONS", None)
                else:
                    os.environ["KUNA_BENCH_REPETITIONS"] = value
                evidence = self.run_command(str(value))
                self.assertEqual(
                    json.loads((evidence / "benchmark-completed.json").read_text())["repetitions"],
                    expected,
                )
                self.assertEqual(
                    len(list(evidence.glob("bench-repeat-*/benchmark.json"))), expected
                )

    def test_bad_live_facts_prevent_completion(self) -> None:
        # Internally consistent unique-key work still fails the independent hot-set
        # requirement. Matching derived counters must not hide the wrong workload.
        unique_only = {
            "unique_keys": 128,
            "size_distribution": [{"body_bytes": 65536, "objects": 128}],
            "unique_body_bytes": 65536 * 128,
            "retained_payload_bytes": 65536 * 128,
            "expected_digest_bytes": 128 * 32,
            "reused_operations": 0,
            "repeated_put_attempts": 0,
        }
        cases: tuple[tuple[int, str, dict[str, object]], ...] = (
            (0, "outcome accounting", {"admitted": {"confirmed": 0, "unknown": 0}}),
            (
                12,
                "cardinality/size/reuse",
                {"workload": {**unique_only, "first_offered_put_keys": 128}},
            ),
            (
                13,
                "cardinality/size/reuse",
                {"workload": {**unique_only, "first_offered_put_keys": 0}},
            ),
            (0, "cardinality/size/reuse", {"workload": {"expected_digest_bytes": 0}}),
            (14, "cold-page advice", {"workload": {"page_advice_files": 0}}),
            (16, "matched inspection pair", {"initial_store": "retained"}),
            (16, "inspection-on count", {"inspection_count": 383, "inspection_p99_ms": 1.0}),
            (16, "inspection-on count", {"inspection_count": 0, "inspection_p99_ms": None}),
            (15, "inspection-off count", {"inspection_count": 1, "inspection_p99_ms": 1.0}),
            (0, "workload differs", {"operations": 0}),
        )
        for case, (index, error, fields) in enumerate(cases):

            def changed(
                evidence: Path, *, index: int = index, fields: dict[str, object] = fields
            ) -> list[dict[str, object]]:
                # Leave saved diagnostics healthy. The executing command must reject
                # these bad live facts without relying on a later file reread.
                windows = [dict(window) for window in benchmark(evidence)]
                if "workload" in fields:
                    windows[index]["workload"] = {
                        **object_record(windows[index]["workload"]),
                        **object_record(fields["workload"]),
                    }
                else:
                    windows[index].update(fields)
                return windows

            with (
                self.subTest(index=index, fields=fields),
                patch("kuna_tooling.benchmark.campaign.benchmark", side_effect=changed),
                self.assertRaisesRegex(ValueError, error),
            ):
                self.run_command(str(case))
            self.assertFalse((self.root / str(case) / "benchmark-completed.json").exists())
            self.assertTrue(
                (self.root / str(case) / "bench-repeat-0/bench-capture-False.json").exists()
            )
        self.assertEqual(
            self.daemon.return_value.start.call_count, self.daemon.return_value.stop.call_count
        )

    def _collapsed_hot_set(self, method: str) -> WorkloadResult:
        timed_path: str | None = None
        requests: list[tuple[str, str]] = []
        payload_digests: dict[str, bytes] = {}

        def map_to_first_path(
            execute: Callable[[str], object], batch_paths: Iterable[str]
        ) -> Iterator[object]:
            nonlocal timed_path
            for path in batch_paths:
                if timed_path is None:
                    timed_path = path
                yield execute(timed_path)

        def receive(_port: int, method: str, path: str, body: bytes | None) -> ResponseObservation:
            requests.append((method, path))
            if method == "GET":
                return ResponseObservation(200, 65536, payload_digests[path])
            assert body is not None
            payload_digests[path] = hashlib.sha256(body).digest()
            return ResponseObservation(201, 0, hashlib.sha256(b"").digest())

        with (
            patch(
                "kuna_tooling.benchmark.workload.concurrent.futures.ThreadPoolExecutor"
            ) as executor,
            patch("kuna_tooling.benchmark.workload.request", side_effect=receive),
            patch("kuna_tooling.benchmark.workload.process_usage", return_value={"cpu_seconds": 0}),
        ):
            executor.return_value.__enter__.return_value.map.side_effect = map_to_first_path
            result = workload(0, 0, 65536, 8, 128, method, key_count=16)

        self.assertEqual(result["successful"], 128)
        timed_requests = [path for verb, path in requests if verb == method]
        self.assertEqual(len(timed_requests), 128)
        self.assertEqual(len(set(timed_requests)), 1)
        self.assertEqual(len(payload_digests), 16 if method == "GET" else 1)
        return result

    def test_successful_one_path_hot_set_prevents_completion(self) -> None:
        for window_index, method in ((12, "PUT"), (13, "GET")):

            def run_with_collapsed_hot_set(
                evidence: Path, *, window_index: int = window_index, method: str = method
            ) -> list[Mapping[str, object]]:
                windows: list[Mapping[str, object]] = list(benchmark(evidence))
                windows[window_index] = self._collapsed_hot_set(method)
                return windows

            with (
                self.subTest(method=method),
                patch(
                    "kuna_tooling.benchmark.campaign.benchmark",
                    side_effect=run_with_collapsed_hot_set,
                ),
            ):
                with self.assertRaisesRegex(ValueError, "cardinality/size/reuse"):
                    self.run_command(method)
                self.assertFalse((self.root / method / "benchmark-completed.json").exists())

    def test_empty_missing_windows_and_missing_repetitions_prevent_completion(self) -> None:
        for count in (0, 16):

            def incomplete(evidence: Path, *, count: int = count) -> Sequence[Mapping[str, object]]:
                return benchmark(evidence)[:count]

            with (
                self.subTest(count=count),
                patch("kuna_tooling.benchmark.campaign.benchmark", side_effect=incomplete),
                self.assertRaisesRegex(ValueError, "incomplete benchmark windows"),
            ):
                self.run_command(str(count))
            self.assertFalse((self.root / str(count) / "benchmark-completed.json").exists())

        with (
            patch.dict(os.environ, {"KUNA_BENCH_REPETITIONS": "3"}),
            patch("kuna_tooling.benchmark.campaign.range", return_value=range(1), create=True),
            self.assertRaisesRegex(ValueError, "repetition count differs"),
        ):
            self.run_command("missing-repeat")
        self.assertFalse((self.root / "missing-repeat/benchmark-completed.json").exists())

    def test_invalid_overrides_and_failed_retirement_cannot_complete(self) -> None:
        for value in ("0", "6", "invalid"):
            with (
                self.subTest(value=value),
                patch.dict(os.environ, {"KUNA_BENCH_REPETITIONS": value}),
                self.assertRaises(ValueError),
            ):
                self.run_command(value)
            self.assertFalse((self.root / value / "benchmark-completed.json").exists())
        self.daemon.return_value.start.assert_not_called()
        self.daemon.return_value.stop.side_effect = RuntimeError("retirement failed")
        with self.assertRaisesRegex(RuntimeError, "retirement failed"):
            self.run_command("retirement")
        self.assertFalse((self.root / "retirement/benchmark-completed.json").exists())


class InspectionValidationTests(unittest.TestCase):
    def test_allocation_capture_preserves_the_full_serialized_record(self) -> None:
        observation = {
            "application_allocations": 2,
            "application_allocated_bytes": 128,
            "core": {"entries": [None]},
        }
        connection = Mock()
        response = connection.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps(observation).encode()
        with patch(
            "kuna_tooling.benchmark.campaign.http.client.HTTPConnection", return_value=connection
        ):
            self.assertEqual(capture(0), observation)
        connection.close.assert_called_once()

    def test_invalid_allocation_capture_closes_the_connection(self) -> None:
        invalid_observations: tuple[object, ...] = (
            [],
            {},
            {"application_allocations": True, "application_allocated_bytes": 128},
            {"application_allocations": 2, "application_allocated_bytes": "128"},
        )
        for observation in invalid_observations:
            with self.subTest(observation=observation):
                connection = Mock()
                response = connection.getresponse.return_value
                response.status = 200
                response.read.return_value = json.dumps(observation).encode()
                with patch(
                    "kuna_tooling.benchmark.campaign.http.client.HTTPConnection",
                    return_value=connection,
                ):
                    with self.assertRaisesRegex(RuntimeError, "invalid allocation counters"):
                        capture(0)
                connection.close.assert_called_once()


class ResponsePolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.expected = ExpectedValue(
            3, bytes.fromhex("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
        )

    def test_method_status_and_rejection_inventory(self) -> None:
        empty_digest = hashlib.sha256(b"").digest()
        for method, status, body_bytes, digest, outcome in [
            ("GET", 200, 3, self.expected.body_sha256, "success"),
            ("PUT", 201, 0, empty_digest, "success"),
            ("GET", 404, 0, empty_digest, "miss"),
            ("PUT", 404, 0, empty_digest, "error"),
            ("GET", 500, 0, empty_digest, "error"),
            ("PUT", 409, 0, empty_digest, "rejection"),
            ("PUT", 413, 0, empty_digest, "rejection"),
            ("GET", 503, 0, empty_digest, "rejection"),
            ("PUT", 507, 0, empty_digest, "error"),
            ("PUT", 507, 16, hashlib.sha256(b"upload rejected\n").digest(), "rejection"),
            ("PUT", 507, 19, hashlib.sha256(b"publication failed\n").digest(), "error"),
        ]:
            with self.subTest(method=method, status=status, digest=digest):
                response = ResponseObservation(status, body_bytes, digest)
                self.assertEqual(response_outcome(method, response, self.expected), outcome)

    def test_get_requires_exact_length_and_value(self) -> None:
        for body_bytes in range(7):
            response = ResponseObservation(200, body_bytes, self.expected.body_sha256)
            with self.subTest(body_bytes=body_bytes):
                if body_bytes == 3:
                    self.assertEqual(response_outcome("GET", response, self.expected), "success")
                else:
                    with self.assertRaisesRegex(RuntimeError, "download length mismatch"):
                        response_outcome("GET", response, self.expected)
        mismatched_value_response = ResponseObservation(200, 3, hashlib.sha256(b"abd").digest())
        with self.assertRaisesRegex(RuntimeError, "download value mismatch"):
            response_outcome("GET", mismatched_value_response, self.expected)

    def test_expected_bytes_do_not_excuse_a_truncated_http_response(self) -> None:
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

        status, response_body_bytes, response_body_digest = request_connection(
            connection, "GET", "/value", None
        )

        self.assertEqual((status, response_body_bytes), (200, 3))
        self.assertEqual(
            response_body_digest.hex(),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
        )
        connection.close.assert_called_once()

    def test_unexpected_success_statuses_are_not_admissions(self) -> None:
        for method, status in [
            ("GET", 201),
            ("GET", 204),
            ("GET", 206),
            ("PUT", 200),
            ("PUT", 204),
        ]:
            with self.subTest(method=method, status=status):
                response = ResponseObservation(status, 3, self.expected.body_sha256)
                with self.assertRaisesRegex(RuntimeError, "admission profile"):
                    response_outcome(method, response, self.expected)


class BenchmarkObserverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.values: dict[str, bytes] = {}
        self.connections: list[Mock] = []
        self.requests: list[tuple[str, str]] = []
        self.get_status = 200
        self.put_status = 201
        self.get_body: Callable[[str, bytes], bytes] = lambda _path, body: body

        cleanup = ExitStack()
        self.addCleanup(cleanup.close)
        cleanup.enter_context(
            patch(
                "kuna_tooling.benchmark.workload.http.client.HTTPConnection",
                side_effect=self.make_connection,
            )
        )
        cleanup.enter_context(
            patch(
                "kuna_tooling.benchmark.workload.process_usage",
                return_value={"cpu_seconds": 0.0, "reaped_children_cpu_seconds": 0.0},
            )
        )
        clock = itertools.count()
        cleanup.enter_context(
            patch("kuna_tooling.benchmark.workload.time.monotonic", side_effect=lambda: next(clock))
        )

    def make_connection(self, *_args: object, **_options: object) -> Mock:
        connection = Mock()
        request_arguments: tuple[str, str, bytes | None] | None = None

        def send(
            method: str, path: str, body: bytes | None, _headers: dict[str, str] | None = None
        ) -> None:
            nonlocal request_arguments
            self.requests.append((method, path))
            request_arguments = method, path, body

        def receive() -> Mock:
            assert request_arguments is not None
            method, path, body = request_arguments
            if method == "PUT":
                status, payload = self.put_status, b""
                if status == 201:
                    assert body is not None
                    self.values[path] = body
            elif path == "/_inspect":
                status, payload = 200, b"{}"
            else:
                status = self.get_status
                payload = self.get_body(path, self.values[path])

            response = Mock(status=status, length=0)
            response.read.side_effect = io.BytesIO(payload).read
            return response

        connection.request.side_effect = send
        connection.getresponse.side_effect = receive
        self.connections.append(connection)
        return connection

    def run_workload(
        self, method: str, *, pressure: bool = False, include_inspection: bool = False
    ) -> WorkloadResult:
        return workload(
            port=0,
            pid=0,
            size_bytes=64,
            concurrency=1,
            operation_count=2,
            method=method,
            pressure=pressure,
            include_inspection=include_inspection,
        )

    def test_invalid_workload_inputs_do_not_issue_requests(self) -> None:
        invalid_cases: list[tuple[str, int, int, int | None, type[Exception]]] = [
            ("POST", 2, 1, None, KeyError),
            ("PUT", 0, 1, None, ValueError),
            ("PUT", 2, 1, 3, ValueError),
            ("PUT", 2, 0, None, ValueError),
        ]
        for method, operation_count, concurrency, key_count, expected_error in invalid_cases:
            with (
                self.subTest(
                    method=method,
                    operations=operation_count,
                    concurrency=concurrency,
                    keys=key_count,
                ),
                self.assertRaises(expected_error),
            ):
                workload(0, 0, 64, concurrency, operation_count, method, key_count=key_count)
        self.assertEqual(self.connections, [])

    def test_healthy_downloads_use_distinct_expected_values(self) -> None:
        result = self.run_workload("GET")
        self.assertEqual(result["statuses"], {"200": 2})
        self.assertEqual(len(set(self.values.values())), 2)
        self.assertTrue(all(len(body) == 64 for body in self.values.values()))
        self.assertGreater(result["successful_mib_per_second"], 0)
        for connection in self.connections:
            connection.close.assert_called_once()

    def test_another_keys_value_is_not_a_success(self) -> None:
        def wrong_key(path: str, _body: bytes) -> bytes:
            return next(body for key, body in self.values.items() if key != path)

        self.get_body = wrong_key
        with self.assertRaisesRegex(RuntimeError, "download value mismatch"):
            self.run_workload("GET")

    def test_preparation_rejects_unsuccessful_put(self) -> None:
        self.put_status = 204
        with self.assertRaisesRegex(RuntimeError, "preparation failed"):
            self.run_workload("GET")

    def test_pressure_failures_do_not_count_as_successful_throughput(self) -> None:
        for status in (503, 507):
            with self.subTest(status=status):
                self.put_status = status
                result = self.run_workload("PUT", pressure=True)
                self.assertEqual(result["statuses"], {str(status): 2})
                self.assertEqual(result["successful_mib_per_second"], 0)
                self.assertEqual(result["successful"], 0)
                self.assertEqual(result["latency_ms"]["success"]["count"], 0)
                self.assertIsNone(result["latency_ms"]["success"]["p99"])

    def test_errors_misses_and_timeouts_have_separate_latency(self) -> None:
        self.put_status = 500
        result = self.run_workload("PUT", pressure=True)
        self.assertEqual(result["latency_ms"]["error"]["count"], 2)
        self.assertEqual(result["admitted"], {"confirmed": 0, "unknown": 2})

        self.put_status = 201
        self.get_status = 404
        result = self.run_workload("GET")
        self.assertEqual(result["latency_ms"]["miss"]["count"], 2)

        with patch("kuna_tooling.benchmark.workload.request", side_effect=TimeoutError):
            result = self.run_workload("PUT")
        self.assertEqual(result["latency_ms"]["timeout"]["count"], 2)
        self.assertEqual(result["successful_mib_per_second"], 0)

    def test_rejection_is_not_recorded_as_an_admission(self) -> None:
        self.put_status = 503
        result = self.run_workload("PUT", pressure=True)
        self.assertEqual(result["admitted"], {"confirmed": 0, "unknown": 0})
        self.assertEqual(result["latency_ms"]["rejection"]["count"], 2)

    def test_reuse_reports_independent_cardinality_and_payload_cost(self) -> None:
        for method in ("GET", "PUT"):
            with self.subTest(method=method):
                self.requests.clear()
                self.values.clear()

                result = workload(0, 0, 64, 1, 6, method, key_count=2)

                self.assertEqual(result["offered"], 6)
                self.assertEqual(result["successful"], 6)
                self.assertEqual(result["admitted"], {"confirmed": 6, "unknown": 0})
                self.assertEqual(result["workload"]["unique_keys"], 2)
                self.assertEqual(result["workload"]["reused_operations"], 4)
                self.assertEqual(result["workload"]["retained_payload_bytes"], 128)
                self.assertEqual(len(self.values), 2)

                preparation_count = 2 if method == "GET" else 0
                if method == "GET":
                    self.assertCountEqual(
                        self.requests[:2], [("PUT", path) for path in self.values]
                    )
                self.assertEqual(
                    Counter(self.requests[preparation_count:]),
                    {(method, path): 3 for path in self.values},
                )

    def test_pressure_inspection_follows_every_put_attempt_only_when_enabled(self) -> None:
        for status in (201, 503):
            with self.subTest(status=status):
                self.put_status = status
                self.requests.clear()
                without_inspection = self.run_workload("PUT", pressure=True)
                puts = self.requests.copy()
                self.assertEqual(
                    without_inspection["inspection_count"], puts.count(("GET", "/_inspect"))
                )
                self.assertIsNone(without_inspection["inspection_p99_ms"])
                self.assertEqual(without_inspection["statuses"], {str(status): 2})
                self.assertEqual([method for method, _ in puts], ["PUT", "PUT"])

                self.requests.clear()
                with_inspection = self.run_workload("PUT", pressure=True, include_inspection=True)
                self.assertEqual(
                    with_inspection["inspection_count"], self.requests.count(("GET", "/_inspect"))
                )
                self.assertIsNotNone(with_inspection["inspection_p99_ms"])
                self.assertEqual(
                    with_inspection["workload"]["unique_keys"], len({path for _, path in puts})
                )
                self.assertEqual(with_inspection["statuses"], {str(status): 2})
                self.assertEqual(
                    self.requests, [puts[0], ("GET", "/_inspect"), puts[1], ("GET", "/_inspect")]
                )


if __name__ == "__main__":
    unittest.main()
