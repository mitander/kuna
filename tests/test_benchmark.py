"""Challenge the real benchmark observer without opening sockets or reading /proc."""

import hashlib
import io
import itertools
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from benchmark import request, response_outcome, workload
from client import ClientSuite, process_usage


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

    def run_workload(self, method, *, pressure=False, inspect=False):
        return workload(
            port=0,
            pid=0,
            size_bytes=64,
            concurrency=1,
            operation_count=2,
            method=method,
            pressure=pressure,
            inspect=inspect,
        )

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

    def test_same_length_wrong_body_is_not_a_success(self):
        self.get_body = lambda _path, body: bytes([body[0] ^ 1]) + body[1:]
        with self.assertRaisesRegex(RuntimeError, "download value mismatch"):
            self.run_workload("GET")

    def test_another_keys_value_is_not_a_success(self):
        def wrong_key(path, _body):
            return next(body for key, body in self.values.items() if key != path)

        self.get_body = wrong_key
        with self.assertRaisesRegex(RuntimeError, "download value mismatch"):
            self.run_workload("GET")

    def test_short_and_oversize_downloads_are_not_successes(self):
        for transform in (lambda body: body[:-1], lambda body: body + b"!"):
            with self.subTest(transform=transform):
                self.get_body = lambda _path, body, transform=transform: transform(body)
                with self.assertRaisesRegex(RuntimeError, "download length mismatch"):
                    self.run_workload("GET")

    def test_get_rejects_other_success_statuses(self):
        for status in (201, 204, 206):
            with self.subTest(status=status):
                self.get_status = status
                with self.assertRaisesRegex(RuntimeError, "admission profile"):
                    self.run_workload("GET")

    def test_put_rejects_other_success_statuses(self):
        for status in (200, 204):
            with self.subTest(status=status):
                self.put_status = status
                with self.assertRaisesRegex(RuntimeError, "admission profile"):
                    self.run_workload("PUT")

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

    def test_rejection_is_not_an_admission_and_507_is_ambiguous(self):
        self.put_status = 503
        result = self.run_workload("PUT", pressure=True)
        self.assertEqual(result["admitted"], {"confirmed": 0, "unknown": 0})
        self.assertEqual(result["latency_ms"]["rejection"]["count"], 2)
        self.assertEqual(response_outcome("PUT", 507, b""), "error")
        self.assertEqual(
            response_outcome("PUT", 507, hashlib.sha256(b"upload rejected\n").digest()), "rejection"
        )
        self.assertEqual(
            response_outcome("PUT", 507, hashlib.sha256(b"publication failed\n").digest()), "error"
        )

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
        result = self.run_workload("PUT", pressure=True, inspect=True)
        self.assertEqual(result["statuses"], {"201": 2})
        self.assertIsNotNone(result["inspection_p99_ms"])


if __name__ == "__main__":
    unittest.main()
