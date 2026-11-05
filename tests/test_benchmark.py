"""Test the benchmark's measurements and checks without opening sockets or reading /proc."""

import hashlib
import io
import itertools
import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, call, patch

from kuna_tooling.benchmark import (
    AllocationCapture,
    ExpectedValue,
    ResponseObservation,
    WorkloadResult,
    benchmark,
    capture,
    request,
    require_bounded_allocations,
    response_outcome,
    workload,
)
from kuna_tooling.client import ClientSuite
from kuna_tooling.client_fixture import ClientFixture
from kuna_tooling.measurement import BinaryOutput, require_output, store_snapshot
from kuna_tooling.server import Daemon


class OutputWithHitCount(BinaryOutput):
    cache_hits: int


class BenchmarkScheduleTests(unittest.TestCase):
    def test_http_measurements_do_not_load_client_scenarios(self) -> None:
        subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; import kuna_tooling.benchmark; "
                "unexpected = {'kuna_tooling.client', "
                "'kuna_tooling.trace_proxy'} & sys.modules.keys(); "
                "raise SystemExit(str(unexpected) if unexpected else 0)",
            ],
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent)},
            capture_output=True,
            check=True,
        )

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

    def test_allocation_failure_retains_captures_and_retires_the_daemon(self) -> None:
        initial: AllocationCapture = {
            "application_allocations": 100,
            "application_allocated_bytes": 1000,
        }
        final: AllocationCapture = {
            "application_allocations": 105,
            "application_allocated_bytes": 1256,
        }

        def successful(*arguments: object, **_options: object) -> dict[str, object]:
            return {"successful": arguments[4]}

        with tempfile.TemporaryDirectory() as directory:
            evidence = Path(directory)
            with (
                patch("kuna_tooling.benchmark.Daemon") as daemon,
                patch("kuna_tooling.benchmark.capture", side_effect=[initial, final]),
                patch("kuna_tooling.benchmark.workload", side_effect=successful) as workloads,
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
        for calls, requested_bytes in ((0, 0), (3, 192), (4, 256)):
            with self.subTest(calls=calls, requested_bytes=requested_bytes):
                require_bounded_allocations(
                    initial,
                    {
                        "application_allocations": 100 + calls,
                        "application_allocated_bytes": 1000 + requested_bytes,
                    },
                )
        for calls, requested_bytes in ((5, 256), (4, 257), (-1, 0), (0, -1)):
            with (
                self.subTest(calls=calls, requested_bytes=requested_bytes),
                self.assertRaisesRegex(
                    RuntimeError, "allocator delta outside bounded runtime budget"
                ),
            ):
                require_bounded_allocations(
                    initial,
                    {
                        "application_allocations": 100 + calls,
                        "application_allocated_bytes": 1000 + requested_bytes,
                    },
                )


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

        def send(method: str, path: str, body: bytes | None) -> None:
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
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.dict("os.environ", {"SCCACHE_BINARY": "/fixture/sccache"}),
                patch(
                    "kuna_tooling.client_fixture.unused_port",
                    side_effect=AssertionError("unexpected destination allocation"),
                ),
            ):
                fixture = ClientFixture(
                    Path(directory), Path(directory), mode="direct", backend_port=12345
                )
            try:
                self.assertEqual(
                    fixture.cache_environment()["SCCACHE_WEBDAV_ENDPOINT"], "http://127.0.0.1:12345"
                )
            finally:
                fixture.close()

    def test_direct_client_runs_build_checks_without_fault_schedule(self) -> None:
        suite = ClientSuite.__new__(ClientSuite)
        suite.fixture = Mock(
            mode="direct",
            evidence=Path("unused"),
            results=[{"binary_sha256": "independent-expected-binary"}],
        )
        suite.workload = Mock()
        suite.capture = Mock()
        suite.probe = Mock()
        suite.probe.reference.side_effect = AssertionError("direct mode must not run faults")

        with patch("kuna_tooling.client.write_json") as write:
            suite.run()

        self.assertEqual(
            [call.args[0] for call in suite.workload.build.call_args_list],
            ["uncached-clean", "populate", "warm", "crash-restart", "empty-restart"],
        )
        write.assert_called_once_with(
            Path("unused/client-completed.json"), {"completed": True, "mode": "direct"}
        )
        suite.probe.reference.assert_not_called()

    def test_trace_faults_follow_startup_and_leave_probe_mechanisms_fault_free(self) -> None:
        fixture = Mock(
            mode="trace",
            evidence=Path("unused"),
            results=[{"binary_sha256": "independent-expected-binary"}],
        )
        fixture.proxy.records = [{"fault": "interrupted_upstream_put", "path": "/incomplete"}]
        fixture.proxy.should_interrupt_next_put = False
        fixture.daemon.request.return_value = (404, b"")
        fixture.daemon.root.glob.return_value = []
        fixture.session.command.return_value = {"exit_code": 1}
        suite = ClientSuite.__new__(ClientSuite)
        suite.fixture = fixture
        suite.workload = Mock()
        suite.probe = Mock()
        suite.capture = Mock()
        suite.probe.reference.return_value = {"artifact_sha256": "a" * 64, "artifact_manifest": {}}
        suite.probe.compiler_settings.return_value = {
            "CARGO_TARGET_DIR": "/fixture/target",
            "CARGO_INCREMENTAL": "0",
        }
        events: list[str] = []

        def start(phase: str, *, overrides: dict[str, str]) -> dict[str, str]:
            self.assertEqual(
                overrides, {"CARGO_TARGET_DIR": "/fixture/target", "CARGO_INCREMENTAL": "0"}
            )
            self.assertFalse(fixture.proxy.should_interrupt_next_put)
            events.append("start-" + phase)
            return {"started": phase}

        def compile_probe(name: str, **kwargs: object) -> dict[str, object]:
            events.append("compile-" + name)
            if name in {"interrupted", "unavailable-runtime"}:
                self.assertEqual(kwargs, {"environment": {"started": name}})
            else:
                self.assertEqual(kwargs, {})
            self.assertEqual(fixture.proxy.should_interrupt_next_put, name == "interrupted")
            return {
                "artifact_sha256": "a" * 64,
                "artifact_manifest": {},
                "stats": {
                    "stats": {
                        "cache_write_errors": int(name == "interrupted"),
                        "cache_hits": {"counts": {"Rust": int(name == "probe-warm")}},
                    }
                },
            }

        fixture.start_cache.side_effect = start
        fixture.stop_backend.side_effect = lambda: events.append("backend-stopped")
        suite.probe.run.side_effect = compile_probe
        suite.probe.qualify_invalid_source.side_effect = lambda: events.append("invalid-source")
        with patch("kuna_tooling.client.write_json"):
            suite.run()

        self.assertEqual(
            events,
            [
                "backend-stopped",
                "backend-stopped",
                "start-interrupted",
                "compile-interrupted",
                "compile-repaired",
                "compile-probe-warm",
                "invalid-source",
                "start-unavailable-runtime",
                "backend-stopped",
                "compile-unavailable-runtime",
            ],
        )
        fixture.daemon.request.assert_called_once_with("GET", "/incomplete")

    def test_inspection_uses_the_same_request_contract(self) -> None:
        result = self.run_workload("PUT", pressure=True, include_inspection=True)
        self.assertEqual(result["statuses"], {"201": 2})
        self.assertIsNotNone(result["inspection_p99_ms"])


class StoreObserverTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
