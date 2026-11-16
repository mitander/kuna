"""Check shared daemon ownership and inspection parsing without opening sockets."""

import io
import json
import subprocess
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, call, patch

import test_server
from kuna_tooling.server import Daemon


class DaemonLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.process = Mock()
        self.process.pid = 24680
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

    def test_startup_requires_valid_owned_inspection_without_retrying_invalid_responses(
        self,
    ) -> None:
        core = {"reserved_bytes": 0, "stored_bytes": 51, "disk_bytes_max": 1024}
        invalid_inspections: list[object] = [
            None,
            [],
            {},
            {"process_id": 24680},
            {"process_id": 24680, "core": None},
            {"process_id": 24680, "core": {}},
            {"process_id": 24680, "core": {**core, "stored_bytes": True}},
            {"core": core},
        ]
        for process_id in (None, True, False, 24680.0, "24680", 24681):
            invalid_inspections.append({"process_id": process_id, "core": core})
        invalid_responses = [
            (500, b"broken inspection"),
            (503, json.dumps({"process_id": 24680, "core": core}).encode()),
            (200, b'{"core":'),
            (200, b"\xff"),
            *((200, json.dumps(value).encode()) for value in invalid_inspections),
        ]

        for status, body in invalid_responses:
            with self.subTest(status=status, body=body), io.BytesIO() as log:
                daemon = Daemon(Path("unused"), startup_attempts=2)
                self.addCleanup(daemon.stop, crash=True)
                daemon.request = Mock(return_value=(status, body))
                with (
                    patch("kuna_tooling.server.tempfile.TemporaryFile", return_value=log),
                    self.assertRaises((RuntimeError, ValueError)),
                ):
                    daemon.start()

                daemon.request.assert_called_once_with("GET", "/_inspect")
                self.sleep.assert_not_called()
                self.assertIs(daemon.process, self.process)
                self.assertIs(daemon.log, log)
                self.assertFalse(log.closed)
                daemon.stop(crash=True)
                self.assertIsNone(daemon.process)
                self.assertTrue(log.closed)

    def test_owned_inspection_succeeds_after_connection_failure(self) -> None:
        self.daemon.request = Mock(
            side_effect=[
                ConnectionRefusedError,
                (
                    200,
                    json.dumps(
                        {
                            "process_id": 24680,
                            "core": {
                                "reserved_bytes": 0,
                                "stored_bytes": 51,
                                "disk_bytes_max": 1024,
                            },
                            "unconsumed": ["future observations"],
                        }
                    ).encode(),
                ),
            ]
        )

        self.daemon.start()

        self.assertEqual(self.daemon.request.call_count, 2)
        self.sleep.assert_called_once_with(0.01)
        self.assertIs(self.daemon.process, self.process)
        self.assertFalse(self.log.closed)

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

    def test_discovery_baseline_waits_for_each_read_close_owner_without_hiding_mutation(
        self,
    ) -> None:
        properties = b"""\
<D:multistatus xmlns:D="DAV:">
  <D:response>
    <D:href>/rust-ci/v1/</D:href>
    <D:propstat>
      <D:status>HTTP/1.1 200 OK</D:status>
      <D:prop>
        <D:getlastmodified>Thu, 01 Jan 1970 00:00:00 GMT</D:getlastmodified>
        <D:resourcetype><D:collection/></D:resourcetype>
      </D:prop>
    </D:propstat>
  </D:response>
</D:multistatus>
"""

        def exercise(owner: str, *, mutate: bool) -> None:
            operations: list[object] = [None]
            readers: list[object] = [None]
            close_debt = 0
            if owner == "operation":
                operations = [{"phase": "awaiting_application"}]
            elif owner == "close_debt":
                close_debt = 1
            else:
                readers = [{"slot": 0}]
            core = {
                "reserved_bytes": 0,
                "stored_bytes": 61,
                "disk_bytes_max": 1024,
                "revision": 8,
                "readers": [None],
                "transfers_truncated": False,
            }
            inspection_count = 0
            discovery_started = False

            def request(
                method: str,
                path: str,
                body: bytes | None = None,
                headers: dict[str, str] | None = None,
            ) -> tuple[int, bytes]:
                nonlocal inspection_count, discovery_started
                if (method, path) == ("GET", "/_inspect"):
                    inspection_count += 1
                    pending = inspection_count == 1
                    revision = 8
                    if pending:
                        revision = 7
                    elif discovery_started and mutate:
                        revision = 9
                    observation = {
                        "engine": {"operations": operations if pending else [None]},
                        "close_debt": close_debt if pending else 0,
                        "core": {
                            **core,
                            "revision": revision,
                            "readers": readers if pending else [None],
                        },
                    }
                    return 200, json.dumps(observation).encode()
                if path == "/rust-ci/v1/.sccache_check":
                    if method == "PUT":
                        return 201, b""
                    if method == "GET":
                        return 200, b"Hello, World!"
                if (method, path) == ("PROPFIND", "/rust-ci/v1/"):
                    self.assertGreaterEqual(inspection_count, 2)
                    discovery_started = True
                    return 207, properties
                if (method, path) == ("MKCOL", "/rust-ci/v1/"):
                    return 405, b""
                self.fail(f"unexpected request: {method} {path}")

            # Exercise the native assertion's observation order without a live daemon.
            scenario = test_server.NativeServerTests(
                "test_probe_round_trip_and_read_only_discovery"
            )
            scenario.daemon = Daemon(Path("unused"))
            scenario.daemon.request = Mock(side_effect=request)
            with patch("test_server.time.sleep"):
                scenario.test_probe_round_trip_and_read_only_discovery()

        for owner in ("operation", "close_debt", "reader"):
            with self.subTest(owner=owner):
                exercise(owner, mutate=False)
                with self.assertRaises(AssertionError):
                    exercise(owner, mutate=True)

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


if __name__ == "__main__":
    unittest.main()
