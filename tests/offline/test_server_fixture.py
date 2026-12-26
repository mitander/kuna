"""Check readiness and read barriers with deliberately wrong inspection responses.

FixtureReadinessTests in test_server exercises failed startup and reaping on real children.
"""

import json
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from kuna_tooling.server import Daemon


class InspectionValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        unused_port_patch = patch("kuna_tooling.server.unused_port", return_value=0)
        unused_port_patch.start()
        self.addCleanup(unused_port_patch.stop)

    def test_readiness_rejects_another_process_without_retrying(self) -> None:
        core = {"reserved_bytes": 0, "stored_bytes": 51, "disk_bytes_max": 1024}
        for pid in (None, True, 24680.0, "24680", 24681):
            with (
                self.subTest(pid=pid),
                patch("kuna_tooling.server.binary_path", return_value=Path("unused")),
                patch("kuna_tooling.server.subprocess.Popen") as spawn,
            ):
                daemon = Daemon(Path("unused"), startup_attempts=2)
                self.addCleanup(daemon.stop)
                spawn.return_value.pid = 24680
                spawn.return_value.poll.return_value = None
                response = json.dumps({"process_id": pid, "core": core}).encode()
                daemon.request = Mock(return_value=(200, response))
                with self.assertRaisesRegex(RuntimeError, "owned Kuna process"):
                    daemon.start()
                daemon.request.assert_called_once_with("GET", "/_inspect")

    def _inspection_response(
        self,
        *,
        operation: object = None,
        close_debt: int = 0,
        reader: object = None,
        transfers_truncated: bool = False,
        event_position: int = 8,
    ) -> tuple[int, bytes]:
        inspection = {
            "engine": {"operations": [None, operation]},
            "close_debt": close_debt,
            "core": {
                "reserved_bytes": 0,
                "stored_bytes": 61,
                "disk_bytes_max": 1024,
                "event_position": event_position,
                "readers": [None, reader],
                "transfers_truncated": transfers_truncated,
            },
        }
        return 200, json.dumps(inspection).encode()

    def test_read_only_action_starts_only_after_each_close_owner_clears(self) -> None:
        daemon = Daemon(Path("unused"))
        settled = self._inspection_response(event_position=9)
        daemon.request = Mock(
            side_effect=[
                self._inspection_response(operation={"phase": "awaiting_application"}),
                self._inspection_response(close_debt=1),
                self._inspection_response(reader={"generation": 1}),
                settled,
                settled,
            ]
        )

        with patch("kuna_tooling.server.time.sleep"), daemon.expect_unchanged_core():
            self.assertEqual(daemon.request.call_count, 4)

    def test_read_only_action_rejects_core_mutation_even_with_equal_charges(self) -> None:
        daemon = Daemon(Path("unused"))
        daemon.request = Mock(return_value=self._inspection_response())

        with self.assertRaisesRegex(AssertionError, "Core changed"), daemon.expect_unchanged_core():
            daemon.request.return_value = self._inspection_response(event_position=9)

    def test_settled_inspection_rejects_truncated_transfers(self) -> None:
        daemon = Daemon(Path("unused"))
        daemon.request = Mock(side_effect=[self._inspection_response(transfers_truncated=True)])

        with self.assertRaisesRegex(RuntimeError, "truncated"):
            daemon.settled_inspection()

    def test_core_snapshot_rejects_at_the_first_invalid_boundary(self) -> None:
        def reject(
            status: int, body: bytes, reason: str, error: type[Exception] = RuntimeError
        ) -> None:
            with self.subTest(status=status, body=body):
                daemon = Daemon(Path("unused"))
                daemon.request = Mock(return_value=(status, body))
                with self.assertRaisesRegex(error, reason):
                    daemon.snapshot()

        for status in (404, 503):
            reject(status, b"not JSON", f"inspection returned {status}")
        reject(200, b'{"core":', "", json.JSONDecodeError)
        for body in (b"null", b"[]", b"{}", b'{"other":{}}'):
            reject(200, body, "missing its core snapshot")

        core = {"reserved_bytes": 0, "stored_bytes": 51, "disk_bytes_max": 1024}
        invalid_cores: list[object] = [None, {}]
        invalid_values: tuple[object, ...] = (None, True, False, 1.5, "51", [], {})
        for field in core:
            invalid_cores.append({name: value for name, value in core.items() if name != field})
            invalid_cores.extend({**core, field: value} for value in invalid_values)
        for invalid_core in invalid_cores:
            reject(200, json.dumps({"core": invalid_core}).encode(), "invalid byte counters")
