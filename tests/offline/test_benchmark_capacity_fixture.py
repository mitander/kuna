"""Challenge live capacity byte observations without sockets."""

import hashlib
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from kuna_tooling.benchmark_capacity_fixture import Operation, Value, Window, require_store
from kuna_tooling.http_wire import ResponseObservation
from kuna_tooling.protected_access import ProtectedNginx


class CapacityFixtureTests(unittest.TestCase):
    def test_wrong_length_and_same_length_wrong_bytes_fail_the_live_window(self) -> None:
        value = Value(1, 4)
        proxy = Mock(spec=ProtectedNginx)
        for body in (b"", b"xxxx"):
            completed_operations: list[Operation] = []
            response = ResponseObservation(200, len(body), hashlib.sha256(body).digest())
            with (
                self.subTest(body=body),
                patch(
                    "kuna_tooling.benchmark_capacity_fixture.request_with_deadline",
                    return_value=response,
                ),
            ):
                campaign_deadline_at_seconds = time.monotonic() + 5
                window = Window(
                    proxy, "retention", campaign_deadline_at_seconds, completed_operations
                )

                with self.assertRaisesRegex(RuntimeError, "required successful work"):
                    window.batch([("GET", value)], 1)
                self.assertEqual(completed_operations[0]["outcome"], "error")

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
