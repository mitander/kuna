"""Challenge live client expectations with small facts, not serialized campaign replicas."""

import os
import subprocess
import sys
import unittest
from copy import deepcopy
from pathlib import Path

from kuna_tooling.client.evidence import (
    require_output,
    verify_faults,
    verify_reader,
    verify_startup,
    verify_workers,
    verify_writer,
)
from kuna_tooling.client.records import ProbeResult
from kuna_tooling.evidence_json import object_record


def build(name: str, *, worker: str = "a", hits: int = 0, errors: int = 0) -> dict[str, object]:
    return {
        "name": name,
        "exit_code": 0,
        "argv": ["cargo", "build", "--locked", "--offline", "-j", "4", "--bin", "rg"],
        "binary_sha256": worker * 64,
        "artifact_manifest": {
            f"debug/deps/{prefix}{index}{suffix}": worker * 64
            for prefix, suffix, count in (
                ("lib", ".rlib", 33),
                ("lib", ".rmeta", 33),
                ("", ".d", 34),
            )
            for index in range(count)
        },
        "stats": {
            "stats": {
                "cache_hits": {"counts": {"Rust": hits}},
                "cache_misses": {"counts": {"Rust": 33 - hits}},
                "cache_writes": 33 - hits - errors,
                "cache_write_errors": errors,
            }
        },
    }


def startup_trace(status: int = 201) -> list[dict[str, object]]:
    return [
        {
            "phase": "simultaneous-probe-startup",
            "path": "/rust-ci/v1/.sccache_check",
            "method": method,
            "status": 200 if method == "GET" else status,
            "request_bytes": 5,
            "request_sha256": "c" * 64,
        }
        for method in ("GET", "PUT")
    ]


def writer_builds() -> list[dict[str, object]]:
    return [
        build(name, hits=33 if name in ("warm", "crash-restart") else 0)
        for name in ("uncached-clean", "populate", "warm", "crash-restart", "empty-restart")
    ]


def writer_fault_history() -> tuple[list[dict[str, object]], ProbeResult, dict[str, object]]:
    uncached_reference: ProbeResult = {
        "argv": ["rustc", "cache_probe.rs"],
        "exit_code": 0,
        "seconds": 0.0,
        "artifact_sha256": "c" * 64,
        "artifact_manifest": {"libcache_probe.rlib": "c" * 64, "cache_probe.d": "d" * 64},
    }
    probes: dict[str, dict[str, object]] = {}
    for name, hits, misses, writes, write_errors in (
        ("interrupted", 0, 1, 0, 1),
        ("repaired", 0, 1, 1, 0),
        ("probe-warm", 1, 0, 0, 0),
        ("invalid-source", 0, 1, 0, 0),
        ("unavailable-runtime", 0, 1, 0, 0),
        ("unavailable-startup", 0, 1, 0, 0),
    ):
        probes[name] = {
            "name": name,
            **deepcopy(uncached_reference),
            "stats": {
                "stats": {
                    "cache_hits": {"counts": {"Rust": hits}},
                    "cache_write_errors": write_errors,
                    "cache_misses": {"counts": {"Rust": misses}},
                    "cache_writes": writes,
                }
            },
        }
    probes["invalid-source"].update(
        exit_code=1, artifact_sha256=None, artifact_manifest={"cache_probe.d": "d" * 64}
    )
    probes["unavailable-startup"]["exit_code"] = 1
    records = [*writer_builds(), *probes.values()]
    fault: dict[str, object] = {
        "fault": "interrupted_upstream_put",
        "method": "PUT",
        "phase": "interrupted",
        "forwarded_bytes": 1,
        "private_prefix_bytes": 1,
        "private_retirement_ns": 250_000,
        "path": "/incomplete",
        "request_bytes": 2,
    }
    return records, uncached_reference, fault


class ClientObservationTests(unittest.TestCase):
    def test_client_evidence_import_does_not_load_producers(self) -> None:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; import kuna_tooling.client.evidence; "
                "unexpected = {'kuna_tooling.client.journey', 'kuna_tooling.client.ripgrep', "
                "'kuna_tooling.client.compiler_probe', 'kuna_tooling.client.fixture', "
                "'kuna_tooling.client.sccache', 'kuna_tooling.client.records'} & sys.modules.keys(); "
                "raise SystemExit(str(unexpected) if unexpected else 0)",
            ],
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_writer_requires_all_builds_and_worker_local_nonempty_artifacts(self) -> None:
        healthy = writer_builds()
        verify_writer(healthy)
        for index in range(5):
            with self.subTest(missing=index), self.assertRaisesRegex(ValueError, "inventory"):
                verify_writer(healthy[:index] + healthy[index + 1 :])
        for defect in (
            "empty",
            "wrong-binary",
            "wrong-artifact",
            "missing-metadata",
            "failed-command",
        ):
            records = deepcopy(healthy)
            if defect == "empty":
                for record in records:
                    record["artifact_manifest"] = {}
            elif defect == "wrong-binary":
                records[2]["binary_sha256"] = "b" * 64
            elif defect == "wrong-artifact":
                object_record(records[2]["artifact_manifest"])["debug/deps/lib0.rlib"] = "b" * 64
            elif defect == "missing-metadata":
                del object_record(records[2]["artifact_manifest"])["debug/deps/lib0.rmeta"]
            else:
                records[2]["exit_code"] = 1
            with self.subTest(defect=defect), self.assertRaises(ValueError):
                verify_writer(records)
        with self.assertRaisesRegex(ValueError, "this worker"):
            require_output(build("warm", worker="b"), healthy[0])

    def test_writer_checks_population_restart_and_strict_writes(self) -> None:
        for index in range(1, 5):
            for change in ("hit", "write-error", "unsettled-write"):
                records = writer_builds()
                counters = object_record(object_record(records[index]["stats"])["stats"])
                if change == "hit":
                    counters["cache_hits"] = {"counts": {"Rust": 1}}
                elif change == "write-error":
                    counters["cache_write_errors"] = 1
                else:
                    counters["cache_writes"] = 1
                with self.subTest(index=index, change=change), self.assertRaises(ValueError):
                    verify_writer(records)

    def test_worker_paths_source_and_compiler_environment_are_independent_expectations(
        self,
    ) -> None:
        layouts: list[dict[str, object]] = [
            {
                "source_root": f"/{worker}/source",
                "target": f"/{worker}/target",
                "client_socket": f"/{worker}/socket",
                "client_configuration": f"/{worker}/config",
                "source_commit": "e89fff89ac9af12e8d4ce9d5fd07beb408ca730f",
                "lockfile_sha256": "7a7d39cda8a03930e578f1dbb724e055771901842eca239e03b01e19da946a64",
                "environment": {
                    "RUSTFLAGS": None,
                    "CARGO_ENCODED_RUSTFLAGS": None,
                    "CARGO_INCREMENTAL": "0",
                    "RUSTUP_TOOLCHAIN": "1.98.0",
                },
            }
            for worker in ("a", "b")
        ]
        verify_workers(layouts)
        for field in ("source_root", "target", "client_socket", "client_configuration"):
            changed = deepcopy(layouts)
            changed[1][field] = changed[0][field]
            with self.subTest(field=field), self.assertRaises(ValueError):
                verify_workers(changed)
        for field, value in (
            ("source_commit", "different"),
            ("lockfile_sha256", "a" * 64),
            (
                "environment",
                {
                    "RUSTFLAGS": "--cfg=changed",
                    "CARGO_ENCODED_RUSTFLAGS": None,
                    "CARGO_INCREMENTAL": "0",
                    "RUSTUP_TOOLCHAIN": "1.98.0",
                },
            ),
        ):
            changed = deepcopy(layouts)
            changed[0][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                verify_workers(changed)

    def test_startup_requires_both_workers_actual_get_and_put(self) -> None:
        verify_startup([startup_trace(), startup_trace()])
        for worker in (0, 1):
            for missing in ("GET", "PUT", "both"):
                traces = [startup_trace(), startup_trace()]
                traces[worker] = [
                    record
                    for record in traces[worker]
                    if record["method"] != missing and missing != "both"
                ]
                with (
                    self.subTest(worker=worker, missing=missing),
                    self.assertRaisesRegex(ValueError, "simultaneous"),
                ):
                    verify_startup(traces)
        for method, status in (("GET", 503), ("PUT", 403), ("PUT", 500)):
            traces = [startup_trace(), startup_trace()]
            next(record for record in traces[1] if record["method"] == method)["status"] = status
            with self.subTest(method=method, status=status), self.assertRaises(ValueError):
                verify_startup(traces)

    def test_conflict_needs_other_workers_matching_publication_in_this_pair(self) -> None:
        for worker in (0, 1):
            traces = [startup_trace(), startup_trace()]
            traces[worker][1]["status"] = 409
            verify_startup(traces)
            other = 1 - worker
            for change in (
                {"status": 409},
                {"request_sha256": "d" * 64},
                {"request_bytes": 6},
                {"phase": "earlier-startup"},
            ):
                changed = deepcopy(traces)
                changed[other][1].update(change)
                with self.subTest(worker=worker, change=change), self.assertRaises(ValueError):
                    verify_startup(changed)
        traces = [startup_trace(409), startup_trace(409)]
        traces[0].append({**traces[0][1], "status": 201})
        with self.assertRaisesRegex(ValueError, "matching successful"):
            verify_startup(traces)

    def test_faults_use_uncached_probe_not_mutual_agreement_and_reject_invalid_output(self) -> None:
        records, uncached_reference, fault = writer_fault_history()
        verify_faults(records, uncached_reference, [fault], b"error[E0425]")

        for change in (
            {"exit_code": 0},
            {"artifact_sha256": "c" * 64},
            {"artifact_manifest": {"lib.rmeta": "c" * 64}},
            {"stats": {"stats": {"cache_hits": {"counts": {"Rust": 1}}}}},
        ):
            changed = deepcopy(records)
            invalid_source = next(
                record for record in changed if record["name"] == "invalid-source"
            )
            invalid_source.update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                verify_faults(changed, uncached_reference, [fault], b"error[E0425]")

        changed = deepcopy(records)
        for record in changed:
            if record["name"] in ("interrupted", "repaired", "probe-warm", "unavailable-runtime"):
                record["artifact_sha256"] = "e" * 64
        with self.assertRaisesRegex(ValueError, "uncached control"):
            verify_faults(changed, uncached_reference, [fault], b"error[E0425]")

        changed_reference = {
            **uncached_reference,
            "artifact_manifest": {
                "libcache_probe.rlib": "c" * 64,
                "cache_probe.d": "e" * 64,
            },
        }
        with self.assertRaisesRegex(ValueError, "uncached control"):
            verify_faults(records, changed_reference, [fault], b"error[E0425]")

        for observed_bytes in (None, 0, 2, True):
            sender_only = fault.copy()
            if observed_bytes is None:
                del sender_only["private_prefix_bytes"]
            else:
                sender_only["private_prefix_bytes"] = observed_bytes
            with self.subTest(private_prefix_bytes=observed_bytes), self.assertRaises(ValueError):
                verify_faults(records, uncached_reference, [sender_only], b"E0425")

        for elapsed_ns in (None, -1, 2_000_000_001):
            with self.subTest(elapsed_ns=elapsed_ns), self.assertRaises(ValueError):
                verify_faults(
                    records,
                    uncached_reference,
                    [{**fault, "private_retirement_ns": elapsed_ns}],
                    b"E0425",
                )

        for observed, log in (([], b"E0425"), ([fault], b"backend error")):
            with self.assertRaises(ValueError):
                verify_faults(records, uncached_reference, observed, log)
        with self.assertRaisesRegex(ValueError, "inventory"):
            verify_faults(records[:-1], uncached_reference, [fault], b"E0425")

    def test_reader_exception_does_not_relax_writers_or_allow_changed_artifacts(self) -> None:
        records = [
            build("reader-warm", hits=33),
            build("reader-miss-control", worker="b"),
            build("reader-miss", worker="b", errors=33),
        ]
        verify_reader(records, build("writer-reference"))
        records[2] = build("reader-miss", worker="a", errors=33)
        with self.assertRaisesRegex(ValueError, "uncached control"):
            verify_reader(records, build("writer-reference"))
        records[2] = build("reader-miss", worker="b", errors=32)
        with self.assertRaises(ValueError):
            verify_reader(records, build("writer-reference"))
        writer = writer_builds()
        writer[1] = build("populate", errors=33)
        with self.assertRaises(ValueError):
            verify_writer(writer)


if __name__ == "__main__":
    unittest.main()
