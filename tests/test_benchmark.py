"""Challenge the real benchmark observer without opening sockets or reading /proc."""

import io
import itertools
import unittest
from unittest.mock import Mock, patch

from benchmark import request, workload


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
                with self.assertRaisesRegex(RuntimeError, "admission profile"):
                    self.run_workload("PUT")

    def test_pressure_profile_still_rejects_unexpected_failure(self):
        self.put_status = 500
        with self.assertRaisesRegex(RuntimeError, "admission profile"):
            self.run_workload("PUT", pressure=True)

    def test_inspection_uses_the_same_request_contract(self):
        result = self.run_workload("PUT", pressure=True, inspect=True)
        self.assertEqual(result["statuses"], {"201": 2})
        self.assertIsNotNone(result["inspection_p99_ms"])


if __name__ == "__main__":
    unittest.main()
