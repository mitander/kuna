"""Challenge live client expectations with small facts, not serialized campaign replicas."""

import unittest
from copy import deepcopy
from unittest.mock import patch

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

from offline.import_isolation import assert_import_isolated


def _counts(hits: int, misses: int, writes: int, errors: int) -> dict[str, object]:
    return {
        "cache_hits": {"counts": {"Rust": hits}},
        "cache_misses": {"counts": {"Rust": misses}},
        "cache_writes": writes,
        "cache_write_errors": errors,
    }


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
        "stats": {"stats": _counts(hits, 33 - hits, 33 - hits - errors, errors)},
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
        build("uncached-clean"),
        build("populate"),
        build("warm", hits=33),
        build("crash-restart", hits=33),
        build("empty-restart"),
    ]


def reader_builds() -> list[dict[str, object]]:
    return [
        build("reader-warm", hits=33),
        build("reader-miss-control", worker="b"),
        build("reader-miss", worker="b", errors=33),
    ]


def writer_fault_history() -> tuple[list[dict[str, object]], ProbeResult]:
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
            "stats": {"stats": _counts(hits, misses, writes, write_errors)},
        }
    probes["invalid-source"].update(
        exit_code=1, artifact_sha256=None, artifact_manifest={"cache_probe.d": "d" * 64}
    )
    probes["unavailable-startup"]["exit_code"] = 1
    return [*writer_builds(), *probes.values()], uncached_reference


def repair_trace() -> list[dict[str, object]]:
    path = "/rust-ci/v1/a/a/a/" + "a" * 64
    return [
        {
            "request_number": 3,
            "path": path,
            "phase": "interrupted",
            "method": "PUT",
            "status": None,
            "fault": "interrupted_upstream_put",
            "forwarded_bytes": 1,
            "private_prefix_bytes": 1,
            "private_retirement_ns": 250_000,
            "request_bytes": 2,
            "request_sha256": "b" * 64,
        },
        {"request_number": 5, "path": path, "phase": "repaired", "method": "GET", "status": 404},
        {
            "request_number": 7,
            "path": path,
            "phase": "repaired",
            "method": "PUT",
            "status": 201,
            "request_bytes": 3,
            "request_sha256": "c" * 64,
        },
        {
            "request_number": 9,
            "path": path,
            "phase": "probe-warm",
            "method": "GET",
            "status": 200,
            "response_bytes": 3,
            "response_sha256": "c" * 64,
        },
    ]


class ClientObservationTests(unittest.TestCase):
    def test_client_evidence_import_does_not_load_producers(self) -> None:
        assert_import_isolated(
            "import kuna_tooling.client.evidence",
            forbidden={
                "kuna_tooling.client.journey",
                "kuna_tooling.client.ripgrep",
                "kuna_tooling.client.compiler_probe",
                "kuna_tooling.client.fixture",
                "kuna_tooling.client.sccache",
                "kuna_tooling.client.records",
            },
        )

    def test_writer_requires_all_builds_and_worker_local_nonempty_artifacts(self) -> None:
        healthy = writer_builds()
        verify_writer(healthy)
        for index, record in enumerate(healthy):
            with (
                self.subTest(missing=record["name"]),
                self.assertRaisesRegex(ValueError, "writer build inventory"),
            ):
                verify_writer(healthy[:index] + healthy[index + 1 :])

        empty = writer_builds()
        for record in empty:
            record["artifact_manifest"] = {}
        with self.assertRaisesRegex(ValueError, "artifact inventory"):
            verify_writer(empty)
        with self.assertRaisesRegex(ValueError, "this worker"):
            require_output(build("warm", worker="b"), healthy[0])

    def test_writer_rejects_failed_or_changed_warm_outputs(self) -> None:
        def reject_warm(**changes: object) -> None:
            records = writer_builds()
            records[2].update(changes)
            with self.assertRaisesRegex(ValueError, "uncached control"):
                verify_writer(records)

        reject_warm(exit_code=1)
        reject_warm(binary_sha256="b" * 64)

        artifacts = object_record(build("warm")["artifact_manifest"])
        reject_warm(artifact_manifest={**artifacts, "debug/deps/lib0.rlib": "b" * 64})
        del artifacts["debug/deps/lib0.rmeta"]
        reject_warm(artifact_manifest=artifacts)

    def test_writer_checks_population_restart_and_strict_writes(self) -> None:
        for index in range(1, 5):
            for change in (
                # Separate wrong reuse with balanced totals from missing or extra compilations.
                _counts(hits=1, misses=32, writes=32, errors=0),
                {"cache_misses": {"counts": {"Rust": 1}}, "cache_writes": 1},
                {"cache_hits": {"counts": {"Rust": 1}}},
                {"cache_write_errors": 1},
                {"cache_writes": 1},
            ):
                records = writer_builds()
                record = records[index]
                counters = object_record(object_record(record["stats"])["stats"])
                counters.update(change)
                with (
                    self.subTest(build=record["name"], change=change),
                    self.assertRaisesRegex(ValueError, "hit/write control"),
                ):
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
        peer = startup_trace()
        peer.append({**peer[0], "method": "PROPFIND", "path": "/rust-ci/v1/"})
        verify_startup([startup_trace(), peer])
        for request in (
            {**peer[0], "phase": "earlier-startup"},
            {**peer[0], "path": "/rust-ci/v1/a/a/a/" + "a" * 64},
            repair_trace()[0],
        ):
            with self.subTest(request=request), self.assertRaisesRegex(ValueError, "startup-only"):
                verify_startup([startup_trace(), [*peer, request]])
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
        records, uncached_reference = writer_fault_history()
        trace = repair_trace()
        verify_faults(records, uncached_reference, trace, b"error[E0425]")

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
                verify_faults(changed, uncached_reference, trace, b"error[E0425]")

        changed = deepcopy(records)
        for record in changed:
            if record["name"] in ("interrupted", "repaired", "probe-warm", "unavailable-runtime"):
                record["artifact_sha256"] = "e" * 64
        with self.assertRaisesRegex(ValueError, "uncached control"):
            verify_faults(changed, uncached_reference, trace, b"error[E0425]")

        changed_reference = {
            **uncached_reference,
            "artifact_manifest": {
                "libcache_probe.rlib": "c" * 64,
                "cache_probe.d": "e" * 64,
            },
        }
        with self.assertRaisesRegex(ValueError, "uncached control"):
            verify_faults(records, changed_reference, trace, b"error[E0425]")

        with self.assertRaisesRegex(ValueError, "invalid source"):
            verify_faults(records, uncached_reference, trace, b"backend error")
        with self.assertRaisesRegex(ValueError, "inventory"):
            verify_faults(records[:-1], uncached_reference, trace, b"E0425")

    def test_interruption_requires_physical_prefix_and_timely_retirement(self) -> None:
        records, reference = writer_fault_history()
        fault, *repair = repair_trace()
        for observed_bytes in (None, 0, 2, True):
            sender_only = fault.copy()
            if observed_bytes is None:
                del sender_only["private_prefix_bytes"]
            else:
                sender_only["private_prefix_bytes"] = observed_bytes
            with self.subTest(private_prefix_bytes=observed_bytes), self.assertRaises(ValueError):
                verify_faults(records, reference, [sender_only, *repair], b"E0425")

        for elapsed_ns in (None, -1, 2_000_000_001):
            late = {**fault, "private_retirement_ns": elapsed_ns}
            with self.subTest(elapsed_ns=elapsed_ns), self.assertRaises(ValueError):
                verify_faults(records, reference, [late, *repair], b"E0425")

    def test_repair_requires_all_transfers_on_one_canonical_key(self) -> None:
        records, reference = writer_fault_history()
        trace = repair_trace()
        for event in trace:
            missing = [other for other in trace if other is not event]
            with self.subTest(missing=event), self.assertRaises(ValueError):
                verify_faults(records, reference, missing, b"E0425")
            with (
                self.subTest(wrong_key=event),
                patch.dict(event, path="/rust-ci/v1/b/b/b/" + "b" * 64),
                self.assertRaisesRegex(ValueError, "repair"),
            ):
                verify_faults(records, reference, trace, b"E0425")

        for path in ("/incomplete", "/rust-ci/v1/a/b/c/" + "a" * 64, "/rust-ci/v1/a/a/a/aaa"):
            malformed = [{**event, "path": path} for event in trace]
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "object path"):
                verify_faults(records, reference, malformed, b"E0425")

    def test_repair_follows_request_order_not_handler_completion_order(self) -> None:
        records, reference = writer_fault_history()
        fault, miss, publication, warm = repair_trace()
        startup = {**startup_trace()[1], "phase": "repaired-startup"}
        discovery = {"phase": "repaired", "method": "PROPFIND", "path": "/rust-ci/v1/"}
        first_miss = {**miss, "phase": "interrupted", "request_number": 1}
        observed = [first_miss, fault, startup, discovery, publication, miss, warm]
        verify_faults(records, reference, observed, b"E0425")

        for event, change in (
            (miss, {"status": 200}),
            (publication, {"status": 409}),
            (warm, {"status": 404}),
            (publication, {"request_number": 4}),
            (publication, {"request_number": miss["request_number"]}),
        ):
            with (
                self.subTest(change=change),
                patch.dict(event, change),
                self.assertRaisesRegex(ValueError, "repair"),
            ):
                verify_faults(records, reference, observed, b"E0425")

    def test_warm_download_must_match_repair_not_interrupted_archive(self) -> None:
        records, reference = writer_fault_history()
        fault, miss, publication, warm = repair_trace()
        for change in ({"response_sha256": fault["request_sha256"]}, {"response_bytes": 2}):
            trace = [fault, miss, publication, {**warm, **change}]
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "archive"):
                verify_faults(records, reference, trace, b"E0425")

    def test_full_warm_hits_do_not_excuse_an_extra_reader_miss(self) -> None:
        records = reader_builds()
        warm = object_record(object_record(records[0]["stats"])["stats"])
        warm["cache_misses"] = {"counts": {"Rust": 1}}
        with self.assertRaisesRegex(ValueError, "read-only counters"):
            verify_reader(records, build("writer-reference"))

    def test_reader_exception_does_not_relax_writers_or_allow_changed_artifacts(self) -> None:
        records = reader_builds()
        verify_reader(records, build("writer-reference"))
        for index in range(len(records)):
            with self.subTest(missing=index), self.assertRaisesRegex(ValueError, "inventory"):
                verify_reader(records[:index] + records[index + 1 :], build("writer-reference"))
        with self.assertRaisesRegex(ValueError, "uncached control"):
            verify_reader(records, build("writer-reference", worker="b"))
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
