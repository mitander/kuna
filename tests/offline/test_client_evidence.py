"""Challenge acceptance with missing work, local rebuilds and wrong compiler outputs."""

import unittest
from unittest.mock import patch

from kuna_tooling.client.evidence import verify_plain, verify_protected
from kuna_tooling.evidence_json import object_record


def stats(hits: int, misses: int, writes: int, errors: int) -> dict[str, object]:
    return {
        "stats": {
            "cache_hits": {"counts": {"Rust": hits}},
            "cache_misses": {"counts": {"Rust": misses}},
            "cache_errors": {"counts": {}},
            "cache_read_errors": 0,
            "cache_timeouts": 0,
            "forced_recaches": 0,
            "cache_writes": writes,
            "cache_write_errors": errors,
        }
    }


def reference() -> dict[str, object]:
    return {
        "name": "uncached-clean",
        "exit_code": 0,
        "wrapper": "",
        "rustflags": None,
        "argv": ["cargo", "build", "--locked", "--offline", "-j", "4", "--bin", "rg"],
        "binary_sha256": "a" * 64,
        "artifact_manifest": {
            f"debug/deps/{index}{suffix}": "a" * 64
            for suffix, count in ((".rlib", 33), (".rmeta", 33), (".d", 34))
            for index in range(count)
        },
    }


class ClientObservationTests(unittest.TestCase):
    def test_correct_bytes_alone_cannot_establish_reuse(self) -> None:
        control = reference()
        cached = dict(control, wrapper="sccache", username=None, read_only=False)
        populate = dict(cached, name="populate", stats=stats(0, 33, 33, 0))
        warm = dict(cached, name="warm", stats=stats(33, 0, 0, 0))
        builds = [control, populate, warm]
        verify_plain(builds)
        with self.assertRaisesRegex(ValueError, "missing client build"):
            verify_plain(builds[:-1])
        for change in (
            {"stats": stats(0, 33, 33, 0)},
            {"exit_code": 17},
            {"binary_sha256": "b" * 64},
            {
                "artifact_manifest": {
                    **object_record(control["artifact_manifest"]),
                    "debug/deps/0.d": "b" * 64,
                }
            },
        ):
            with (
                self.subTest(change=list(change)),
                patch.dict(warm, change),
                self.assertRaisesRegex(ValueError, "warm"),
            ):
                verify_plain(builds)
        with (
            patch.dict(control, wrapper="sccache"),
            self.assertRaisesRegex(ValueError, "cached reference"),
        ):
            verify_plain(builds)
        # All three records share this incomplete inventory.
        artifacts = object_record(control["artifact_manifest"])
        del artifacts["debug/deps/0.rmeta"]
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "artifact inventory"):
                verify_plain(builds)
            artifacts.clear()

    def test_reader_requires_its_own_role_changed_control_and_no_writes(self) -> None:
        control = reference()
        writer = dict(
            control,
            name="populate",
            wrapper="sccache",
            username="writer",
            read_only=False,
            stats=stats(0, 33, 33, 0),
        )
        warm = dict(
            writer, name="reader-warm", username="reader", read_only=True, stats=stats(33, 0, 0, 0)
        )
        changed = dict(
            reference(), name="reader-miss-control", rustflags="--cfg=access_reader_miss"
        )
        object_record(changed["artifact_manifest"])["debug/deps/0.d"] = "c" * 64
        miss = dict(
            changed,
            name="reader-miss",
            wrapper="sccache",
            username="reader",
            read_only=True,
            stats=stats(0, 33, 0, 33),
        )
        reader = [warm, changed, miss]
        verify_protected([control, writer], reader)
        counters = object_record(object_record(miss["stats"])["stats"])
        for fault in (
            {"cache_errors": {"counts": {"Rust": 1}}},
            {"cache_read_errors": 1},
            {"cache_timeouts": 1},
            {"forced_recaches": 1},
        ):
            with patch.dict(counters, fault), self.assertRaisesRegex(ValueError, "cache lookup"):
                verify_protected([control, writer], reader)

        for build, change in (
            (writer, {"stats": stats(0, 33, 0, 33)}),
            (warm, {"username": "writer"}),
            (warm, {"stats": stats(33, 1, 0, 1)}),
            (miss, {"read_only": False}),
            (miss, {"stats": stats(0, 33, 1, 32)}),
            (miss, {"artifact_manifest": control["artifact_manifest"]}),
        ):
            with (
                self.subTest(build=build["name"], change=list(change)),
                patch.dict(build, change),
                self.assertRaises(ValueError),
            ):
                verify_protected([control, writer], reader)
