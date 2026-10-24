"""Test the benchmark's measurements and checks without opening sockets or reading /proc."""

import hashlib
import io
import itertools
import json
import subprocess
import tempfile
import unittest
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, call, patch

from kuna_tooling.benchmark import (
    ExpectedValue,
    ResponseObservation,
    WorkloadResult,
    benchmark,
    capture,
    request,
    response_outcome,
    workload,
)
from kuna_tooling.client import ClientSuite, process_usage
from kuna_tooling.client_history import (
    StoreSnapshot,
    build_history,
    history_observation,
    observed_workload,
    require_output,
    store_snapshot,
)
from kuna_tooling.client_records import BinaryOutput, StatisticsSnapshot
from kuna_tooling.comparison import (
    Baseline,
    ComparisonSuite,
    churn_window,
    file_store,
    redis_config_path,
    require_trace_values,
)
from kuna_tooling.server import Daemon
from kuna_tooling.trace_proxy import TraceEvent


class OutputWithHitCount(BinaryOutput):
    cache_hits: int


class BenchmarkScheduleTests(unittest.TestCase):
    def test_schedule_retains_observations_under_the_existing_filename(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            evidence = Path(directory)
            allocation_capture = {"application_allocations": 0, "application_allocated_bytes": 0}

            def observed(
                port: int,
                pid: int,
                size_bytes: int,
                concurrency: int,
                operations: int,
                method: str,
                **options: object,
            ) -> dict[str, int]:
                return {"successful": operations}

            with (
                patch("kuna_tooling.benchmark.Daemon") as daemon,
                patch("kuna_tooling.benchmark.capture", return_value=allocation_capture),
                patch("kuna_tooling.benchmark.workload", side_effect=observed),
            ):
                benchmark(evidence)

            workload_records = json.loads((evidence / "benchmark.json").read_text())

            self.assertEqual(len(workload_records), 18)
            self.assertEqual(daemon.return_value.start.call_count, 4)
            self.assertEqual(daemon.return_value.stop.call_count, 4)
            self.assertEqual(workload_records[-1]["comparison"], "inspection_pair")
            self.assertTrue((evidence / "inspection-True-capture.json").exists())


class DaemonLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.process = Mock()
        self.process.poll.return_value = None
        self.log = io.BytesIO(b"startup failed\n")
        self.addCleanup(self.log.close)

        cleanup = ExitStack()
        self.addCleanup(cleanup.close)
        cleanup.enter_context(patch("kuna_tooling.server.unused_port", return_value=12345))
        cleanup.enter_context(
            patch("kuna_tooling.server.binary_path", return_value=Path("/fixture/kuna"))
        )
        cleanup.enter_context(
            patch("kuna_tooling.server.tempfile.TemporaryFile", return_value=self.log)
        )
        self.spawn = cleanup.enter_context(
            patch("kuna_tooling.server.subprocess.Popen", return_value=self.process)
        )
        self.sleep = cleanup.enter_context(patch("kuna_tooling.server.time.sleep"))

        self.daemon = Daemon(Path("unused"), startup_attempts=2)
        self.addCleanup(self.daemon.stop, crash=True)

    def test_readiness_poll_budget_is_observer_only(self) -> None:
        self.assertEqual(Daemon(Path("unused")).startup_attempts, 100)
        self.daemon.request = Mock(side_effect=ConnectionRefusedError)

        with self.assertRaisesRegex(RuntimeError, "Kuna did not listen"):
            self.daemon.start()

        self.assertEqual(self.daemon.request.call_count, 2)
        self.assertEqual(self.sleep.call_count, 2)
        self.spawn.assert_called_once_with(
            ["/fixture/kuna", "unused", "12345", "1073741824"],
            stdout=self.log,
            stderr=subprocess.STDOUT,
        )
        self.assertIs(self.daemon.process, self.process)
        self.assertIs(self.daemon.log, self.log)
        self.assertFalse(self.log.closed)

        self.daemon.stop(crash=True)

        self.process.kill.assert_called_once()
        self.process.wait.assert_called_once_with(timeout=10)
        self.assertTrue(self.log.closed)
        self.assertIsNone(self.daemon.process)
        self.assertIsNone(self.daemon.log)

    def test_startup_exit_keeps_diagnostics_until_caller_cleanup(self) -> None:
        self.process.poll.return_value = 17
        self.daemon.request = Mock()

        with self.assertRaisesRegex(RuntimeError, "startup failed"):
            self.daemon.start()

        self.daemon.request.assert_not_called()
        self.assertIs(self.daemon.process, self.process)
        self.assertIs(self.daemon.log, self.log)
        self.assertFalse(self.log.closed)

    def test_spawn_failure_keeps_log_until_caller_cleanup(self) -> None:
        self.spawn.side_effect = OSError("spawn failed")

        with self.assertRaisesRegex(OSError, "spawn failed"):
            self.daemon.start()

        self.assertIsNone(self.daemon.process)
        self.assertIs(self.daemon.log, self.log)
        self.assertFalse(self.log.closed)

        self.daemon.stop()

        self.assertTrue(self.log.closed)
        self.assertIsNone(self.daemon.log)

    def test_stop_reaps_before_releasing_process_and_log(self) -> None:
        self.daemon.process = self.process
        self.daemon.log = self.log

        def reap(*, timeout: int) -> int:
            self.assertEqual(timeout, 10)
            self.assertIs(self.daemon.process, self.process)
            self.assertIs(self.daemon.log, self.log)
            self.assertFalse(self.log.closed)
            return 0

        self.process.wait.side_effect = reap

        self.daemon.stop()

        self.assertEqual(self.process.method_calls, [call.terminate(), call.wait(timeout=10)])
        self.assertTrue(self.log.closed)
        self.assertIsNone(self.daemon.process)
        self.assertIsNone(self.daemon.log)

    def test_failed_reap_keeps_resources_for_explicit_retry(self) -> None:
        self.daemon.process = self.process
        self.daemon.log = self.log
        self.process.wait.side_effect = [subprocess.TimeoutExpired("kuna", 10), 0]

        with self.assertRaises(subprocess.TimeoutExpired):
            self.daemon.stop()

        self.assertIs(self.daemon.process, self.process)
        self.assertIs(self.daemon.log, self.log)
        self.assertFalse(self.log.closed)

        self.daemon.stop(crash=True)

        self.assertEqual(
            self.process.method_calls,
            [call.terminate(), call.wait(timeout=10), call.kill(), call.wait(timeout=10)],
        )
        self.assertTrue(self.log.closed)
        self.assertIsNone(self.daemon.process)
        self.assertIsNone(self.daemon.log)


class InspectionValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        unused_port_patch = patch("kuna_tooling.server.unused_port", return_value=0)
        unused_port_patch.start()
        self.addCleanup(unused_port_patch.stop)

    def test_core_snapshot_preserves_unconsumed_observations(self) -> None:
        core = {
            "reserved_bytes": 0,
            "stored_bytes": 51,
            "disk_bytes_max": 1024,
            "entries": [{"slot": 0}],
        }
        daemon = Daemon(Path("unused"))
        daemon.request = Mock(return_value=(200, json.dumps({"core": core}).encode()))

        self.assertEqual(daemon.snapshot(), core)

    def test_core_snapshot_rejects_invalid_byte_counters(self) -> None:
        core = {"reserved_bytes": 0, "stored_bytes": 51, "disk_bytes_max": 1024}
        invalid_cores: list[object] = [None, {}]
        invalid_values: tuple[object, ...] = (None, True, False, 1.5, "51", [], {})
        for field in core:
            invalid_cores.append({name: value for name, value in core.items() if name != field})
            for invalid_value in invalid_values:
                invalid_cores.append({**core, field: invalid_value})

        for invalid_core in invalid_cores:
            with self.subTest(core=invalid_core):
                daemon = Daemon(Path("unused"))
                daemon.request = Mock(
                    return_value=(200, json.dumps({"core": invalid_core}).encode())
                )
                with self.assertRaisesRegex(RuntimeError, "invalid byte counters"):
                    daemon.snapshot()

    def test_core_snapshot_rejects_missing_or_nonobject_inspection(self) -> None:
        inspections: tuple[object, ...] = (None, [], {}, {"other": {}})
        for inspection in inspections:
            with self.subTest(inspection=inspection):
                daemon = Daemon(Path("unused"))
                daemon.request = Mock(return_value=(200, json.dumps(inspection).encode()))

                with self.assertRaisesRegex(RuntimeError, "missing its core snapshot"):
                    daemon.snapshot()

    def test_core_snapshot_preserves_malformed_json_failure(self) -> None:
        daemon = Daemon(Path("unused"))
        daemon.request = Mock(return_value=(200, b'{"core":'))

        with self.assertRaises(json.JSONDecodeError):
            daemon.snapshot()

    def test_core_snapshot_rejects_http_failure_before_decoding(self) -> None:
        for status in (404, 503):
            with self.subTest(status=status):
                daemon = Daemon(Path("unused"))
                daemon.request = Mock(return_value=(status, b"not JSON"))

                with self.assertRaisesRegex(RuntimeError, f"inspection returned {status}"):
                    daemon.snapshot()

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
        with patch("kuna_tooling.benchmark.http.client.HTTPConnection", return_value=connection):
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
                    "kuna_tooling.benchmark.http.client.HTTPConnection", return_value=connection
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
        self.responses: list[Mock] = []
        self.get_status = 200
        self.put_status = 201
        self.get_body: Callable[[str, bytes], bytes] = lambda _path, body: body

        cleanup = ExitStack()
        self.addCleanup(cleanup.close)
        cleanup.enter_context(
            patch(
                "kuna_tooling.benchmark.http.client.HTTPConnection",
                side_effect=self.make_connection,
            )
        )
        cleanup.enter_context(
            patch(
                "kuna_tooling.benchmark.process_usage",
                return_value={"cpu_seconds": 0.0, "reaped_children_cpu_seconds": 0.0},
            )
        )
        clock = itertools.count()
        cleanup.enter_context(
            patch("kuna_tooling.benchmark.time.monotonic", side_effect=lambda: next(clock))
        )

    def make_connection(self, *_args: object, **_options: object) -> Mock:
        connection = Mock()
        request_arguments: tuple[str, str, bytes | None] | None = None

        def send(method: str, path: str, body: bytes | None, *, headers: dict[str, str]) -> None:
            nonlocal request_arguments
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

            response = Mock(status=status)
            response.read.side_effect = io.BytesIO(payload).read
            self.responses.append(response)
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

    def test_request_counts_and_hashes_streamed_bytes(self) -> None:
        self.values["/value"] = b"abc"

        status, response_body_bytes, response_body_digest = request(0, "GET", "/value", None)

        self.assertEqual((status, response_body_bytes), (200, 3))
        self.assertEqual(
            response_body_digest.hex(),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
        )
        self.assertTrue(
            all(call.args == (65536,) for call in self.responses[0].read.call_args_list)
        )
        self.connections[0].close.assert_called_once()

    def test_authenticated_requests_do_not_change_value_validation(self) -> None:
        self.values["/value"] = b"abc"
        headers = {"Authorization": "Basic ephemeral-test-credential"}

        request(0, "GET", "/value", None, headers=headers)

        self.connections[0].request.assert_called_once_with("GET", "/value", None, headers=headers)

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

        with patch("kuna_tooling.benchmark.request", side_effect=TimeoutError):
            result = self.run_workload("PUT")
        self.assertEqual(result["latency_ms"]["timeout"]["count"], 2)
        self.assertEqual(result["successful_mib_per_second"], 0)

    def test_rejection_is_not_recorded_as_an_admission(self) -> None:
        self.put_status = 503
        result = self.run_workload("PUT", pressure=True)
        self.assertEqual(result["admitted"], {"confirmed": 0, "unknown": 0})
        self.assertEqual(result["latency_ms"]["rejection"]["count"], 2)

    def test_reuse_reports_independent_cardinality_and_payload_cost(self) -> None:
        result = workload(0, 0, 64, 1, 6, "GET", key_count=2)
        self.assertEqual(result["offered"], 6)
        self.assertEqual(result["successful"], 6)
        self.assertEqual(result["admitted"], {"confirmed": 6, "unknown": 0})
        self.assertEqual(result["workload"]["unique_keys"], 2)
        self.assertEqual(result["workload"]["reused_operations"], 4)
        self.assertEqual(result["workload"]["retained_payload_bytes"], 128)
        self.assertEqual(len(self.values), 2)

    def test_direct_client_endpoint_bypasses_proxy(self) -> None:
        suite = ClientSuite.__new__(ClientSuite)
        suite.environment = {}
        suite.proxy = None
        suite.backend_port = 12345
        self.assertEqual(
            suite.cache_environment()["SCCACHE_WEBDAV_ENDPOINT"], "http://127.0.0.1:12345"
        )

    def test_direct_client_runs_build_checks_without_fault_schedule(self) -> None:
        suite = ClientSuite.__new__(ClientSuite)
        suite.mode = "direct"
        suite.evidence = Path("unused")
        suite.results = [{"binary_sha256": "independent-expected-binary"}]
        suite.start_backend = Mock()
        suite.stop_backend = Mock()
        suite.build = Mock()
        suite.capture = Mock()
        suite.probe = Mock(side_effect=AssertionError("direct mode must not run faults"))

        with patch("kuna_tooling.client.write_json") as write:
            suite.run()

        self.assertEqual(
            [call.args[0] for call in suite.build.call_args_list],
            ["uncached-clean", "populate", "warm", "crash-restart", "empty-restart"],
        )
        write.assert_called_once_with(
            Path("unused/client-completed.json"), {"completed": True, "mode": "direct"}
        )
        suite.probe.assert_not_called()

    def test_proc_usage_handles_process_names_and_child_cpu(self) -> None:
        process_stat_fields = ["0"] * 22
        process_stat_fields[11:15] = ["20", "30", "40", "60"]
        process_stat_line = "123 (name with spaces) " + " ".join(process_stat_fields)

        with (
            patch(
                "kuna_tooling.client.Path.read_text",
                side_effect=[process_stat_line, "VmRSS: 7 kB\nVmHWM: 9 kB\n"],
            ),
            patch("kuna_tooling.client.os.sysconf", return_value=100),
        ):
            usage = process_usage(123)

        self.assertEqual(usage["cpu_seconds"], 0.5)
        self.assertEqual(usage["reaped_children_cpu_seconds"], 1.0)
        assert "VmRSS_bytes" in usage and "VmHWM_bytes" in usage
        self.assertEqual(usage["VmRSS_bytes"], 7168)
        self.assertEqual(usage["VmHWM_bytes"], 9216)

    def test_inspection_uses_the_same_request_contract(self) -> None:
        result = self.run_workload("PUT", pressure=True, include_inspection=True)
        self.assertEqual(result["statuses"], {"201": 2})
        self.assertIsNotNone(result["inspection_p99_ms"])


class ComparisonObserverTests(unittest.TestCase):
    def test_redis_config_path_preserves_whitespace_quotes_and_unicode(self) -> None:
        for path, expected in (
            ("/cache with spaces", '"/cache with spaces"'),
            ('/cache "quoted"\\files', r'"/cache \x22quoted\x22\x5cfiles"'),
            ("/cache\n# literal\t\x01\x0c\x7f", r'"/cache\x0a# literal\x09\x01\x0c\x7f"'),
            ("/cache/å", '"/cache/å"'),
        ):
            with self.subTest(path=path):
                self.assertEqual(redis_config_path(Path(path)), expected)

    def test_baseline_shutdown_escalates_and_observes_reaping(self) -> None:
        for reap_fails in (False, True):
            with self.subTest(reap_fails=reap_fails):
                baseline = Baseline("dufs", Path("unused"), Path("unused"), Path("unused"), 0)
                process = Mock()
                process.wait.side_effect = [
                    subprocess.TimeoutExpired("owned baseline", 10),
                    subprocess.TimeoutExpired("owned baseline", 10) if reap_fails else 0,
                ]
                log = Mock()
                baseline.process = process
                baseline.log = log

                if reap_fails:
                    with self.assertRaises(subprocess.TimeoutExpired):
                        baseline.stop()
                    self.assertIs(baseline.process, process)
                else:
                    baseline.stop()
                    self.assertIsNone(baseline.process)

                self.assertEqual(
                    process.method_calls,
                    [call.terminate(), call.wait(timeout=10), call.kill(), call.wait(timeout=10)],
                )
                log.close.assert_called_once()
                self.assertIsNone(baseline.log)

    def test_trace_checks_complete_values_namespace_and_authentication(self) -> None:
        path = "/rust-ci/v1/a/a/a/" + "a" * 64
        upload_event: TraceEvent = {
            "phase": "test",
            "time": 0.0,
            "headers": {},
            "method": "PUT",
            "path": path,
            "status": 201,
            "auth_scheme": "Basic",
            "request_bytes": 3,
            "request_sha256": "expected-digest",
        }
        download_event: TraceEvent = {
            **upload_event,
            "method": "GET",
            "status": 200,
            "request_bytes": 0,
            "request_sha256": hashlib.sha256(b"").hexdigest(),
            "response_bytes": 3,
            "response_sha256": "expected-digest",
        }
        records: list[TraceEvent] = [
            {**download_event, "method": "PROPFIND", "path": "/rust-ci/v1", "status": 207},
            upload_event,
            *[download_event] * 33,
        ]
        self.assertEqual(require_trace_values(records)["checked_gets"], 33)

        invalid_download_events: list[TraceEvent] = [
            {**download_event, "response_sha256": "wrong-same-length-value"},
            {**download_event, "response_bytes": 2},
            {**download_event, "auth_scheme": ""},
            {**download_event, "path": "/wrong/a/a/a/" + "a" * 64},
        ]
        for invalid_download_event in invalid_download_events:
            with self.subTest(record=invalid_download_event), self.assertRaises(RuntimeError):
                require_trace_values([*records[:-1], invalid_download_event])

    def test_churn_keeps_misses_and_rejections_separate_from_success(self) -> None:
        def response(
            _port: int, method: str, _path: str, _body: bytes | None, *, headers: dict[str, str]
        ) -> ResponseObservation:
            status = 404 if method == "GET" else 201
            return ResponseObservation(status, 0, hashlib.sha256(b"").digest())

        clock = itertools.count()
        with (
            patch("kuna_tooling.comparison.request", side_effect=response),
            patch(
                "kuna_tooling.comparison.process_usage",
                return_value={"cpu_seconds": 0.0, "reaped_children_cpu_seconds": 0.0},
            ),
            patch("kuna_tooling.comparison.time.monotonic", side_effect=lambda: next(clock)),
            patch("kuna_tooling.comparison.concurrent.futures.ThreadPoolExecutor") as executor,
        ):
            executor.return_value.__enter__.return_value.map.side_effect = map
            result = churn_window(0, 0, {})

        self.assertEqual(result["offered"], {"GET": 128, "PUT": 128})
        self.assertEqual(result["latency_ms"]["GET"]["miss"]["count"], 128)
        self.assertEqual(result["latency_ms"]["GET"]["success"]["count"], 0)
        self.assertEqual(result["successful_per_second"]["GET"], 0)
        self.assertEqual(result["retention"], {"success": 0, "miss": 240})
        self.assertEqual(result["latency_ms"]["PUT"]["success"]["count"], 128)
        self.assertEqual(result["admitted"]["GET"], {"confirmed": 0, "unknown": 128})

        put_count = 0

        def reject_churn(
            port: int, method: str, path: str, body: bytes | None, *, headers: dict[str, str]
        ) -> ResponseObservation:
            nonlocal put_count
            if method == "PUT":
                put_count += 1
                if put_count > 240:
                    return ResponseObservation(503, 0, hashlib.sha256(b"").digest())
            return response(port, method, path, body, headers=headers)

        with (
            patch("kuna_tooling.comparison.request", side_effect=reject_churn),
            patch(
                "kuna_tooling.comparison.process_usage",
                return_value={"cpu_seconds": 0.0, "reaped_children_cpu_seconds": 0.0},
            ),
            patch("kuna_tooling.comparison.time.monotonic", side_effect=lambda: next(clock)),
            patch("kuna_tooling.comparison.concurrent.futures.ThreadPoolExecutor") as executor,
        ):
            executor.return_value.__enter__.return_value.map.side_effect = map
            result = churn_window(0, 0, {})

        self.assertEqual(result["successful"]["PUT"], 0)
        self.assertEqual(result["successful_per_second"]["PUT"], 0)
        self.assertEqual(result["rejected"]["PUT"], 128)
        self.assertEqual(result["admitted"]["PUT"], {"confirmed": 0, "unknown": 0})

    def test_dufs_resident_count_excludes_collections_and_probe(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            collection = root / "rust-ci/v1/a/a/a"
            collection.mkdir(parents=True)
            (collection / ("a" * 64)).write_bytes(b"abc")
            (root / "rust-ci/v1/.sccache_check").write_bytes(b"")

            snapshot = file_store(root, "dufs")

            expected_file_allocated_bytes = (
                (collection / ("a" * 64)).stat().st_blocks
                + (root / "rust-ci/v1/.sccache_check").stat().st_blocks
            ) * 512
            directories = [
                root,
                *(
                    root / prefix
                    for prefix in (
                        "rust-ci",
                        "rust-ci/v1",
                        "rust-ci/v1/a",
                        "rust-ci/v1/a/a",
                        "rust-ci/v1/a/a/a",
                    )
                ),
            ]
            expected_directory_allocated_bytes = sum(
                path.stat().st_blocks * 512 for path in directories
            )

        self.assertEqual(snapshot["objects"], {"a" * 64: {"body_bytes": 3}})
        self.assertEqual(snapshot["body_bytes"], 3)
        self.assertEqual(snapshot["owned_file_allocated_bytes"], expected_file_allocated_bytes)
        self.assertEqual(snapshot["directory_allocated_bytes"], expected_directory_allocated_bytes)

    def test_comparison_keeps_only_the_socket_outside_deep_storage_paths(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work = root / ("deep-owned-checkout-" * 8)
            work.mkdir()
            with (
                patch.dict("os.environ", {"SCCACHE_BINARY": "/fixture/sccache"}),
                patch("kuna_tooling.client.unused_port", return_value=0),
                patch(
                    "socket.socket",
                    side_effect=AssertionError("comparison path observer must not open sockets"),
                ) as socket_constructor,
            ):
                suite = ComparisonSuite(work, root, "dufs", Path("/tmp/owned-socket"))
            socket_constructor.assert_not_called()
            self.assertEqual(
                suite.environment["SCCACHE_SERVER_UDS"], "/tmp/owned-socket/sccache.sock"
            )
            self.assertEqual(suite.work, work)
            self.assertEqual(suite.environment["SCCACHE_DIR"], str(work / "disk-cache"))

    def test_baseline_credentials_remain_available_after_backend_stops(self) -> None:
        suite = ComparisonSuite.__new__(ComparisonSuite)
        suite.kind = "dufs"
        suite.environment = {}
        suite.backend_port = 12345
        suite.proxy = None
        suite.daemon = None
        suite.backend_password = "ephemeral-test-credential"
        self.assertEqual(
            suite.cache_environment()["SCCACHE_WEBDAV_PASSWORD"], "ephemeral-test-credential"
        )


class HistoryObserverTests(unittest.TestCase):
    def test_history_separates_real_releases_from_bounded_invalidation(self) -> None:
        steps = build_history()
        self.assertEqual(
            [step.revision.version for step in steps[:4]], ["15.0.0", "15.1.0", "15.2.0", "15.0.0"]
        )
        self.assertEqual([step.variant for step in steps[4:12]], list(range(1, 9)))
        self.assertTrue(
            all(step.rustflags.startswith("--cfg=kuna_history_") for step in steps[4:12])
        )
        self.assertEqual(steps[-1], steps[-2])

    def test_workload_uses_client_requests_and_ignores_the_probe(self) -> None:
        key = "a" * 64
        download_event: TraceEvent = {
            "phase": "test",
            "time": 0.0,
            "headers": {},
            "auth_scheme": "",
            "method": "GET",
            "path": f"/rust-ci/v1/a/a/a/{key}",
            "status": 404,
            "request_bytes": 0,
            "request_sha256": hashlib.sha256(b"").hexdigest(),
        }
        workload_observation = observed_workload(
            [
                {**download_event, "path": "/rust-ci/v1/.sccache_check"},
                download_event,
                {
                    **download_event,
                    "method": "PUT",
                    "status": 201,
                    "request_bytes": 3,
                    "request_sha256": "independent-client-digest",
                },
            ]
        )
        self.assertEqual(
            workload_observation,
            {
                "offered_keys": [key],
                "uploads": {key: {"body_bytes": 3, "sha256": "independent-client-digest"}},
                "get_statuses": {"404": 1},
            },
        )

    def test_reuse_and_eviction_come_from_independent_key_sets(self) -> None:
        store_before: StoreSnapshot = {
            "objects": {
                "a": {"body_bytes": 1, "sha256": hashlib.sha256(b"a").hexdigest()},
                "b": {"body_bytes": 1, "sha256": hashlib.sha256(b"b").hexdigest()},
            },
            "probe": None,
            "metadata_records": 2,
            "body_bytes": 2,
            "charged_bytes": 98,
            "allocated_file_bytes": 8192,
        }
        store_after: StoreSnapshot = {
            "objects": {
                "b": {"body_bytes": 1, "sha256": hashlib.sha256(b"b").hexdigest()},
                "c": {"body_bytes": 1, "sha256": hashlib.sha256(b"c").hexdigest()},
            },
            "probe": {"body_bytes": 9, "sha256": hashlib.sha256(b"123456789").hexdigest()},
            "metadata_records": 3,
            "body_bytes": 11,
            "charged_bytes": 155,
            "allocated_file_bytes": 12288,
        }

        observation = history_observation(store_before, store_after, {"a", "c"}, {"a", "b"})

        self.assertEqual(observation["first_seen_keys"], 1)
        self.assertEqual(observation["reused_keys"], 1)
        self.assertEqual(observation["requested_resident_before"], 1)
        self.assertEqual(observation["requested_absent_before"], 1)
        self.assertEqual(observation["evicted_keys"], ["a"])
        self.assertEqual(observation["added_resident_keys"], 1)
        self.assertEqual(observation["resident_objects"], 2)
        self.assertEqual(observation["charged_bytes"], 155)

    def test_store_observer_checks_literal_envelopes_and_body_corruption(self) -> None:
        digest = bytes.fromhex("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
        envelope = b"KUNA0001" + (3).to_bytes(8, "little") + digest
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".kuna").write_bytes(b"not an object")
            path = root / ("a" * 64)
            path.write_bytes(envelope + b"abc")

            snapshot = store_snapshot(root)

            self.assertEqual(snapshot["metadata_records"], 1)
            self.assertEqual(snapshot["charged_bytes"], 51)
            self.assertEqual(
                snapshot["objects"][path.name], {"body_bytes": 3, "sha256": digest.hex()}
            )

            for broken in (
                envelope + b"abd",
                envelope + b"ab",
                b"wrong!!!" + envelope[8:] + b"abc",
            ):
                path.write_bytes(broken)
                with self.assertRaisesRegex(RuntimeError, "invalid envelope or body"):
                    store_snapshot(root)

    def test_output_control_cannot_be_overridden_by_hit_counters(self) -> None:
        result: OutputWithHitCount = {"binary_sha256": "wrong", "cache_hits": 999999}
        with self.assertRaisesRegex(RuntimeError, "uncached control"):
            require_output(result, "independent-expected")

    def test_successful_build_waits_for_writes_not_unrelated_compile_failures(self) -> None:
        suite = ClientSuite.__new__(ClientSuite)
        suite.sccache = "sccache"
        suite.evidence = Path("unused")
        pending: StatisticsSnapshot = {
            "stats": {
                "cache_hits": {"counts": {"Rust": 0}},
                "cache_misses": {"counts": {"Rust": 1}},
                "cache_writes": 0,
                "cache_write_errors": 0,
                "compile_fails": 1,
                "non_cacheable_compilations": 0,
                "requests_not_cacheable": 0,
                "not_cached": {},
            }
        }
        settled: StatisticsSnapshot = {"stats": {**pending["stats"], "cache_writes": 1}}
        responses = [Mock(stdout=json.dumps(value)) for value in (pending, settled)]

        with (
            patch("kuna_tooling.client.subprocess.run", side_effect=responses) as command,
            patch("kuna_tooling.client.write_json"),
            patch("kuna_tooling.client.time.sleep"),
        ):
            self.assertEqual(suite.stats("build", {}, successful_compilation=True), settled)
            self.assertEqual(command.call_count, 2)

        with (
            patch("kuna_tooling.client.subprocess.run", return_value=responses[0]),
            patch("kuna_tooling.client.write_json"),
        ):
            self.assertEqual(suite.stats("invalid-source", {}), pending)


if __name__ == "__main__":
    unittest.main()
