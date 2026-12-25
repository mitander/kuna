"""Test the benchmark's measurements and checks without opening sockets or reading /proc."""

import hashlib
import http.client
import io
import itertools
import json
import os
import tempfile
import unittest
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

from kuna_tooling.benchmark import campaign
from kuna_tooling.benchmark.campaign import AllocationCapture
from kuna_tooling.benchmark.evidence import verify_benchmark
from kuna_tooling.benchmark.workload import (
    ExpectedValue,
    WorkloadResult,
    response_outcome,
    workload,
)
from kuna_tooling.evidence_json import object_record
from kuna_tooling.http_wire import ResponseObservation, request_connection

from offline.import_isolation import assert_import_isolated


class BenchmarkScheduleTests(unittest.TestCase):
    def test_campaign_import_does_not_load_client_or_capacity_scenarios(self) -> None:
        assert_import_isolated(
            "import kuna_tooling.benchmark.campaign",
            forbidden={
                "kuna_tooling.client",
                "kuna_tooling.trace_proxy",
                "kuna_tooling.benchmark.capacity.trial",
            },
        )

    def test_allocation_budget_allows_only_bounded_cached_worker_contexts(self) -> None:
        initial: AllocationCapture = {
            "application_allocations": 100,
            "application_allocated_bytes": 1000,
        }
        for calls, size, allowed in (
            (0, 0, True),
            (3, 192, True),
            (4, 256, True),
            (5, 256, False),
            (4, 257, False),
            (-1, 0, False),
            (0, -1, False),
        ):
            final: AllocationCapture = {
                "application_allocations": initial["application_allocations"] + calls,
                "application_allocated_bytes": initial["application_allocated_bytes"] + size,
            }
            with self.subTest(calls=calls, size=size):
                if allowed:
                    campaign.require_bounded_allocations(initial, final)
                else:
                    with self.assertRaisesRegex(
                        RuntimeError, "allocator delta outside bounded runtime budget"
                    ):
                        campaign.require_bounded_allocations(initial, final)


def _observed_window(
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
            "repeated_put_attempts": operation_count - unique_key_count if method == "PUT" else 0,
            "page_advice_files": 1 if cold_pages_root is not None else 0,
        },
    }


class BenchmarkCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        cleanup = ExitStack()
        self.addCleanup(cleanup.close)
        self.root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        cleanup.enter_context(
            patch.dict(os.environ, {"KUNA_BENCH_REPETITIONS": "1", "KUNA_BENCH_STANDALONE": "0"})
        )
        self.daemon = cleanup.enter_context(patch("kuna_tooling.server.Daemon"))
        self.capture = cleanup.enter_context(
            patch.object(
                campaign,
                "capture",
                return_value={"application_allocations": 0, "application_allocated_bytes": 0},
            )
        )
        self.workloads = cleanup.enter_context(
            patch.object(campaign, "workload", side_effect=_observed_window)
        )
        cleanup.enter_context(patch.object(campaign, "measurement_identity", return_value={}))

    def run_command(self, name: str = "run") -> Path:
        evidence = self.root / name
        with patch.dict(os.environ, {"KUNA_ARTIFACT_DIR": str(evidence)}):
            campaign.main()
        return evidence

    def test_allocation_failure_retains_captures_and_retires_the_daemon(self) -> None:
        initial: AllocationCapture = {
            "application_allocations": 100,
            "application_allocated_bytes": 1000,
        }
        final: AllocationCapture = {
            "application_allocations": 105,
            "application_allocated_bytes": 1256,
        }

        self.capture.side_effect = [initial, final]
        with self.assertRaisesRegex(RuntimeError, "allocator delta outside bounded runtime budget"):
            campaign.benchmark(self.root)

        # All 15 non-pressure windows share one daemon and one total allocation budget.
        self.assertEqual(self.workloads.call_count, 15)
        self.daemon.return_value.stop.assert_called_once()
        self.assertEqual(
            json.loads((self.root / "bench-initial-capture-False.json").read_text()), initial
        )
        self.assertEqual(json.loads((self.root / "bench-capture-False.json").read_text()), final)
        self.assertFalse((self.root / "benchmark.json").exists())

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
            patch.object(campaign, "verify_benchmark", accept),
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
        def identity(_evidence: Path, configuration: object) -> dict[str, object]:
            return {"configuration": configuration}

        def extension(evidence: Path, **_options: bool) -> None:
            self.assertEqual(self.daemon.return_value.stop.call_count, 3)
            self.assertFalse((evidence / "benchmark-completed.json").exists())

        for mode, options in (("capacity", {}), ("capacity-diagnostic", {"diagnose_puts": True})):
            with (
                self.subTest(mode=mode),
                patch.dict(os.environ, KUNA_BENCH_STANDALONE=mode),
                patch.object(campaign, "measurement_identity", identity),
                patch(
                    "kuna_tooling.benchmark.capacity.trial.capacity", side_effect=extension
                ) as capacity,
            ):
                self.daemon.reset_mock()
                evidence = self.run_command(mode)
                capacity.assert_called_once_with(evidence.resolve(), **options)
                saved = json.loads((evidence / "benchmark-identity.json").read_bytes())
                self.assertEqual(saved["configuration"]["standalone"], mode)
                self.assertTrue((evidence / "benchmark-completed.json").exists())

    def test_failed_capacity_window_prevents_benchmark_completion(self) -> None:
        for mode, error in (
            ("capacity", ValueError("missed offer")),
            ("capacity-diagnostic", ValueError("incomplete nginx PUT diagnostics")),
            ("capacity-diagnostic", RuntimeError("primary failure")),
            ("capacity-diagnostic", OSError("unconfirmed exit")),
        ):
            with (
                self.subTest(mode=mode, error=error),
                patch.dict(os.environ, KUNA_BENCH_STANDALONE=mode),
                patch("kuna_tooling.benchmark.capacity.trial.capacity", side_effect=error),
            ):
                name = f"{mode}-{type(error).__name__}"
                with self.assertRaisesRegex(type(error), str(error)):
                    self.run_command(name)
                self.assertFalse((self.root / name / "benchmark-completed.json").exists())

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

    def test_healthy_diagnostics_do_not_excuse_a_missing_live_inspection(self) -> None:
        repetition = self.root / "run/bench-repeat-0"
        repetition.mkdir(parents=True)
        windows = campaign.benchmark(repetition)
        windows[-1]["inspection_count"] = 383
        with (
            patch.object(campaign, "benchmark", return_value=windows),
            self.assertRaisesRegex(ValueError, "inspection-on count"),
        ):
            self.run_command()
        saved = json.loads((repetition / "benchmark.json").read_text())
        self.assertEqual(saved[-1]["inspection_count"], 384)
        self.assertFalse((self.root / "run/benchmark-completed.json").exists())

    def test_missing_repetitions_prevent_completion(self) -> None:
        with (
            patch.dict(os.environ, {"KUNA_BENCH_REPETITIONS": "3"}),
            patch.object(campaign, "range", return_value=range(1), create=True),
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
        with (
            redirect_stderr(io.StringIO()) as errors,
            self.assertRaisesRegex(RuntimeError, "retirement failed"),
        ):
            self.run_command("retirement")
        self.assertIn(str(self.daemon.call_args.args[0]), errors.getvalue())

        # No process was started by this stand-in. Remove the deliberately retained empty store.
        self.daemon.call_args.args[0].rmdir()
        self.assertFalse((self.root / "retirement/benchmark-completed.json").exists())


class BenchmarkWindowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.controls = {
            "repetitions": 1,
            "response_hashing": True,
            "transfer_quota_bytes": 1073741824,
            "pressure_quota_bytes": 16777216,
        }
        transfers = [
            _observed_window(0, 0, size, concurrency, operations, method)
            for size, operations in ((4096, 64), (1048576, 32), (8388608, 16))
            for concurrency in (1, 8)
            for method in ("PUT", "GET")
        ]
        self.hot = {
            method: _observed_window(0, 0, 65536, 8, 128, method, key_count=16)
            for method in ("PUT", "GET")
        }
        self.cold = _observed_window(0, 0, 1048576, 1, 16, "GET", cold_pages_root=Path())
        self.inspection = {
            enabled: {
                **_observed_window(
                    0, 0, 65536, 8, 384, "PUT", pressure=True, include_inspection=enabled
                ),
                "comparison": "inspection_pair",
                "initial_store": "empty",
            }
            for enabled in (False, True)
        }
        self.windows = [*transfers, *self.hot.values(), self.cold, *self.inspection.values()]
        verify_benchmark([self.windows], self.controls)

    def test_bad_observations_fail_acceptance(self) -> None:
        transfer = self.windows[0]
        transfer_workload = object_record(transfer["workload"])
        hot_put_workload = object_record(self.hot["PUT"]["workload"])
        self.assertEqual(hot_put_workload["repeated_put_attempts"], 112)
        cold = self.cold
        cold_workload = object_record(cold["workload"])
        inspection = self.inspection

        cases: tuple[tuple[dict[str, object], str, dict[str, object]], ...] = (
            (transfer, "outcome accounting", {"admitted": {"confirmed": 0, "unknown": 0}}),
            (transfer, "workload differs", {"operations": 0}),
            (transfer_workload, "cardinality/size/reuse", {"expected_digest_bytes": 0}),
            (hot_put_workload, "cardinality/size/reuse", {"repeated_put_attempts": 0}),
            (cold_workload, "cold-page advice", {"page_advice_files": 0}),
            (cold_workload, "invalid observation count", {"page_advice_files": True}),
            (cold, "invalid observation count", {"concurrency": True}),
            (inspection[True], "workload differs", {"inspection": 1}),
            (inspection[False], "matched inspection pair", {"comparison": "pressure"}),
            (inspection[True], "matched inspection pair", {"initial_store": "retained"}),
            (
                inspection[True],
                "inspection-on count",
                {"inspection_count": 383, "inspection_p99_ms": 1.0},
            ),
            (
                inspection[True],
                "inspection-on count",
                {"inspection_count": 0, "inspection_p99_ms": None},
            ),
            (
                inspection[False],
                "inspection-off count",
                {"inspection_count": 1, "inspection_p99_ms": 1.0},
            ),
        )
        for target, error, fields in cases:
            with (
                self.subTest(fields=fields),
                patch.dict(target, fields),
                self.assertRaisesRegex(ValueError, error),
            ):
                verify_benchmark([self.windows], self.controls)

    def test_hot_set_requires_reuse_of_sixteen_distinct_paths(self) -> None:
        for method, window in self.hot.items():
            unique_only = _observed_window(0, 0, 65536, 8, 128, method, key_count=128)
            for keys, observation in ((128, unique_only), (1, self._collapsed_hot_set(method))):
                with (
                    self.subTest(method=method, keys=keys),
                    patch.dict(window, observation),
                    self.assertRaisesRegex(ValueError, "cardinality/size/reuse"),
                ):
                    verify_benchmark([self.windows], self.controls)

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
            patch.object(ThreadPoolExecutor, "map", side_effect=map_to_first_path),
            patch("kuna_tooling.benchmark.workload.request", receive),
            patch("kuna_tooling.benchmark.workload.process_usage", return_value={"cpu_seconds": 0}),
        ):
            result = workload(0, 0, 65536, 8, 128, method, key_count=16)

        self.assertEqual(result["successful"], 128)
        timed_requests = [path for verb, path in requests if verb == method]
        self.assertEqual(len(timed_requests), 128)
        self.assertEqual(len(set(timed_requests)), 1)
        self.assertEqual(len(payload_digests), 16 if method == "GET" else 1)
        return result

    def test_incomplete_or_reordered_windows_fail_acceptance(self) -> None:
        with self.assertRaisesRegex(ValueError, "incomplete benchmark windows"):
            verify_benchmark([self.windows[:-1]], self.controls)
        with self.assertRaisesRegex(ValueError, "workload differs"):
            verify_benchmark([list(reversed(self.windows))], self.controls)


class InspectionValidationTests(unittest.TestCase):
    def test_capture_preserves_valid_records_and_always_closes_the_connection(self) -> None:
        valid = {
            "application_allocations": 2,
            "application_allocated_bytes": 128,
            "core": {"entries": [None]},
        }
        observations: tuple[object, ...] = (
            valid,
            [],
            {},
            {"application_allocations": True, "application_allocated_bytes": 128},
            {"application_allocations": 2, "application_allocated_bytes": "128"},
        )
        for observation in observations:
            with (
                self.subTest(observation=observation),
                patch.object(http.client, "HTTPConnection") as connect,
            ):
                connection = connect.return_value
                response = connection.getresponse.return_value
                response.status = 200
                response.read.return_value = json.dumps(observation).encode()

                if observation is valid:
                    self.assertEqual(campaign.capture(0), valid)
                else:
                    with self.assertRaisesRegex(RuntimeError, "invalid allocation counters"):
                        campaign.capture(0)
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
        cleanup.enter_context(patch.object(http.client, "HTTPConnection", self.make_connection))
        cleanup.enter_context(
            patch(
                "kuna_tooling.benchmark.workload.process_usage",
                return_value={"cpu_seconds": 0.0, "reaped_children_cpu_seconds": 0.0},
            )
        )
        clock = itertools.count()
        cleanup.enter_context(
            patch("kuna_tooling.benchmark.workload.time.monotonic", lambda: next(clock))
        )

    def make_connection(self, *_args: object, **_options: object) -> Mock:
        connection = Mock()

        def send(method: str, path: str, body: bytes | None, _headers: dict[str, str]) -> None:
            self.requests.append((method, path))
            if method == "PUT":
                status, payload = self.put_status, b""
                if status == 201:
                    assert body is not None
                    self.values[path] = body
            elif path == "/_inspect":
                status, payload = 200, b"{}"
            else:
                status, payload = self.get_status, self.get_body(path, self.values[path])

            response = connection.getresponse.return_value
            response.status, response.length = status, 0
            response.read.side_effect = io.BytesIO(payload).read

        connection.request.side_effect = send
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
        for status, outcome, unknown in (
            (503, "rejection", 0),
            (507, "error", 2),
            (500, "error", 2),
        ):
            with self.subTest(status=status):
                self.put_status = status
                result = self.run_workload("PUT", pressure=True)
                self.assertEqual(result["statuses"], {str(status): 2})
                self.assertEqual(result["successful_mib_per_second"], 0)
                self.assertEqual(result["successful"], 0)
                self.assertEqual(result["admitted"], {"confirmed": 0, "unknown": unknown})
                self.assertEqual(result["latency_ms"][outcome]["count"], 2)
                self.assertEqual(result["latency_ms"]["success"]["count"], 0)
                self.assertIsNone(result["latency_ms"]["success"]["p99"])

    def test_misses_and_timeouts_have_separate_latency(self) -> None:
        self.get_status = 404
        result = self.run_workload("GET")
        self.assertEqual(result["latency_ms"]["miss"]["count"], 2)

        with patch("kuna_tooling.benchmark.workload.request", side_effect=TimeoutError):
            result = self.run_workload("PUT")
        self.assertEqual(result["latency_ms"]["timeout"]["count"], 2)
        self.assertEqual(result["successful_mib_per_second"], 0)

    def test_reuse_reports_independent_cardinality_and_payload_cost(self) -> None:
        for method, first_put_keys, repeated_puts in (("GET", 0, 0), ("PUT", 2, 4)):
            with self.subTest(method=method):
                self.requests.clear()
                self.values.clear()

                result = workload(0, 0, 64, 1, 6, method, key_count=2)

                self.assertEqual(result["offered"], 6)
                self.assertEqual(result["successful"], 6)
                self.assertEqual(result["admitted"], {"confirmed": 6, "unknown": 0})
                self.assertEqual(result["workload"]["unique_keys"], 2)
                self.assertEqual(result["workload"]["reused_operations"], 4)
                self.assertEqual(result["workload"]["first_offered_put_keys"], first_put_keys)
                self.assertEqual(result["workload"]["repeated_put_attempts"], repeated_puts)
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
                expected: list[tuple[str, str]] = []
                for put in puts:
                    expected.extend((put, ("GET", "/_inspect")))
                self.assertEqual(self.requests, expected)


if __name__ == "__main__":
    unittest.main()
