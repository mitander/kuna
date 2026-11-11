"""Challenge the finite baseline's work inventory and live byte observations without sockets."""

import copy
import hashlib
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from kuna_tooling.benchmark_evidence import verify_standalone
from kuna_tooling.benchmark_standalone import Operation, Value, Window, require_store
from kuna_tooling.benchmark_workload import ResponseObservation
from kuna_tooling.evidence_json import records
from kuna_tooling.protected_access import ProtectedNginx


def expected_key(index: int) -> str:
    return hashlib.sha256(f"standalone-v1/{index}".encode()).hexdigest()


def observations() -> list[dict[str, object]]:
    operations: list[dict[str, object]] = []

    def append(phase: str, method: str, identity: int, size: int, version: int = 0) -> None:
        operations.append(
            {
                "phase": phase,
                "method": method,
                "body_bytes": size,
                "key": expected_key(identity),
                "version": version,
                "status": 201 if method == "PUT" else 200,
                "outcome": "success",
                "elapsed_ms": 100,
            }
        )

    for index, size in enumerate([8388608] * 112 + [1048576] * 96 + [65536] * 16 + [4096] * 16):
        append("populate", "PUT", index, size)
    recent = [(237, 4096), (238, 4096)]
    for index in range(64):
        phase = "mixed-1" if index < 32 else "mixed-4"
        for identity, size in recent[-2:]:
            append(phase, "GET", identity, size)
        new_size = (4096, 65536, 1048576, 8388608)[index % 4]
        append(phase, "PUT", 1000 + index, new_size)
        append(phase, "PUT", 239, 4096, index + 1)
        append(phase, "GET", 1000 + index, new_size)
        append(phase, "GET", 239, 4096, index + 1)
        recent.append((1000 + index, new_size))
    for index in range(1048, 1064):
        append("retention", "GET", index, (4096, 65536, 1048576, 8388608)[index % 4])
    append("pinned", "PUT", 9000, 8388608)
    append("pinned", "PUT", 9000, 8388608, 1)
    append("pinned", "GET", 9000, 8388608, 1)
    for index in range(1048, 1064):
        append("recovered", "GET", index, (4096, 65536, 1048576, 8388608)[index % 4])
    population: dict[str, object] = {
        "objects": {expected_key(index): None for index in range(240)},
        "body_bytes": 1041301504,
        "charged_bytes": 1041313024,
    }
    return [
        {
            "operations": copy.deepcopy(operations),
            "retired": True,
            "populated": population,
            "before_restart": {"retained": "literal independent inventory"},
            "after_restart": {"retained": "literal independent inventory"},
            "recovery_seconds": 1,
            "cleanup": {"seconds": 0.1},
            "pinned": {"old_body_bytes": 8388608, "old_exact": True},
            "operator_ms": 100,
            "captures": {
                phase: {
                    "kuna": {"VmHWM_bytes": 16777216},
                    "nginx": {"VmHWM_bytes": 16777216},
                    "available_bytes": 2147483648,
                    "available_inodes": 2000,
                }
                for phase in ("initial", "populated", "mixed-1", "mixed-4", "settled", "recovered")
            },
        }
        for _ in range(2)
    ]


class StandaloneBaselineTests(unittest.TestCase):
    def test_missing_wrong_and_unretired_work_cannot_complete(self) -> None:
        healthy = observations()
        verify_standalone(healthy)
        cases: tuple[tuple[str, object], ...] = (
            ("operations", []),
            ("retired", False),
            ("after_restart", {}),
            ("recovery_seconds", 31),
            ("cleanup", {"seconds": 6}),
            ("operator_ms", 2001),
            ("pinned", {"old_body_bytes": 8388608, "old_exact": False}),
            ("captures", {}),
        )
        for field, replacement in cases:
            with self.subTest(field=field), self.assertRaises(ValueError):
                verify_standalone([{**healthy[0], field: replacement}, healthy[1]])

    def test_matching_counts_do_not_hide_reused_new_keys_or_wrong_retention(self) -> None:
        for index in (0, 242, 624, 643):
            with self.subTest(index=index), self.assertRaisesRegex(ValueError, "inventory differs"):
                changed = observations()
                records(changed[0]["operations"])[index]["key"] = "0" * 64
                verify_standalone(changed)

    def test_mixed_sizes_get_keys_and_versions_are_independent_requirements(self) -> None:
        for field, replacement in (("body_bytes", 4096), ("key", "0" * 64), ("version", 99)):
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(ValueError, "mixed key/version/size"),
            ):
                changed = observations()
                # The first round's 64-KiB new GET is operation 250, not an incidental counter.
                records(changed[0]["operations"])[250][field] = replacement
                verify_standalone(changed)

    def test_wrong_length_and_same_length_wrong_bytes_fail_the_live_window(self) -> None:
        value = Value(1, 4)
        proxy = Mock(spec=ProtectedNginx)
        for body in (b"", b"xxxx"):
            operations: list[Operation] = []
            with (
                self.subTest(body=body),
                patch(
                    "kuna_tooling.benchmark_standalone.request_with_deadline",
                    return_value=ResponseObservation(200, len(body), hashlib.sha256(body).digest()),
                ),
                self.assertRaisesRegex(RuntimeError, "required successful work"),
            ):
                Window(proxy, "retention", time.monotonic() + 5, operations).batch(
                    [("GET", value)], 1
                )
            self.assertEqual(operations[0]["outcome"], "error")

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
