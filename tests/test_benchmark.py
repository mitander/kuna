"""Challenge the real benchmark observer without opening sockets or reading /proc."""

import hashlib
import io
import itertools
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from benchmark import ExpectedValue, ResponseObservation, request, response_outcome, workload
from client import ClientSuite, process_usage
from client_history import (
    build_history,
    history_observation,
    observed_workload,
    require_output,
    store_snapshot,
)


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
        wrong = ResponseObservation(200, 3, hashlib.sha256(b"abd").digest())
        with self.assertRaisesRegex(RuntimeError, "download value mismatch"):
            response_outcome("GET", wrong, self.expected)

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
        self.values = {}
        self.connections = []
        self.responses = []
        self.get_status = 200
        self.put_status = 201
        self.get_body = lambda _path, body: body
        self.enterContext(
            patch("benchmark.http.client.HTTPConnection", side_effect=self.make_connection)
        )
        self.enterContext(patch("benchmark.process_usage", return_value={"cpu_seconds": 0.0}))
        clock = itertools.count()
        self.enterContext(patch("benchmark.time.monotonic", side_effect=lambda: next(clock)))

    def make_connection(self, *_args, **_options) -> Mock:
        connection = Mock()
        request_arguments = []

        def send(method, path, body):
            request_arguments.extend((method, path, body))

        def receive():
            method, path, body = request_arguments
            if method == "PUT":
                status, payload = self.put_status, b""
                if status == 201:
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

    def run_workload(self, method, *, pressure=False, include_inspection=False):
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

    def test_invalid_workload_inputs_do_not_issue_requests(self):
        inputs = dict(port=0, pid=0, size_bytes=64, concurrency=1, operation_count=2, method="PUT")
        for changes, expected_error in [
            ({"method": "POST"}, KeyError),
            ({"operation_count": 0}, ValueError),
            ({"key_count": 3}, ValueError),
            ({"concurrency": 0}, ValueError),
        ]:
            with self.subTest(changes=changes), self.assertRaises(expected_error):
                workload(**(inputs | changes))
        self.assertEqual(self.connections, [])

    def test_request_counts_and_hashes_streamed_bytes(self):
        self.values["/value"] = b"abc"
        status, count, digest = request(0, "GET", "/value", None)
        self.assertEqual((status, count), (200, 3))
        self.assertEqual(
            digest.hex(), "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        )
        self.assertTrue(
            all(call.args == (65536,) for call in self.responses[0].read.call_args_list)
        )
        self.connections[0].close.assert_called_once()

    def test_healthy_downloads_use_distinct_expected_values(self):
        result = self.run_workload("GET")
        self.assertEqual(result["statuses"], {"200": 2})
        self.assertEqual(len(set(self.values.values())), 2)
        self.assertTrue(all(len(body) == 64 for body in self.values.values()))
        self.assertGreater(result["successful_mib_per_second"], 0)
        for connection in self.connections:
            connection.close.assert_called_once()

    def test_another_keys_value_is_not_a_success(self):
        def wrong_key(path, _body):
            return next(body for key, body in self.values.items() if key != path)

        self.get_body = wrong_key
        with self.assertRaisesRegex(RuntimeError, "download value mismatch"):
            self.run_workload("GET")

    def test_preparation_rejects_unsuccessful_put(self):
        self.put_status = 204
        with self.assertRaisesRegex(RuntimeError, "preparation failed"):
            self.run_workload("GET")

    def test_pressure_failures_do_not_count_as_successful_throughput(self):
        for status in (503, 507):
            with self.subTest(status=status):
                self.put_status = status
                result = self.run_workload("PUT", pressure=True)
                self.assertEqual(result["statuses"], {str(status): 2})
                self.assertEqual(result["successful_mib_per_second"], 0)
                self.assertEqual(result["successful"], 0)
                self.assertEqual(result["latency_ms"]["success"]["count"], 0)
                self.assertIsNone(result["latency_ms"]["success"]["p99"])

    def test_errors_misses_and_timeouts_have_separate_latency(self):
        self.put_status = 500
        result = self.run_workload("PUT", pressure=True)
        self.assertEqual(result["latency_ms"]["error"]["count"], 2)
        self.assertEqual(result["admitted"], {"confirmed": 0, "unknown": 2})
        self.put_status = 201
        self.get_status = 404
        result = self.run_workload("GET")
        self.assertEqual(result["latency_ms"]["miss"]["count"], 2)
        with patch("benchmark.request", side_effect=TimeoutError):
            result = self.run_workload("PUT")
        self.assertEqual(result["latency_ms"]["timeout"]["count"], 2)
        self.assertEqual(result["successful_mib_per_second"], 0)

    def test_rejection_is_not_recorded_as_an_admission(self):
        self.put_status = 503
        result = self.run_workload("PUT", pressure=True)
        self.assertEqual(result["admitted"], {"confirmed": 0, "unknown": 0})
        self.assertEqual(result["latency_ms"]["rejection"]["count"], 2)

    def test_reuse_reports_independent_cardinality_and_payload_cost(self):
        result = workload(0, 0, 64, 1, 6, "GET", key_count=2)
        self.assertEqual(result["offered"], 6)
        self.assertEqual(result["successful"], 6)
        self.assertEqual(result["admitted"], {"confirmed": 6, "unknown": 0})
        self.assertEqual(result["workload"]["unique_keys"], 2)
        self.assertEqual(result["workload"]["reused_operations"], 4)
        self.assertEqual(result["workload"]["retained_payload_bytes"], 128)
        self.assertEqual(len(self.values), 2)

    def test_direct_client_endpoint_bypasses_proxy(self):
        suite = ClientSuite.__new__(ClientSuite)
        suite.environment = {}
        suite.proxy = None
        suite.backend_port = 12345
        self.assertEqual(
            suite.cache_environment()["SCCACHE_WEBDAV_ENDPOINT"], "http://127.0.0.1:12345"
        )

    def test_direct_client_runs_build_checks_without_fault_schedule(self):
        suite = ClientSuite.__new__(ClientSuite)
        suite.mode = "direct"
        suite.evidence = Path("unused")
        suite.results = [{"binary_sha256": "independent-expected-binary"}]
        suite.start_backend = Mock()
        suite.stop_backend = Mock()
        suite.build = Mock()
        suite.capture = Mock()
        suite.probe = Mock(side_effect=AssertionError("direct mode must not run faults"))
        with patch("client.write_json") as write:
            suite.run()
        self.assertEqual(
            [call.args[0] for call in suite.build.call_args_list],
            ["uncached-clean", "populate", "warm", "crash-restart", "empty-restart"],
        )
        write.assert_called_once_with(
            Path("unused/client-completed.json"), {"completed": True, "mode": "direct"}
        )
        suite.probe.assert_not_called()

    def test_proc_usage_handles_process_names_and_child_cpu(self):
        fields = ["0"] * 22
        fields[11:15] = ["20", "30", "40", "60"]
        stat = "123 (name with spaces) " + " ".join(fields)
        with (
            patch("client.Path.read_text", side_effect=[stat, "VmRSS: 7 kB\nVmHWM: 9 kB\n"]),
            patch("client.os.sysconf", return_value=100),
        ):
            usage = process_usage(123)
        self.assertEqual(usage["cpu_seconds"], 0.5)
        self.assertEqual(usage["reaped_children_cpu_seconds"], 1.0)
        self.assertEqual(usage["VmRSS_bytes"], 7168)
        self.assertEqual(usage["VmHWM_bytes"], 9216)

    def test_inspection_uses_the_same_request_contract(self):
        result = self.run_workload("PUT", pressure=True, include_inspection=True)
        self.assertEqual(result["statuses"], {"201": 2})
        self.assertIsNotNone(result["inspection_p99_ms"])


class HistoryObserverTests(unittest.TestCase):
    def test_history_separates_real_releases_from_bounded_invalidation(self):
        steps = build_history()
        self.assertEqual(
            [step.revision.version for step in steps[:4]], ["15.0.0", "15.1.0", "15.2.0", "15.0.0"]
        )
        self.assertEqual([step.variant for step in steps[4:12]], list(range(1, 9)))
        self.assertTrue(
            all(step.rustflags.startswith("--cfg=kuna_history_") for step in steps[4:12])
        )
        self.assertEqual(steps[-1], steps[-2])

    def test_workload_uses_client_requests_and_ignores_the_probe(self):
        key = "a" * 64
        workload = observed_workload(
            [
                {"method": "GET", "path": "/rust-ci/v1/.sccache_check", "status": 404},
                {"method": "GET", "path": f"/rust-ci/v1/a/a/a/{key}", "status": 404},
                {
                    "method": "PUT",
                    "path": f"/rust-ci/v1/a/a/a/{key}",
                    "status": 201,
                    "request_bytes": 3,
                    "request_sha256": "independent-client-digest",
                },
            ]
        )
        self.assertEqual(
            workload,
            {
                "offered_keys": [key],
                "uploads": {key: {"body_bytes": 3, "sha256": "independent-client-digest"}},
                "get_statuses": {"404": 1},
            },
        )

    def test_reuse_and_eviction_come_from_independent_key_sets(self):
        before = {"objects": {"a": {}, "b": {}}}
        after = {
            "objects": {"b": {}, "c": {}},
            "metadata_records": 3,
            "charged_bytes": 155,
            "allocated_file_bytes": 12288,
        }
        observation = history_observation(before, after, {"a", "c"}, {"a", "b"})
        self.assertEqual(observation["first_seen_keys"], 1)
        self.assertEqual(observation["reused_keys"], 1)
        self.assertEqual(observation["requested_resident_before"], 1)
        self.assertEqual(observation["requested_absent_before"], 1)
        self.assertEqual(observation["evicted_keys"], ["a"])
        self.assertEqual(observation["added_resident_keys"], 1)
        self.assertEqual(observation["resident_objects"], 2)
        self.assertEqual(observation["charged_bytes"], 155)

    def test_store_observer_checks_literal_envelopes_and_body_corruption(self):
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

    def test_output_control_cannot_be_overridden_by_hit_counters(self):
        with self.assertRaisesRegex(RuntimeError, "uncached control"):
            require_output({"binary_sha256": "wrong", "cache_hits": 999999}, "independent-expected")

    def test_successful_build_waits_for_writes_not_unrelated_compile_failures(self):
        suite = ClientSuite.__new__(ClientSuite)
        suite.sccache = "sccache"
        suite.evidence = Path("unused")
        pending = {
            "stats": {
                "cache_misses": {"counts": {"Rust": 1}},
                "cache_writes": 0,
                "cache_write_errors": 0,
                "compile_fails": 1,
            }
        }
        settled = {"stats": {**pending["stats"], "cache_writes": 1}}
        responses = [Mock(stdout=json.dumps(value)) for value in (pending, settled)]
        with (
            patch("client.subprocess.run", side_effect=responses) as command,
            patch("client.write_json"),
            patch("client.time.sleep"),
        ):
            self.assertEqual(suite.stats("build", {}, successful_compilation=True), settled)
            self.assertEqual(command.call_count, 2)
        with patch("client.subprocess.run", return_value=responses[0]), patch("client.write_json"):
            self.assertEqual(suite.stats("invalid-source", {}), pending)


if __name__ == "__main__":
    unittest.main()
