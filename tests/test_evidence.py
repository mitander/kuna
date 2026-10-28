"""Test evidence verification with independent saved files, without Linux lanes or clients."""

import hashlib
import io
import json
import os
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from kuna_tooling.evidence_json import (
    array,
    object_record,
    text,
)
from kuna_tooling.evidence_json import (
    records as object_records,
)
from kuna_tooling.history_inputs import build_history
from kuna_tooling.verify_evidence import EvidenceFiles, LaneReport, main, verify, verify_assembled


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class EvidenceTests(unittest.TestCase):
    def setUp(self) -> None:
        cleanup = ExitStack()
        self.addCleanup(cleanup.close)
        self.directory = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        self.source = self.directory / "source"
        self.artifacts = self.directory / "artifacts"
        self.artifacts.mkdir()

        self.inputs = {
            path: (path + " contents\n").encode()
            for path in [
                "Cargo.toml",
                "Cargo.lock",
                "rust-toolchain.toml",
                "rustfmt.toml",
                "rustfmt-nightly.toml",
                "dprint.json",
                "ruff.toml",
                ".cargo/config.toml",
                ".cargo/mutants.toml",
                ".coveragerc",
                "xtask/Cargo.toml",
                "xtask/dprint-exec.json",
                "crates/kuna-server/Cargo.toml",
                "crates/kuna-server/src/main.rs",
                "crates/kuna-server/src/main/extra.rs",
                "tests/fixture.py",
            ]
        }
        self.inputs["pyrightconfig.json"] = b'{"typeCheckingMode":"strict"}\n'
        self.inputs["crates/kuna-server/src/snapshots/cancel_reuse.json"] = (
            b'{"schema_version":1,"cancelled":{"event_position":3,"reserved_bytes":0,"stored_bytes":58},'
            b'"reused_generation":2,"stale_accepted":false,"complete":{"event_position":10,'
            b'"reserved_bytes":0,"stored_bytes":68,"stale_count":1}}'
        )

        for relative_path, source_bytes in self.inputs.items():
            path = self.source / relative_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(source_bytes)

        manifest_bytes = "".join(
            f"{sha256(source_bytes)}  {relative_path}\n"
            for relative_path, source_bytes in sorted(self.inputs.items())
        ).encode()
        self.source_sha256 = sha256(manifest_bytes)
        replay_hasher = hashlib.sha256()

        # Use the bookmark's path order, including a file and directory with the same name prefix.
        for relative_path in [
            ".cargo/config.toml",
            "Cargo.lock",
            "Cargo.toml",
            "crates/kuna-server/Cargo.toml",
            "crates/kuna-server/src/main/extra.rs",
            "crates/kuna-server/src/main.rs",
            "crates/kuna-server/src/snapshots/cancel_reuse.json",
            "dprint.json",
            "ruff.toml",
            "rust-toolchain.toml",
            "rustfmt-nightly.toml",
            "rustfmt.toml",
        ]:
            replay_hasher.update(
                relative_path.encode() + b"\0" + self.inputs[relative_path] + b"\0"
            )

        self.binary_sha256 = sha256(b"retained executable")
        self.write("source-sha256.txt", manifest_bytes)
        self.write("kuna", b"retained executable")
        self.write("binary-sha256.txt", f"{self.binary_sha256}  kuna\n".encode())

        cancelled_page: dict[str, object] = {
            "schema_version": 1,
            "event_position": 3,
            "reserved_bytes": 0,
            "stored_bytes": 58,
            "disk_bytes_max": 1024,
            "admission_rejection_count": 0,
            "stale_count": 0,
            "last_admission_failure": None,
            "uploads": [None] * 16,
            "readers": [None] * 16,
            "entries": [
                {"slot": slot, "generation": 0, "state": "free", "body_bytes": 0, "reader_count": 0}
                for slot in range(4)
            ]
            + [None] * 12,
            "next_slot": None,
            "transfers_truncated": False,
        }
        object_record(array(cancelled_page["entries"])[0]).update(
            generation=1, state="garbage", body_bytes=10
        )
        final_page = deepcopy(cancelled_page)
        final_page.update(event_position=10, stored_bytes=68, stale_count=1)
        object_record(array(final_page["entries"])[0])["state"] = "free"
        object_record(array(final_page["entries"])[1]).update(
            generation=1, state="live", body_bytes=20
        )

        self.replay: dict[str, object] = {
            "status": "passed",
            "bookmark": {
                "schema_version": 2,
                "source_sha256": replay_hasher.hexdigest(),
                "compiler_version": "rustc 1.98.0 (88d9e12ae 2026-08-18)",
                "target": "x86_64-unknown-linux-gnu",
                "config": {
                    "disk_bytes_max": 512,
                    "entries_max": 4,
                    "uploads_max": 2,
                    "readers_max": 2,
                },
                "initial_state": "two_complete_values_v1",
                "seed": 7,
                "event_prefix": 1000,
                "scheduler_version": 3,
                "debug_stage": "complete",
            },
            "simulation": {
                "signature": 2545200022758874430,
                "events": 1000,
                "coverage": 8191,
                "published_count": 4,
                "semantic_coverage": {
                    "cancel_with_pending_io": 1,
                    "stale_completion_after_reuse": 0,
                    "failed_publication": 0,
                    "replacement_with_pinned_reader": 0,
                    "metadata_exhaustion": 0,
                    "failed_write_after_partial": 0,
                },
            },
            "debug": {
                "schema_version": 1,
                "stage": "complete",
                "cancelled": cancelled_page,
                "reused": {"slot": 0, "generation": 2},
                "stale_accepted": False,
                "final": final_page,
            },
        }
        self.write_replays(self.replay)

    def write(self, name: str, data: bytes) -> None:
        path = self.artifacts / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def json(self, name: str, value: object) -> None:
        self.write(name, json.dumps(value).encode())

    def write_replays(self, capture: object) -> None:
        for name in ("replay.json", "replay-again.json"):
            self.json(name, capture)

    def read_json(self, name: str) -> object:
        return json.loads((self.artifacts / name).read_bytes())

    def read_record(self, name: str) -> dict[str, object]:
        return object_record(self.read_json(name))

    def read_records(self, name: str) -> list[dict[str, object]]:
        return object_records(self.read_json(name))

    def identity(self, name: str, configuration: dict[str, object]) -> None:
        if "mode" in configuration:
            configuration.update(build_jobs=4, incremental=False, backend_quota_bytes=1073741824)
        if "response_hashing" in configuration:
            configuration.update(transfer_quota_bytes=1073741824, pressure_quota_bytes=16777216)

        self.json(
            name,
            {
                "binary_sha256": self.binary_sha256,
                "source_manifest_sha256": self.source_sha256,
                "configuration": configuration,
                "configuration_sha256": sha256(json.dumps(configuration, sort_keys=True).encode()),
            },
        )

    def client(self, prefix: str = "", mode: str = "trace") -> None:
        baseline_build_names = [
            "uncached-clean",
            "populate",
            "warm",
            "crash-restart",
            "empty-restart",
        ]
        build_names = baseline_build_names + (
            []
            if mode == "direct"
            else [
                "interrupted",
                "repaired",
                "probe-warm",
                "invalid-source",
                "unavailable-runtime",
                "unavailable-startup",
            ]
        )
        probe_artifacts = {"libcache_probe.rlib": "b" * 64, "cache_probe.d": "c" * 64}
        if mode == "trace":
            self.json(
                prefix + "probe-reference.json",
                {"exit_code": 0, "artifact_sha256": "b" * 64, "artifact_manifest": probe_artifacts},
            )

        build_results: list[dict[str, object]] = []
        for name in build_names:
            hit_count = {"warm": 33, "crash-restart": 33, "probe-warm": 1}.get(name, 0)
            build_results.append(
                {
                    "name": name,
                    "exit_code": 1 if name in ("invalid-source", "unavailable-startup") else 0,
                    "mode": mode,
                    "binary_sha256": "a" * 64,
                    "artifact_sha256": None if name == "invalid-source" else "b" * 64,
                    "artifact_manifest": (
                        {"cache_probe.d": "c" * 64} if name == "invalid-source" else probe_artifacts
                    ),
                    "stats": {
                        "stats": {
                            "cache_hits": {"counts": {"Rust": hit_count}},
                            "cache_write_errors": 1 if name == "interrupted" else 0,
                        }
                    },
                }
            )
        self.json(prefix + "results.json", build_results)

        completion_marker = (
            {"completed": True, "mode": "direct"}
            if mode == "direct"
            else {
                "completed": True,
                "builds": 5,
                "fault": {
                    "fault": "interrupted_upstream_put",
                    "method": "PUT",
                    "phase": "interrupted",
                    "forwarded_bytes": 1,
                    "request_bytes": 2,
                },
            }
        )
        self.json(prefix + "client-completed.json", completion_marker)
        self.write(prefix + "invalid-source.log", b"error[E0425]: invalid source")

    def benchmark(self) -> None:
        self.identity("benchmark-identity.json", {"repetitions": 1, "response_hashing": True})
        self.json("benchmark-completed.json", {"completed": True, "repetitions": 1})

        # List fixture workloads here, not through the verifier under test.
        window_specs = [
            (method, size_bytes, concurrency, operation_count, False, False)
            for size_bytes, operation_count in [(4096, 64), (1048576, 32), (8388608, 16)]
            for concurrency in (1, 8)
            for method in ("PUT", "GET")
        ]
        window_specs += [
            ("PUT", 65536, 8, 128, False, False),
            ("GET", 65536, 8, 128, False, False),
            ("GET", 1048576, 1, 16, False, False),
            ("PUT", 65536, 8, 384, True, False),
            ("PUT", 65536, 8, 384, True, False),
            ("PUT", 65536, 8, 384, True, True),
        ]

        windows: list[dict[str, object]] = []
        for index, (
            method,
            size_bytes,
            concurrency,
            operation_count,
            pressure,
            inspection,
        ) in enumerate(window_specs):
            key_count = 16 if index in (12, 13) else operation_count
            window: dict[str, object] = {
                "method": method,
                "size_bytes": size_bytes,
                "concurrency": concurrency,
                "operations": operation_count,
                "pressure": pressure,
                "inspection": inspection,
                "offered": operation_count,
                "successful": operation_count,
                "rejected": 0,
                "admitted": {"confirmed": operation_count, "unknown": 0},
                "statuses": {"201" if method == "PUT" else "200": operation_count},
                "latency_ms": {
                    name: {"count": operation_count if name == "success" else 0}
                    for name in ["success", "rejection", "miss", "error", "timeout"]
                },
                "workload": {
                    "page_advice_files": 1 if index == 14 else 0,
                    "unique_keys": key_count,
                    "size_distribution": [{"body_bytes": size_bytes, "objects": key_count}],
                    "unique_body_bytes": size_bytes * key_count,
                    "retained_payload_bytes": size_bytes * key_count,
                    "expected_digest_bytes": key_count * 32,
                    "reused_operations": operation_count - key_count,
                    "first_offered_put_keys": key_count if method == "PUT" else 0,
                    "repeated_put_attempts": operation_count - key_count if method == "PUT" else 0,
                },
            }
            if index >= 16:
                window["comparison"] = "inspection_pair"
                window["initial_store"] = "empty"
            windows.append(window)

        self.json("bench-repeat-0/benchmark.json", windows)

    def history(self) -> None:
        history_inputs: list[dict[str, object]] = [
            {**asdict(build), "rustflags": build.rustflags} for build in build_history()
        ]
        self.assertEqual(len(history_inputs), 15)
        control_digests = {
            f"{object_record(item['revision'])['version']}-variant-{item['variant']}": sha256(
                json.dumps(item, sort_keys=True).encode()
            )
            for item in history_inputs
        }
        self.assertEqual(len(control_digests), 11)

        self.identity(
            "history/history-identity.json",
            {
                "repetitions": 1,
                "inputs": history_inputs,
                "quotas_bytes": [1073741824, 16777216],
                "metadata_entries": 256,
            },
        )
        self.json(
            "history/history-completed.json",
            {"schema_version": 1, "completed": True, "repetitions": 1, "distinct_keys": 257},
        )
        self.json(
            "history/controls/results.json",
            [
                {"name": name, "exit_code": 0, "binary_sha256": checksum}
                for name, checksum in control_digests.items()
            ],
        )

        for name, mode, quota_bytes in [
            ("reference", "trace", 1073741824),
            ("repeat-0-quota-1073741824", "direct", 1073741824),
            ("repeat-0-quota-16777216", "direct", 16777216),
        ]:
            prefix = "history/" + name + "/"
            self.json(
                prefix + "history-completed.json",
                {"completed": True, "mode": mode, "quota_bytes": quota_bytes},
            )
            steps: list[dict[str, object]] = []
            build_results: list[dict[str, object]] = []
            for index, item in enumerate(history_inputs):
                input_name = (
                    f"{object_record(item['revision'])['version']}-variant-{item['variant']}"
                )
                build_name = f"step-{index:02}-{input_name}"
                build_results.append(
                    {
                        "name": build_name,
                        "mode": mode,
                        "exit_code": 0,
                        "binary_sha256": control_digests[input_name],
                        "stats": {
                            "stats": {
                                "cache_hits": {"counts": {"Rust": 33}},
                                "cache_misses": {"counts": {"Rust": 0}},
                                "cache_write_errors": 0,
                            }
                        },
                    }
                )
                step: dict[str, object] = {
                    "build": build_name,
                    "store": {
                        "objects": {"0" * 64: {"body_bytes": 7, "sha256": "a" * 64}},
                        "probe": None,
                        "metadata_records": 1,
                        "body_bytes": 7,
                        "charged_bytes": 55,
                    },
                }
                if mode == "trace":
                    step["workload"] = {"offered_keys": [f"{n:064x}" for n in range(257)]}
                steps.append(step)

            self.json(prefix + "results.json", build_results)
            self.json(prefix + "history.json", steps)

    def reuse(self) -> None:
        configuration: dict[str, object] = {
            "build": ["cargo", "build", "--locked", "--offline", "-j", "4", "--bin", "rg"],
            "incremental": False,
            "rustflags": None,
            "cargo_encoded_rustflags": None,
            "normalization": "none",
            "key_prefix": "rust-ci/v1",
            "workers": [
                {
                    "source_root": f"/job/{worker}/ripgrep",
                    "source_commit": "e89fff89ac9af12e8d4ce9d5fd07beb408ca730f",
                    "lockfile_sha256": "7a7d39cda8a03930e578f1dbb724e055771901842eca239e03b01e19da946a64",
                    "environment": {
                        "RUSTFLAGS": None,
                        "CARGO_ENCODED_RUSTFLAGS": None,
                        "CARGO_INCREMENTAL": "0",
                        "RUSTUP_TOOLCHAIN": "1.98.0",
                    },
                    "target": f"/job/{worker}/target",
                    "client_socket": f"/run/{worker}.sock",
                    "client_configuration": f"/job/{worker}/config",
                }
                for worker in ("a", "b")
            ],
        }
        self.identity("reuse/identity.json", configuration)
        artifact_manifests = {
            worker: {
                f"debug/deps/{name}": worker * 64
                for name in (
                    *[f"libcrate{index}.rlib" for index in range(33)],
                    *[f"libcrate{index}.rmeta" for index in range(33)],
                    *[f"crate{index}.d" for index in range(34)],
                )
            }
            for worker in ("a", "b")
        }

        def stats(hit_count: int = 0, miss_count: int = 33) -> dict[str, object]:
            return {
                "stats": {
                    "cache_hits": {"counts": {"Rust": hit_count}},
                    "cache_misses": {"counts": {"Rust": miss_count}},
                    "cache_write_errors": 0,
                }
            }

        for worker, initial_build_name in (
            ("a", "populate"),
            ("b", "cross-root"),
        ):
            build_results: list[dict[str, object]] = [
                {
                    "name": name,
                    "exit_code": 0,
                    "seconds": 10.0,
                    "binary_sha256": worker * 64,
                    "artifact_manifest": artifact_manifests[worker],
                }
                for name in ("uncached-reference", initial_build_name, "same-root-warm")
            ]
            build_results[1]["stats"] = stats()
            build_results[2]["stats"] = stats(33, 0)

            probe_artifacts = {"libcache_probe.rlib": "c" * 64, "cache_probe.d": "d" * 64}
            self.json(
                f"reuse/{worker}/probe-reference.json",
                {"exit_code": 0, "artifact_sha256": "c" * 64, "artifact_manifest": probe_artifacts},
            )
            for name in ("valid-probe", "warm-probe", "invalid-source"):
                is_invalid_source = name == "invalid-source"
                probe_statistics = stats(
                    1 if name == "warm-probe" else 0, 1 if name == "valid-probe" else 0
                )
                object_record(probe_statistics["stats"])["cache_writes"] = (
                    1 if name == "valid-probe" else 0
                )
                build_results.append(
                    {
                        "name": name,
                        "exit_code": 1 if is_invalid_source else 0,
                        "artifact_sha256": None if is_invalid_source else "c" * 64,
                        "artifact_manifest": {} if is_invalid_source else probe_artifacts,
                        "stats": probe_statistics,
                    }
                )

            self.json(f"reuse/{worker}/results.json", build_results)
            self.write(f"reuse/{worker}/invalid-source.log", b"compiler error E0425\n")
            self.write(
                f"reuse/{worker}/http.jsonl",
                b"".join(
                    (
                        json.dumps(
                            {
                                "phase": "simultaneous-probe-startup",
                                "method": method,
                                "path": "/rust-ci/v1/.sccache_check",
                                "status": 200 if method == "GET" else 201,
                            }
                        )
                        + "\n"
                    ).encode()
                    for method in ("GET", "PUT")
                ),
            )

        self.json(
            "reuse/summary.json",
            {
                name: {
                    "hits": 33 if name != "cross_root" else 0,
                    "misses": 0 if name != "cross_root" else 33,
                    "hit_fraction": 1.0 if name != "cross_root" else 0.0,
                }
                for name in ("same_root", "cross_root", "worker_b_warm")
            },
        )
        self.json("reuse/completed.json", {"completed": True, "phase": "reuse", "workers": 2})

    def lane(self, lane: str) -> None:
        phase_names = ["bootstrap", "setup", "ci", "native", "replay", "replay-again", "versions"]
        if lane in ("all", "client", "history"):
            phase_names += ["client-clone", "client-identity", "client"]
            self.identity("client-identity.json", {"mode": "trace", "repetitions": 1})
            self.client()
            if lane == "history":
                self.history()
            else:
                self.identity("direct/client-identity.json", {"mode": "direct", "repetitions": 3})
                for repetition in range(3):
                    self.client(f"direct/repeat-{repetition}/", "direct")

        if lane == "reuse":
            phase_names += ["client-clone", "client-identity", "client"]
            self.reuse()
            self.identity("direct/client-identity.json", {"mode": "direct", "repetitions": 1})
            self.client("direct/", "direct")

        if lane in ("all", "bench"):
            phase_names += ["benchmark"]
            self.benchmark()

        summary: dict[str, object] = {
            "lane": lane,
            "status": "passed",
            "run_id": "run-label",
            "source_id": "source-label",
            "source_manifest_sha256": self.source_sha256,
            "binary_sha256": self.binary_sha256,
            "phases": [
                {"name": name, "status": "passed", "log": name + ".log"} for name in phase_names
            ],
        }

        for phase in object_records(summary["phases"]):
            if phase["name"] in ("replay", "replay-again"):
                phase["output"] = phase["name"] + ".json"
        self.json("summary.json", summary)
        for name in phase_names:
            self.write(name + ".log", b"phase output\n")

    def verify(self, lane: str = "fast") -> LaneReport:
        return verify(self.artifacts, self.source, lane)

    def assembled(self, suites: list[str]) -> None:
        self.lane("fast")
        summary = self.read_record("summary.json")
        summary.pop("lane")
        summary.update(schema_version=2, suites=suites, verification={"status": "passed"})
        phase_names = ["bootstrap", "setup", "ci", "native", "replay", "replay-again", "versions"]
        if any(suite != "bench" for suite in suites):
            phase_names += ["client-clone", "client-identity", "client-prepare"]
        for suite in suites:
            parent_artifacts = self.artifacts
            self.artifacts = parent_artifacts / suite
            self.artifacts.mkdir(exist_ok=True)
            try:
                self.lane(suite)
            finally:
                self.artifacts = parent_artifacts
            phase_names += {
                "client": ["client-trace", "client-direct"],
                "reuse": ["reuse-workers", "reuse-direct"],
                "bench": ["benchmark"],
                "history": ["history-trace", "history-sweep"],
            }[suite]

        summary["phases"] = [
            {"name": name, "status": "passed", "log": name + ".log"} for name in phase_names
        ]
        for phase in object_records(summary["phases"]):
            self.write(text(phase["log"]), b"phase output\n")
            if phase["name"] in ("replay", "replay-again"):
                phase["output"] = phase["name"] + ".json"
        self.json("summary.json", summary)

    def test_assembled_suites_preserve_each_evidence_contract(self) -> None:
        for suites in (
            [],
            ["client", "reuse"],
            ["reuse", "client"],
            ["bench"],
            ["history"],
        ):
            with self.subTest(suites=suites):
                self.assembled(suites)

                result = verify_assembled(self.artifacts, self.source, suites)

                self.assertEqual(result["evidence"], "consistent")
                self.assertEqual(list(result["suites"]), suites)
                self.assertEqual(result["queue_outcome"], "not_verified")
                if suites == ["client", "reuse"]:
                    reuse_report = result["suites"]["reuse"]
                    assert reuse_report["evidence"] == "consistent"
                    self.assertEqual(reuse_report["reuse_workers"], 2)

        self.assembled(["client"])
        with self.assertRaisesRegex(ValueError, "unsupported run schema"):
            self.verify("client")

    def test_assembled_success_requires_selection_phases_and_verification(self) -> None:
        self.assembled(["client", "reuse"])
        original_summary = self.read_record("summary.json")
        changes_to_check: list[dict[str, object]] = [
            {"suites": ["client"]},
            {"status": "running"},
            {"verification": {"status": "running"}},
            {"verification": {"status": "failed"}},
            {"schema_version": 3},
            {"phases": array(original_summary["phases"])[:-1]},
            {"phases": [*array(original_summary["phases"]), array(original_summary["phases"])[0]]},
        ]
        for changes in changes_to_check:
            with self.subTest(changes=changes):
                self.json("summary.json", {**original_summary, **changes})

                with self.assertRaises(ValueError):
                    verify_assembled(self.artifacts, self.source, ["client", "reuse"])

        self.json("summary.json", original_summary)
        (self.artifacts / "reuse/reuse/completed.json").unlink()

        with self.assertRaises(OSError):
            verify_assembled(self.artifacts, self.source, ["client", "reuse"])
        # A complete neighboring suite cannot satisfy the missing reuse observations.
        self.assertTrue((self.artifacts / "client/client-completed.json").exists())

    def test_assembled_paths_and_source_remain_bounded(self) -> None:
        self.assembled(["client"])
        client_directory = self.artifacts / "client"
        client_directory.rename(self.artifacts / "elsewhere")
        client_directory.symlink_to(self.artifacts / "elsewhere", target_is_directory=True)

        with self.assertRaises(OSError):
            verify_assembled(self.artifacts, self.source, ["client"])

        for suites in (
            ["../elsewhere"],
            ["client", "client"],
            ["unknown"],
            ["history", "reuse"],
            ["client", "bench"],
        ):
            summary = self.read_record("summary.json")
            summary["suites"] = suites
            self.json("summary.json", summary)

            with self.assertRaises(ValueError):
                verify_assembled(self.artifacts, self.source, suites)

    def test_every_lane_checks_contents_without_claiming_queue_success(self) -> None:
        for lane in ["fast", "client", "bench", "history", "all", "reuse"]:
            with self.subTest(lane=lane):
                self.lane(lane)

                result = self.verify(lane)

                self.assertEqual(result["evidence"], "consistent")
                self.assertEqual(result["source_files"], 18)
                self.assertEqual(result["binary_sha256"], self.binary_sha256)
                self.assertEqual(result["queue_outcome"], "not_verified")
                self.assertEqual(result["benchmark_windows"], 18 if lane in ("all", "bench") else 0)
                self.assertEqual(result["history_steps"], 45 if lane == "history" else 0)
                self.assertEqual(result["reuse_workers"], 2 if lane == "reuse" else 0)

    def test_reuse_requires_warm_hits_and_each_workers_own_artifacts(self) -> None:
        self.lane("reuse")
        records = self.read_records("reuse/b/results.json")

        warm_probe_result = next(record for record in records if record["name"] == "warm-probe")
        statistics = object_record(object_record(warm_probe_result["stats"])["stats"])
        hit_counts = object_record(object_record(statistics["cache_hits"])["counts"])
        hit_counts["Rust"] = 0
        self.json("reuse/b/results.json", records)

        with self.assertRaisesRegex(ValueError, "probe.*warm"):
            self.verify("reuse")

        self.reuse()
        records = self.read_records("reuse/b/results.json")

        cross_root_result = next(record for record in records if record["name"] == "cross-root")
        object_record(cross_root_result["artifact_manifest"])["debug/deps/libcrate0.rlib"] = (
            "a" * 64
        )
        self.json("reuse/b/results.json", records)

        with self.assertRaisesRegex(ValueError, "this worker"):
            self.verify("reuse")

    def test_reuse_requires_output_observations_for_every_build(self) -> None:
        self.lane("reuse")
        for worker, name in (("a", "populate"), ("b", "cross-root"), ("b", "same-root-warm")):
            with self.subTest(worker=worker, name=name):
                self.reuse()
                results_path = f"reuse/{worker}/results.json"
                records = self.read_records(results_path)
                result = next(record for record in records if record["name"] == name)

                del result["binary_sha256"]
                result["artifact_manifest"] = {}
                result["exit_code"] = 1
                self.json(results_path, records)

                with self.assertRaisesRegex(ValueError, "missing client build observations"):
                    self.verify("reuse")

    def test_reuse_rejects_a_summary_without_matching_raw_stats(self) -> None:
        self.lane("reuse")
        summary = self.read_record("reuse/summary.json")

        object_record(summary["cross_root"])["hits"] = 33
        self.json("reuse/summary.json", summary)

        with self.assertRaisesRegex(ValueError, "reuse observations"):
            self.verify("reuse")

    def test_reuse_completion_cannot_hide_missing_probes_or_invalid_source(self) -> None:
        self.lane("reuse")
        self.write("reuse/b/http.jsonl", b"")

        with self.assertRaisesRegex(ValueError, "simultaneous"):
            self.verify("reuse")

        self.reuse()
        records = self.read_records("reuse/b/results.json")

        next(record for record in records if record["name"] == "invalid-source")[
            "artifact_sha256"
        ] = "c" * 64
        self.json("reuse/b/results.json", records)

        with self.assertRaisesRegex(ValueError, "invalid-compilation"):
            self.verify("reuse")

    def test_relay_experiment_cannot_satisfy_reuse_completion(self) -> None:
        self.lane("reuse")
        self.json(
            "reuse/completed.json",
            {"completed": True, "phase": "all", "workers": 2, "outage_trials": 8},
        )

        with self.assertRaisesRegex(ValueError, "incomplete client reuse"):
            self.verify("reuse")

    def test_missing_failed_or_wrong_lane_cannot_complete(self) -> None:
        self.lane("fast")
        original_summary = self.read_record("summary.json")
        fields_to_check: list[dict[str, object]] = [
            {"status": "running"},
            {"status": "failed"},
            {"lane": "all"},
            {"schema_version": 3},
            {"phases": []},
            {"phases": array(original_summary["phases"])[:-1]},
        ]
        for fields in fields_to_check:
            with self.subTest(fields=fields):
                self.json("summary.json", dict(original_summary, **fields))

                with self.assertRaises(ValueError):
                    self.verify()

        self.json("summary.json", original_summary)
        (self.artifacts / "ci.log").unlink()

        with self.assertRaises(OSError):
            self.verify()

    def test_source_bytes_inventory_and_binary_are_independent_of_labels(self) -> None:
        self.lane("fast")
        fixture_path = self.source / "tests/fixture.py"
        original_source_bytes = fixture_path.read_bytes()

        fixture_path.write_bytes(b"changed source")

        with self.assertRaisesRegex(ValueError, "source contents differ"):
            self.verify()

        fixture_path.write_bytes(original_source_bytes)
        (self.source / "tests/new.py").write_text("not in tested snapshot")

        with self.assertRaisesRegex(ValueError, "inventory differs"):
            self.verify()

        (self.source / "tests/new.py").unlink()
        self.write("kuna", b"wrong executable")

        with self.assertRaisesRegex(ValueError, "executable digest differs"):
            self.verify()

    def test_source_manifest_omission_cannot_be_hidden_by_rehashing_summary(self) -> None:
        self.lane("fast")
        manifest_lines = (
            (self.artifacts / "source-sha256.txt").read_bytes().splitlines(keepends=True)
        )
        incomplete_manifest_bytes = b"".join(manifest_lines[1:])
        self.write("source-sha256.txt", incomplete_manifest_bytes)
        self.json(
            "summary.json",
            dict(
                self.read_record("summary.json"),
                source_manifest_sha256=sha256(incomplete_manifest_bytes),
            ),
        )

        with self.assertRaisesRegex(ValueError, "inventory differs"):
            self.verify()

    def test_labels_can_be_bound_but_do_not_supply_source_or_success(self) -> None:
        self.lane("fast")
        verify(self.artifacts, self.source, "fast", run_id="run-label", source_id="source-label")
        for values in [{"run_id": "wrong"}, {"source_id": "wrong"}]:
            with self.assertRaisesRegex(ValueError, "label differs"):
                verify(self.artifacts, self.source, "fast", **values)

        self.write("replay-again.json", b"different")

        with self.assertRaisesRegex(ValueError, "replay differs"):
            self.verify()

    def test_replay_accepts_owned_upload_scheduler_without_accepting_unknown_versions(self) -> None:
        self.lane("fast")
        for version in (3, 4):
            capture = deepcopy(self.replay)
            object_record(capture["bookmark"])["scheduler_version"] = version
            self.write_replays(capture)
            self.verify()
        for version in (0, 5, "4", True):
            capture = deepcopy(self.replay)
            object_record(capture["bookmark"])["scheduler_version"] = version
            self.write_replays(capture)
            with self.subTest(version=version), self.assertRaises(ValueError):
                self.verify()

    def test_replay_requires_supported_shape_and_consistent_results(self) -> None:
        self.lane("fast")
        corruptions: list[tuple[tuple[str, ...], object]] = [
            (("simulation",), None),
            (("debug",), None),
            (("bookmark", "schema_version"), 1),
            (("bookmark", "source_sha256"), "not a digest"),
            (("bookmark", "source_sha256"), "d" * 64),
            (("bookmark", "compiler_version"), ""),
            (("bookmark", "target"), ""),
            (("bookmark", "config"), {}),
            (("simulation", "events"), 0),
            (("simulation", "published_count"), 1001),
            (("simulation", "signature"), -1),
            (("simulation", "semantic_coverage"), {}),
            (("debug", "stage"), "slot_reused"),
            (("debug", "stale_accepted"), True),
            (("debug", "reused", "generation"), 1),
            (("debug", "cancelled", "entries"), []),
            (("debug", "final", "stored_bytes"), 0),
        ]

        for field_path, value in corruptions:
            capture = deepcopy(self.replay)
            parent_record = capture
            for key in field_path[:-1]:
                parent_record = object_record(parent_record[key])
            if value is None:
                del parent_record[field_path[-1]]
            else:
                parent_record[field_path[-1]] = value
            self.write_replays(capture)

            with self.subTest(path=field_path), self.assertRaises((ValueError, KeyError)):
                self.verify()

        self.write_replays(self.replay)
        capture = deepcopy(self.replay)
        object_record(capture["simulation"])["signature"] = 2**64 - 1
        self.write_replays(capture)
        self.verify()

    def test_completion_and_measurement_identity_controls(self) -> None:
        self.lane("all")
        for name, fields in [
            ("client-completed.json", {"completed": False}),
            ("direct/repeat-2/client-completed.json", {"completed": False}),
            ("benchmark-completed.json", {"repetitions": 2}),
            ("benchmark-identity.json", {"binary_sha256": "f" * 64}),
            ("client-identity.json", {"configuration_sha256": "0" * 64}),
        ]:
            original_record = self.read_record(name)
            self.json(name, dict(original_record, **fields))

            with self.subTest(name=name), self.assertRaises(ValueError):
                self.verify("all")

            self.json(name, original_record)

    def test_client_baseline_and_invalid_compiler_controls(self) -> None:
        self.lane("client")
        original_results = self.read_records("results.json")

        for index, fields in [
            (2, {"binary_sha256": "f" * 64}),
            (8, {"exit_code": 0}),
            (8, {"artifact_sha256": "f" * 64}),
        ]:
            records = deepcopy(original_results)
            records[index].update(fields)
            self.json("results.json", records)

            with self.subTest(index=index, fields=fields), self.assertRaises(ValueError):
                self.verify("client")

        self.json("results.json", original_results)
        self.write("invalid-source.log", b"no independent compiler failure")

        with self.assertRaisesRegex(ValueError, "invalid source control"):
            self.verify("client")

    def test_trace_probes_require_their_uncached_reference_not_only_mutual_agreement(self) -> None:
        self.lane("client")
        original_results = self.read_records("results.json")

        for field, value in [
            ("artifact_sha256", "d" * 64),
            ("artifact_manifest", {"libcache_probe.rlib": "d" * 64}),
        ]:
            records = deepcopy(original_results)
            for record in records:
                if record["name"] in (
                    "interrupted",
                    "repaired",
                    "probe-warm",
                    "unavailable-runtime",
                ):
                    record[field] = value
            self.json("results.json", records)

            with (
                self.subTest(field=field),
                self.assertRaisesRegex(ValueError, "independent output"),
            ):
                self.verify("client")

        self.json("results.json", original_results)
        self.assertEqual(self.verify("client")["evidence"], "consistent")

    def test_probe_reference_digest_must_agree_with_its_artifact_inventory(self) -> None:
        for lane, prefix in [("client", ""), ("reuse", "reuse/a/")]:
            self.lane(lane)
            name = prefix + "probe-reference.json"
            reference = self.read_record(name)
            object_record(reference["artifact_manifest"])["libcache_probe.rlib"] = "f" * 64
            self.json(name, reference)
            records = self.read_records(prefix + "results.json")
            for record in records:
                if record["name"] in (
                    "interrupted",
                    "repaired",
                    "probe-warm",
                    "unavailable-runtime",
                    "valid-probe",
                    "warm-probe",
                ):
                    record["artifact_manifest"] = reference["artifact_manifest"]
            self.json(prefix + "results.json", records)

            with (
                self.subTest(lane=lane),
                self.assertRaisesRegex(ValueError, "uncached probe reference"),
            ):
                self.verify(lane)

    def test_population_and_empty_restart_require_zero_hits_and_write_errors(self) -> None:
        self.lane("client")
        for prefix in ("", "direct/repeat-1/"):
            name = prefix + "results.json"
            original_results = self.read_records(name)

            for index in (1, 4):
                for changed_stats in (
                    {"cache_write_errors": 1},
                    {"cache_hits": {"counts": {"Rust": 1}}},
                ):
                    records = deepcopy(original_results)
                    object_record(object_record(records[index]["stats"])["stats"]).update(
                        changed_stats
                    )
                    self.json(name, records)

                    with (
                        self.subTest(prefix=prefix, index=index, changed_stats=changed_stats),
                        self.assertRaisesRegex(ValueError, "hit/write control"),
                    ):
                        self.verify("client")

            self.json(name, original_results)

    def test_benchmark_hot_set_cannot_become_unique_key_work(self) -> None:
        self.lane("bench")
        name = "bench-repeat-0/benchmark.json"
        original_windows = self.read_records(name)

        for index in (12, 13):
            windows = deepcopy(original_windows)
            object_record(windows[index]["workload"]).update(
                unique_keys=128,
                size_distribution=[{"body_bytes": 65536, "objects": 128}],
                unique_body_bytes=65536 * 128,
                retained_payload_bytes=65536 * 128,
                expected_digest_bytes=128 * 32,
                reused_operations=0,
                first_offered_put_keys=128 if index == 12 else 0,
                repeated_put_attempts=0,
            )
            self.json(name, windows)

            with (
                self.subTest(index=index),
                self.assertRaisesRegex(ValueError, "cardinality/size/reuse"),
            ):
                self.verify("bench")

    def test_benchmark_accounting_must_agree_across_saved_observers(self) -> None:
        self.lane("bench")
        name = "bench-repeat-0/benchmark.json"
        original_windows = self.read_records(name)

        for fields in (
            {"rejected": 64},
            {"admitted": {"confirmed": 0, "unknown": 0}},
            {"admitted": {"confirmed": 64, "unknown": 1}},
            {"statuses": {"201": 0}},
        ):
            windows = deepcopy(original_windows)
            windows[0].update(fields)
            self.json(name, windows)

            with (
                self.subTest(fields=fields),
                self.assertRaisesRegex(ValueError, "outcome accounting"),
            ):
                self.verify("bench")

    def test_pressure_statuses_preserve_error_and_507_ambiguity(self) -> None:
        self.lane("bench")
        name = "bench-repeat-0/benchmark.json"
        original_windows = self.read_records(name)

        # Some requests must succeed under pressure, but errors are allowed. Saved 507s omit bodies.
        for status, outcome, accepted in [
            ("500", "rejection", False),
            ("500", "error", True),
            ("503", "rejection", True),
            ("503", "error", False),
            ("507", "rejection", True),
            ("507", "error", True),
            ("None", "timeout", True),
            ("None", "error", True),
        ]:
            windows = deepcopy(original_windows)
            pressure_window = windows[15]
            pressure_window.update(
                successful=1,
                rejected=383 if outcome == "rejection" else 0,
                admitted={"confirmed": 1, "unknown": 0 if outcome == "rejection" else 383},
                statuses={"201": 1, status: 383},
                latency_ms={
                    group: {"count": 1 if group == "success" else (383 if group == outcome else 0)}
                    for group in ["success", "rejection", "miss", "error", "timeout"]
                },
            )
            self.json(name, windows)

            with self.subTest(status=status, outcome=outcome):
                if accepted:
                    self.verify("bench")
                else:
                    with self.assertRaisesRegex(ValueError, "status/outcome classifications"):
                        self.verify("bench")

    def test_history_reference_cannot_report_write_errors(self) -> None:
        self.lane("history")
        name = "history/reference/results.json"
        results = self.read_records(name)
        statistics = object_record(object_record(results[0]["stats"])["stats"])

        statistics["cache_write_errors"] = 1
        self.json(name, results)

        with self.assertRaisesRegex(ValueError, "reference has write errors"):
            self.verify("history")

    def test_history_warm_acceptance_requires_raw_hits_without_misses(self) -> None:
        self.lane("history")
        for run in ["reference", "repeat-0-quota-1073741824"]:
            name = f"history/{run}/results.json"
            original_results = self.read_records(name)

            for counter, value in [("cache_misses", 33), ("cache_hits", 0)]:
                results = deepcopy(original_results)
                statistics = object_record(object_record(results[-1]["stats"])["stats"])
                counts = object_record(object_record(statistics[counter])["counts"])
                counts["Rust"] = value
                self.json(name, results)

                with (
                    self.subTest(run=run, counter=counter),
                    self.assertRaisesRegex(ValueError, "history did not regain warm hits"),
                ):
                    self.verify("history")

            self.json(name, original_results)

        name = "history/repeat-0-quota-16777216/results.json"
        results = self.read_records(name)
        statistics = object_record(object_record(results[-1]["stats"])["stats"])
        miss_counts = object_record(object_record(statistics["cache_misses"])["counts"])
        miss_counts["Rust"] = 33
        statistics["cache_write_errors"] = 1
        self.json(name, results)

        self.assertEqual(self.verify("history")["evidence"], "consistent")

    def test_benchmark_marker_cannot_hide_empty_or_corrupt_windows(self) -> None:
        self.lane("bench")
        original_windows = self.read_records("bench-repeat-0/benchmark.json")

        for windows in [
            [],
            original_windows[:-1],
            [dict(original_windows[0], successful=0), *original_windows[1:]],
            [dict(original_windows[0], operations=0), *original_windows[1:]],
        ]:
            self.json("bench-repeat-0/benchmark.json", windows)

            with self.assertRaises(ValueError):
                self.verify("bench")

    def test_history_store_rejects_invalid_object_identities_and_accounting(self) -> None:
        self.lane("history")
        self.assertEqual(self.verify("history")["evidence"], "consistent")
        name = "history/reference/history.json"
        steps = self.read_records(name)
        original = object_record(steps[0]["store"])
        key = "0" * 64
        value = object_record(object_record(original["objects"])[key])
        corruptions: list[tuple[str, object, str]] = [
            ("objects", {"invalid": value}, "invalid SHA-256 identity"),
            (
                "objects",
                {key: {**value, "sha256": "invalid"}},
                "invalid SHA-256 identity",
            ),
            ("objects", {"f" * 64: value}, "history store has unobserved keys"),
            ("objects", {key: {**value, "body_bytes": -1}}, "invalid observation count"),
            ("charged_bytes", 54, "history independent storage bounds differ"),
            ("metadata_records", 0, "history independent storage bounds differ"),
        ]
        for field, corrupted, message in corruptions:
            with self.subTest(field=field, corrupted=corrupted):
                steps[0]["store"] = {**original, field: corrupted}
                self.json(name, steps)
                with self.assertRaisesRegex(ValueError, message):
                    self.verify("history")

        steps[0]["store"] = original
        self.json(name, steps)
        self.assertEqual(self.verify("history")["evidence"], "consistent")

    def test_history_marker_cannot_replace_matched_uncached_controls(self) -> None:
        self.lane("history")
        corruptions: list[tuple[str, object]] = [
            ("history/controls/results.json", []),
            ("history/reference/history.json", []),
            ("history/repeat-0-quota-16777216/history-completed.json", {"completed": False}),
        ]
        for name, value in corruptions:
            original = self.read_json(name)
            self.json(name, value)

            with self.subTest(name=name), self.assertRaises(ValueError):
                self.verify("history")

            self.json(name, original)

        name = "history/repeat-0-quota-16777216/results.json"
        results = self.read_records(name)
        results[2]["binary_sha256"] = "f" * 64
        self.json(name, results)

        with self.assertRaisesRegex(ValueError, "uncached control"):
            self.verify("history")

    def test_history_output_must_match_its_own_input_control(self) -> None:
        self.lane("history")
        controls = self.read_records("history/controls/results.json")
        control_digests = {result["binary_sha256"] for result in controls}
        self.assertEqual(len(control_digests), 11)
        name = "history/repeat-0-quota-16777216/results.json"
        results = self.read_records(name)
        expected_binary_sha256 = results[0]["binary_sha256"]
        wrong_binary_sha256 = next(
            checksum for checksum in control_digests if checksum != expected_binary_sha256
        )
        results[0]["binary_sha256"] = wrong_binary_sha256
        self.json(name, results)

        with self.assertRaisesRegex(ValueError, "uncached control"):
            self.verify("history")

    def test_json_navigation_validates_keys_and_retains_mutation_identity(self) -> None:
        with self.assertRaises(ValueError):
            object_record({1: "not a JSON key"})

        record = {"count": 1}
        values = [record]
        self.assertIs(object_record(record), record)
        self.assertIs(array(values), values)
        self.assertIs(object_records(values)[0], record)

    def test_json_boundaries_reject_wrong_container_shapes(self) -> None:
        files = EvidenceFiles(self.artifacts)
        malformed_objects: list[object] = [None, False, 1, "object", []]
        for value in malformed_objects:
            with self.subTest(value=value):
                self.json("shape.json", value)
                with self.assertRaises(ValueError):
                    files.json("shape.json")

        malformed_arrays: list[object] = [None, {}, [None], [1], ["record"], [[]]]
        for value in malformed_arrays:
            with self.subTest(value=value):
                self.json("shape.json", value)
                with self.assertRaises(ValueError):
                    files.records("shape.json")

    def test_client_statistics_reject_wrong_shapes_and_noninteger_counts(self) -> None:
        self.lane("client")
        original = self.read_records("results.json")
        corruptions: list[object] = [None, [], {"stats": []}, {"stats": {"cache_hits": []}}]
        corruptions.extend(
            {"stats": {"cache_hits": {"counts": {"Rust": value}}}}
            for value in (True, -1, 1.5, "33", 2**63)
        )
        for statistics in corruptions:
            records = deepcopy(original)
            records[1]["stats"] = statistics
            self.json("results.json", records)

            with self.subTest(statistics=statistics), self.assertRaises(ValueError):
                self.verify("client")

        self.json("results.json", original)
        self.assertEqual(self.verify("client")["evidence"], "consistent")

    def test_paths_links_special_files_and_bounds(self) -> None:
        files = EvidenceFiles(self.artifacts)
        for name in ["../escape", "/absolute", "a//b", "a/../b", "a\nb"]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                files.read(name)

        target = self.directory / "outside"
        target.write_text("not evidence")
        link = self.artifacts / "link"
        link.symlink_to(target)

        with self.assertRaises(OSError):
            files.read("link")

        link.unlink()
        os.link(target, link)

        with self.assertRaisesRegex(ValueError, "standalone regular"):
            files.read("link")

        link.unlink()
        os.mkfifo(link)

        with self.assertRaisesRegex(ValueError, "standalone regular"):
            files.read("link")

        self.write("bounded", b"12345")

        with self.assertRaisesRegex(ValueError, "byte bound"):
            with files.file("bounded", 4):
                self.fail("oversized file accepted")

        with patch("kuna_tooling.verify_evidence.TOTAL_BYTES_MAX", 4):
            with self.assertRaisesRegex(ValueError, "total byte bound"):
                EvidenceFiles(self.artifacts).read("bounded")
        with patch("kuna_tooling.verify_evidence.FILES_MAX", 0):
            with self.assertRaisesRegex(ValueError, "file count"):
                EvidenceFiles(self.artifacts).read("bounded")

    def test_directory_links_and_changing_evidence_fail(self) -> None:
        self.write("nested/value", b"before")
        directory = self.artifacts / "nested"
        directory.rename(self.artifacts / "saved")
        directory.symlink_to(self.artifacts / "saved", target_is_directory=True)
        files = EvidenceFiles(self.artifacts)

        with self.assertRaises(OSError):
            files.read("nested/value")

        with self.assertRaisesRegex(ValueError, "changed during verification"):
            with files.file("saved/value") as (stream, _):
                self.assertEqual(stream.read(), b"before")
                (self.artifacts / "saved/value").write_bytes(b"changed length")

    def test_history_storage_and_workload_controls(self) -> None:
        self.lane("history")
        name = "history/repeat-0-quota-16777216/history.json"
        steps = self.read_records(name)

        steps[0]["workload"] = {"offered_keys": []}
        self.json(name, steps)

        with self.assertRaisesRegex(ValueError, "history observation fields differ"):
            self.verify("history")

        self.history()
        name = "history/reference/history.json"
        steps = self.read_records(name)
        steps[0]["store"] = {
            "objects": dict[str, object](),
            "probe": None,
            "metadata_records": 1,
            "body_bytes": 0,
            "charged_bytes": 0,
        }
        self.json(name, steps)

        with self.assertRaisesRegex(ValueError, "storage bounds differ"):
            self.verify("history")

    def test_cli_corruption_is_nonzero_and_never_runs_evidence(self) -> None:
        self.lane("fast")
        self.write("summary.json", b"{corrupt")

        with (
            patch(
                "sys.argv",
                [
                    "verify_evidence.py",
                    str(self.artifacts),
                    "--lane",
                    "fast",
                    "--source-root",
                    str(self.source),
                ],
            ),
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(main(), 1)

        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("Inconsistent or incomplete", stderr.getvalue())

    def test_history_checks_canonical_build_statistics_at_each_step(self) -> None:
        self.lane("history")
        for run in ["reference", "repeat-0-quota-1073741824", "repeat-0-quota-16777216"]:
            name = f"history/{run}/results.json"
            original_results = self.read_records(name)

            for index in (0, len(original_results) - 1):
                for counter in ("cache_hits", "cache_misses", "cache_write_errors"):
                    for invalid in (True, -1, "33"):
                        results = deepcopy(original_results)
                        counters = object_record(object_record(results[index]["stats"])["stats"])
                        field = counter
                        if counter != "cache_write_errors":
                            counters = object_record(object_record(counters[counter])["counts"])
                            field = "Rust"
                        counters[field] = invalid
                        self.json(name, results)

                        with (
                            self.subTest(run=run, index=index, counter=counter, invalid=invalid),
                            self.assertRaisesRegex(ValueError, "invalid observation count"),
                        ):
                            self.verify("history")

            self.json(name, original_results)
        self.assertEqual(self.verify("history")["evidence"], "consistent")

    def test_history_uncached_controls_require_unique_successful_outputs(self) -> None:
        self.lane("history")
        name = "history/controls/results.json"
        original = self.read_records(name)
        for replacement, message in [
            ({**original[0], "name": original[1]["name"]}, "incomplete uncached history outputs"),
            ({**original[0], "exit_code": 1}, "uncached history output failed"),
            ({**original[0], "binary_sha256": "invalid"}, "invalid SHA-256 identity"),
        ]:
            self.json(name, [replacement, *original[1:]])
            with self.subTest(replacement=replacement), self.assertRaisesRegex(ValueError, message):
                self.verify("history")
        self.json(name, original)
        self.assertEqual(self.verify("history")["evidence"], "consistent")

    def test_history_rejects_old_formats_and_mismatched_build_references(self) -> None:
        self.lane("history")
        marker_path = "history/history-completed.json"
        marker = self.read_record(marker_path)
        for version in (None, 0, 2, True):
            self.json(marker_path, {**marker, "schema_version": version})
            with (
                self.subTest(version=version),
                self.assertRaisesRegex(ValueError, "unsupported history schema"),
            ):
                self.verify("history")
        self.json(marker_path, marker)

        name = "history/reference/results.json"
        original_results = self.read_records(name)
        for results in (
            [],
            original_results[:-1],
            list(reversed(original_results)),
            [original_results[0]] * 15,
        ):
            self.json(name, results)
            with (
                self.subTest(results=results),
                self.assertRaisesRegex(ValueError, "history (steps|build inventory)"),
            ):
                self.verify("history")
        self.json(name, original_results)

        steps_path = "history/reference/history.json"
        steps = self.read_records(steps_path)
        steps[0]["build"] = "another-build"
        self.json(steps_path, steps)
        with self.assertRaisesRegex(ValueError, "history build inventory"):
            self.verify("history")


if __name__ == "__main__":
    unittest.main()
