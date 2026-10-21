"""Test evidence verification with independent saved files, without running Linux lanes or clients."""

import hashlib
import io
import json
import os
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from kuna_tooling.client_history import build_history
from kuna_tooling.verify_evidence import EvidenceFiles, main, verify, verify_assembled


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class EvidenceTests(unittest.TestCase):
    def setUp(self):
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
                "xtask/Cargo.toml",
                "xtask/dprint-exec.json",
                "crates/kuna-server/Cargo.toml",
                "crates/kuna-server/src/main.rs",
                "crates/kuna-server/src/main/extra.rs",
                "tests/fixture.py",
            ]
        }
        self.inputs["crates/kuna-server/src/snapshots/cancel_reuse.json"] = (
            b'{"schema_version":1,"cancelled":{"event_position":3,"reserved_bytes":0,"stored_bytes":58},'
            b'"reused_generation":2,"stale_accepted":false,"complete":{"event_position":10,'
            b'"reserved_bytes":0,"stored_bytes":68,"stale_count":1}}'
        )
        for name, data in self.inputs.items():
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        manifest = "".join(
            f"{sha256(data)}  {name}\n" for name, data in sorted(self.inputs.items())
        ).encode()
        self.source_sha256 = sha256(manifest)
        replay_identity = hashlib.sha256()

        # Use the bookmark's path order, including a file and directory with the same name prefix.
        for name in [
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
            replay_identity.update(name.encode() + b"\0" + self.inputs[name] + b"\0")
        self.binary_sha256 = sha256(b"retained executable")
        self.write("source-sha256.txt", manifest)
        self.write("kuna", b"retained executable")
        self.write("binary-sha256.txt", f"{self.binary_sha256}  kuna\n".encode())
        cancelled = dict(
            schema_version=1,
            event_position=3,
            reserved_bytes=0,
            stored_bytes=58,
            disk_bytes_max=1024,
            admission_rejection_count=0,
            stale_count=0,
            last_admission_failure=None,
            uploads=[None] * 16,
            readers=[None] * 16,
            entries=[
                dict(slot=slot, generation=0, state="free", body_bytes=0, reader_count=0)
                for slot in range(4)
            ]
            + [None] * 12,
            next_slot=None,
            transfers_truncated=False,
        )
        cancelled["entries"][0].update(generation=1, state="garbage", body_bytes=10)
        final = json.loads(json.dumps(cancelled))
        final.update(event_position=10, stored_bytes=68, stale_count=1)
        final["entries"][0]["state"] = "free"
        final["entries"][1].update(generation=1, state="live", body_bytes=20)
        self.replay = dict(
            status="passed",
            bookmark=dict(
                schema_version=2,
                source_sha256=replay_identity.hexdigest(),
                compiler_version="rustc 1.98.0 (88d9e12ae 2026-08-18)",
                target="x86_64-unknown-linux-gnu",
                config=dict(disk_bytes_max=512, entries_max=4, uploads_max=2, readers_max=2),
                initial_state="two_complete_values_v1",
                seed=7,
                event_prefix=1000,
                scheduler_version=3,
                debug_stage="complete",
            ),
            simulation=dict(
                signature=2545200022758874430,
                events=1000,
                coverage=8191,
                published_count=4,
                semantic_coverage=dict(
                    cancel_with_pending_io=1,
                    stale_completion_after_reuse=0,
                    failed_publication=0,
                    replacement_with_pinned_reader=0,
                    metadata_exhaustion=0,
                    failed_write_after_partial=0,
                ),
            ),
            debug=dict(
                schema_version=1,
                stage="complete",
                cancelled=cancelled,
                reused=dict(slot=0, generation=2),
                stale_accepted=False,
                final=final,
            ),
        )
        self.write_replays(self.replay)

    def write(self, name, data):
        path = self.artifacts / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def json(self, name, value):
        self.write(name, json.dumps(value).encode())

    def write_replays(self, capture):
        for name in ("replay.json", "replay-again.json"):
            self.json(name, capture)

    def read_json(self, name):
        return json.loads((self.artifacts / name).read_bytes())

    def identity(self, name, configuration):
        if "mode" in configuration:
            configuration.update(build_jobs=4, incremental=False, backend_quota_bytes=1073741824)
        if "response_hashing" in configuration:
            configuration.update(transfer_quota_bytes=1073741824, pressure_quota_bytes=16777216)
        self.json(
            name,
            dict(
                binary_sha256=self.binary_sha256,
                source_manifest_sha256=self.source_sha256,
                configuration=configuration,
                configuration_sha256=sha256(json.dumps(configuration, sort_keys=True).encode()),
            ),
        )

    def client(self, prefix="", mode="trace"):
        builds = ["uncached-clean", "populate", "warm", "crash-restart", "empty-restart"]
        names = builds + (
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
                dict(exit_code=0, artifact_sha256="b" * 64, artifact_manifest=probe_artifacts),
            )
        records = []
        for name in names:
            hit_count = {"warm": 33, "crash-restart": 33, "probe-warm": 1}.get(name, 0)
            records.append(
                dict(
                    name=name,
                    exit_code=1 if name in ("invalid-source", "unavailable-startup") else 0,
                    mode=mode,
                    binary_sha256="a" * 64,
                    artifact_sha256=None if name == "invalid-source" else "b" * 64,
                    artifact_manifest=(
                        {"cache_probe.d": "c" * 64} if name == "invalid-source" else probe_artifacts
                    ),
                    stats={
                        "stats": {
                            "cache_hits": {"counts": {"Rust": hit_count}},
                            "cache_write_errors": 1 if name == "interrupted" else 0,
                        }
                    },
                )
            )
        self.json(prefix + "results.json", records)
        marker = (
            dict(completed=True, mode="direct")
            if mode == "direct"
            else dict(
                completed=True,
                builds=5,
                fault=dict(
                    fault="interrupted_upstream_put",
                    method="PUT",
                    phase="interrupted",
                    forwarded_bytes=1,
                    request_bytes=2,
                ),
            )
        )
        self.json(prefix + "client-completed.json", marker)
        self.write(prefix + "invalid-source.log", b"error[E0425]: invalid source")

    def benchmark(self):
        self.identity("benchmark-identity.json", dict(repetitions=1, response_hashing=True))
        self.json("benchmark-completed.json", dict(completed=True, repetitions=1))

        # List fixture workloads here, not through the verifier under test.
        specs = [
            (method, size, concurrency, operations, False, False)
            for size, operations in [(4096, 64), (1048576, 32), (8388608, 16)]
            for concurrency in (1, 8)
            for method in ("PUT", "GET")
        ]
        specs += [
            ("PUT", 65536, 8, 128, False, False),
            ("GET", 65536, 8, 128, False, False),
            ("GET", 1048576, 1, 16, False, False),
            ("PUT", 65536, 8, 384, True, False),
            ("PUT", 65536, 8, 384, True, False),
            ("PUT", 65536, 8, 384, True, True),
        ]
        windows = []
        for index, (method, size, concurrency, operations, pressure, inspection) in enumerate(
            specs
        ):
            key_count = 16 if index in (12, 13) else operations
            window = dict(
                method=method,
                size_bytes=size,
                concurrency=concurrency,
                operations=operations,
                pressure=pressure,
                inspection=inspection,
                offered=operations,
                successful=operations,
                rejected=0,
                admitted=dict(confirmed=operations, unknown=0),
                statuses={"201" if method == "PUT" else "200": operations},
                latency_ms={
                    name: dict(count=operations if name == "success" else 0)
                    for name in ["success", "rejection", "miss", "error", "timeout"]
                },
                workload=dict(
                    page_advice_files=1 if index == 14 else 0,
                    unique_keys=key_count,
                    size_distribution=[dict(body_bytes=size, objects=key_count)],
                    unique_body_bytes=size * key_count,
                    retained_payload_bytes=size * key_count,
                    expected_digest_bytes=key_count * 32,
                    reused_operations=operations - key_count,
                    first_offered_put_keys=key_count if method == "PUT" else 0,
                    repeated_put_attempts=operations - key_count if method == "PUT" else 0,
                ),
            )
            if index >= 16:
                window["comparison"] = "inspection_pair"
                window["initial_store"] = "empty"
            windows.append(window)
        self.json("bench-repeat-0/benchmark.json", windows)

    def history(self):
        inputs = [{**asdict(build), "rustflags": build.rustflags} for build in build_history()]
        self.assertEqual(len(inputs), 15)
        controls = {
            f"{item['revision']['version']}-variant-{item['variant']}": sha256(
                json.dumps(item, sort_keys=True).encode()
            )
            for item in inputs
        }
        self.assertEqual(len(controls), 11)
        self.identity(
            "history/history-identity.json",
            dict(
                repetitions=1,
                inputs=inputs,
                quotas_bytes=[1073741824, 16777216],
                metadata_entries=256,
            ),
        )
        self.json(
            "history/history-completed.json", dict(completed=True, repetitions=1, distinct_keys=257)
        )
        self.json("history/uncached-controls.json", controls)
        self.json(
            "history/controls/results.json",
            [
                dict(name=name, exit_code=0, binary_sha256=checksum)
                for name, checksum in controls.items()
            ],
        )
        for name, mode, quota in [
            ("reference", "trace", 1073741824),
            ("repeat-0-quota-1073741824", "direct", 1073741824),
            ("repeat-0-quota-16777216", "direct", 16777216),
        ]:
            prefix = "history/" + name + "/"
            self.json(
                prefix + "history-completed.json",
                dict(completed=True, mode=mode, quota_bytes=quota),
            )
            steps = []
            for index, item in enumerate(inputs):
                steps.append(
                    dict(
                        result=dict(
                            input=item,
                            mode=mode,
                            exit_code=0,
                            binary_sha256=controls[
                                f"{item['revision']['version']}-variant-{item['variant']}"
                            ],
                            stats={
                                "stats": {
                                    "cache_hits": {"counts": {"Rust": 33}},
                                    "cache_misses": {"counts": {"Rust": 0}},
                                    "cache_write_errors": 0,
                                }
                            },
                            history=dict(cache_hits=33, cache_misses=0, cache_write_errors=0),
                        ),
                        workload=dict(offered_keys=[f"{n:064x}" for n in range(257)]),
                    )
                )
                self.json(
                    prefix + f"step-{index:02}-store.json",
                    dict(objects={}, probe=None, metadata_records=0, body_bytes=0, charged_bytes=0),
                )
            self.json(prefix + "history.json", steps)

    def reuse(self):
        configuration = dict(
            build=["cargo", "build", "--locked", "--offline", "-j", "4", "--bin", "rg"],
            incremental=False,
            rustflags=None,
            cargo_encoded_rustflags=None,
            normalization="none",
            key_prefix="rust-ci/v1",
            workers=[
                dict(
                    source_root=f"/job/{worker}/ripgrep",
                    source_commit="e89fff89ac9af12e8d4ce9d5fd07beb408ca730f",
                    lockfile_sha256="7a7d39cda8a03930e578f1dbb724e055771901842eca239e03b01e19da946a64",
                    environment={
                        "RUSTFLAGS": None,
                        "CARGO_ENCODED_RUSTFLAGS": None,
                        "CARGO_INCREMENTAL": "0",
                        "RUSTUP_TOOLCHAIN": "1.98.0",
                    },
                    target=f"/job/{worker}/target",
                    client_socket=f"/run/{worker}.sock",
                    client_configuration=f"/job/{worker}/config",
                )
                for worker in ("a", "b")
            ],
        )
        self.identity("reuse/identity.json", configuration)
        manifests = {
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

        def stats(hits=0, misses=33):
            return {
                "stats": {
                    "cache_hits": {"counts": {"Rust": hits}},
                    "cache_misses": {"counts": {"Rust": misses}},
                    "cache_write_errors": 0,
                }
            }

        for worker, initial in (
            ("a", "populate"),
            ("b", "cross-root"),
        ):
            records = [
                dict(
                    name=name,
                    exit_code=0,
                    seconds=10.0,
                    binary_sha256=worker * 64,
                    artifact_manifest=manifests[worker],
                )
                for name in ("uncached-reference", initial, "same-root-warm")
            ]
            records[1]["stats"] = stats()
            records[2]["stats"] = stats(33, 0)
            probe = {"libcache_probe.rlib": "c" * 64, "cache_probe.d": "d" * 64}
            self.json(
                f"reuse/{worker}/probe-reference.json",
                dict(exit_code=0, artifact_sha256="c" * 64, artifact_manifest=probe),
            )
            for name in ("valid-probe", "warm-probe", "invalid-source"):
                invalid = name == "invalid-source"
                probe_stats = stats(
                    1 if name == "warm-probe" else 0, 1 if name == "valid-probe" else 0
                )
                probe_stats["stats"]["cache_writes"] = 1 if name == "valid-probe" else 0
                records.append(
                    dict(
                        name=name,
                        exit_code=1 if invalid else 0,
                        artifact_sha256=None if invalid else "c" * 64,
                        artifact_manifest={} if invalid else probe,
                        stats=probe_stats,
                    )
                )
            self.json(f"reuse/{worker}/results.json", records)
            self.write(f"reuse/{worker}/invalid-source.log", b"compiler error E0425\n")
            self.write(
                f"reuse/{worker}/http.jsonl",
                b"".join(
                    (
                        json.dumps(
                            dict(
                                phase="simultaneous-probe-startup",
                                method=method,
                                path="/rust-ci/v1/.sccache_check",
                                status=200 if method == "GET" else 201,
                            )
                        )
                        + "\n"
                    ).encode()
                    for method in ("GET", "PUT")
                ),
            )
        self.json(
            "reuse/summary.json",
            {
                name: dict(
                    hits=33 if name != "cross_root" else 0,
                    misses=0 if name != "cross_root" else 33,
                    hit_fraction=1.0 if name != "cross_root" else 0.0,
                )
                for name in ("same_root", "cross_root", "worker_b_warm")
            },
        )
        self.json("reuse/completed.json", dict(completed=True, phase="reuse", workers=2))

    def lane(self, lane):
        names = ["bootstrap", "setup", "ci", "native", "replay", "replay-again", "versions"]
        if lane in ("all", "client", "history"):
            names += ["client-clone", "client-identity", "client"]
            self.identity("client-identity.json", dict(mode="trace", repetitions=1))
            self.client()
            if lane == "history":
                self.history()
            else:
                self.identity("direct/client-identity.json", dict(mode="direct", repetitions=3))
                for repetition in range(3):
                    self.client(f"direct/repeat-{repetition}/", "direct")
        if lane == "reuse":
            names += ["client-clone", "client-identity", "client"]
            self.reuse()
            self.identity("direct/client-identity.json", dict(mode="direct", repetitions=1))
            self.client("direct/", "direct")
        if lane in ("all", "bench"):
            names += ["benchmark"]
            self.benchmark()
        summary = dict(
            lane=lane,
            status="passed",
            run_id="run-label",
            source_id="source-label",
            source_manifest_sha256=self.source_sha256,
            binary_sha256=self.binary_sha256,
            phases=[dict(name=name, status="passed", log=name + ".log") for name in names],
        )
        for phase in summary["phases"]:
            if phase["name"] in ("replay", "replay-again"):
                phase["output"] = phase["name"] + ".json"
        self.json("summary.json", summary)
        for name in names:
            self.write(name + ".log", b"phase output\n")

    def verify(self, lane="fast"):
        return verify(self.artifacts, self.source, lane)

    def assembled(self, suites):
        self.lane("fast")
        summary = self.read_json("summary.json")
        summary.pop("lane")
        summary.update(schema_version=2, suites=suites, verification={"status": "passed"})
        names = ["bootstrap", "setup", "ci", "native", "replay", "replay-again", "versions"]
        if any(suite != "bench" for suite in suites):
            names += ["client-clone", "client-identity", "client-prepare"]
        for suite in suites:
            if suite.startswith("comparison-"):
                self.identity(
                    suite + "/comparison/identity.json", {"phase": suite[11:], "repetitions": 3}
                )
                self.json(
                    suite + "/comparison/comparison-completed.json",
                    {"completed": True, "phase": suite[11:], "repetitions": 3},
                )
            else:
                parent = self.artifacts
                self.artifacts = parent / suite
                self.artifacts.mkdir(exist_ok=True)
                try:
                    self.lane(suite)
                finally:
                    self.artifacts = parent
            names += {
                "client": ["client-trace", "client-direct"],
                "reuse": ["reuse-workers", "reuse-direct"],
                "bench": ["benchmark"],
                "history": ["history-trace", "history-sweep"],
                "comparison-baseline": ["comparison-prepare", "comparison"],
                "comparison-all": ["comparison-prepare", "comparison"],
            }[suite]
        summary["phases"] = [dict(name=name, status="passed", log=name + ".log") for name in names]
        for phase in summary["phases"]:
            self.write(phase["log"], b"phase output\n")
            if phase["name"] in ("replay", "replay-again"):
                phase["output"] = phase["name"] + ".json"
        self.json("summary.json", summary)

    def test_assembled_suites_preserve_each_evidence_contract(self):
        for suites in (
            [],
            ["client", "reuse"],
            ["reuse", "client"],
            ["bench"],
            ["history"],
            ["comparison-baseline"],
            ["comparison-all"],
        ):
            with self.subTest(suites=suites):
                self.assembled(suites)
                result = verify_assembled(self.artifacts, self.source, suites)
                self.assertEqual(result["evidence"], "consistent")
                self.assertEqual(list(result["suites"]), suites)
                self.assertEqual(result["queue_outcome"], "not_verified")
                if suites == ["client", "reuse"]:
                    self.assertEqual(result["suites"]["reuse"]["reuse_workers"], 2)
                if suites and suites[0].startswith("comparison-"):
                    self.assertEqual(
                        result["suites"][suites[0]]["evidence"], "completion_and_identity_only"
                    )
        self.assembled(["client"])
        with self.assertRaisesRegex(ValueError, "unsupported run schema"):
            self.verify("client")

    def test_assembled_success_requires_selection_phases_and_verification(self):
        self.assembled(["client", "reuse"])
        original = self.read_json("summary.json")
        for changes in (
            {"suites": ["client"]},
            {"status": "running"},
            {"verification": {"status": "running"}},
            {"verification": {"status": "failed"}},
            {"schema_version": 3},
            {"phases": original["phases"][:-1]},
            {"phases": original["phases"] + [original["phases"][0]]},
        ):
            with self.subTest(changes=changes):
                self.json("summary.json", {**original, **changes})
                with self.assertRaises(ValueError):
                    verify_assembled(self.artifacts, self.source, ["client", "reuse"])
        self.json("summary.json", original)
        (self.artifacts / "reuse/reuse/completed.json").unlink()
        with self.assertRaises(OSError):
            verify_assembled(self.artifacts, self.source, ["client", "reuse"])
        # A complete neighboring suite cannot satisfy the missing reuse observations.
        self.assertTrue((self.artifacts / "client/client-completed.json").exists())

    def test_assembled_paths_and_source_remain_bounded(self):
        self.assembled(["client"])
        child = self.artifacts / "client"
        child.rename(self.artifacts / "elsewhere")
        child.symlink_to(self.artifacts / "elsewhere", target_is_directory=True)
        with self.assertRaises(OSError):
            verify_assembled(self.artifacts, self.source, ["client"])
        for suites in (
            ["../elsewhere"],
            ["client", "client"],
            ["unknown"],
            ["history", "reuse"],
            ["client", "bench"],
        ):
            summary = self.read_json("summary.json")
            summary["suites"] = suites
            self.json("summary.json", summary)
            with self.assertRaises(ValueError):
                verify_assembled(self.artifacts, self.source, suites)

    def test_every_lane_checks_contents_without_claiming_queue_success(self):
        for lane in ["fast", "client", "bench", "history", "all", "reuse"]:
            with self.subTest(lane=lane):
                self.lane(lane)
                result = self.verify(lane)
                self.assertEqual(result["evidence"], "consistent")
                self.assertEqual(result["source_files"], 15)
                self.assertEqual(result["binary_sha256"], self.binary_sha256)
                self.assertEqual(result["queue_outcome"], "not_verified")
                self.assertEqual(result["benchmark_windows"], 18 if lane in ("all", "bench") else 0)
                self.assertEqual(result["history_steps"], 45 if lane == "history" else 0)
                self.assertEqual(result["reuse_workers"], 2 if lane == "reuse" else 0)

    def test_reuse_requires_warm_hits_and_each_workers_own_artifacts(self):
        self.lane("reuse")
        records = self.read_json("reuse/b/results.json")
        warm = next(record for record in records if record["name"] == "warm-probe")
        warm["stats"]["stats"]["cache_hits"]["counts"]["Rust"] = 0
        self.json("reuse/b/results.json", records)
        with self.assertRaisesRegex(ValueError, "probe.*warm"):
            self.verify("reuse")
        self.reuse()
        records = self.read_json("reuse/b/results.json")
        cross_root = next(record for record in records if record["name"] == "cross-root")
        cross_root["artifact_manifest"]["debug/deps/libcrate0.rlib"] = "a" * 64
        self.json("reuse/b/results.json", records)
        with self.assertRaisesRegex(ValueError, "this worker"):
            self.verify("reuse")

    def test_reuse_requires_output_observations_for_every_build(self):
        self.lane("reuse")
        for worker, name in (("a", "populate"), ("b", "cross-root"), ("b", "same-root-warm")):
            with self.subTest(worker=worker, name=name):
                self.reuse()
                path = f"reuse/{worker}/results.json"
                records = self.read_json(path)
                result = next(record for record in records if record["name"] == name)
                del result["binary_sha256"]
                result["artifact_manifest"] = {}
                result["exit_code"] = 1
                self.json(path, records)
                with self.assertRaisesRegex(ValueError, "missing client build observations"):
                    self.verify("reuse")

    def test_reuse_rejects_a_summary_without_matching_raw_stats(self):
        self.lane("reuse")
        summary = self.read_json("reuse/summary.json")
        summary["cross_root"]["hits"] = 33
        self.json("reuse/summary.json", summary)
        with self.assertRaisesRegex(ValueError, "reuse observations"):
            self.verify("reuse")

    def test_reuse_completion_cannot_hide_missing_probes_or_invalid_source(self):
        self.lane("reuse")
        self.write("reuse/b/http.jsonl", b"")
        with self.assertRaisesRegex(ValueError, "simultaneous"):
            self.verify("reuse")
        self.reuse()
        records = self.read_json("reuse/b/results.json")
        next(record for record in records if record["name"] == "invalid-source")[
            "artifact_sha256"
        ] = "c" * 64
        self.json("reuse/b/results.json", records)
        with self.assertRaisesRegex(ValueError, "invalid-compilation"):
            self.verify("reuse")

    def test_relay_experiment_cannot_satisfy_reuse_completion(self):
        self.lane("reuse")
        self.json(
            "reuse/completed.json", dict(completed=True, phase="all", workers=2, outage_trials=8)
        )
        with self.assertRaisesRegex(ValueError, "incomplete client reuse"):
            self.verify("reuse")

    def test_missing_failed_or_wrong_lane_cannot_complete(self):
        self.lane("fast")
        original = self.read_json("summary.json")
        for fields in [
            dict(status="running"),
            dict(status="failed"),
            dict(lane="all"),
            dict(schema_version=3),
            dict(phases=[]),
            dict(phases=original["phases"][:-1]),
        ]:
            with self.subTest(fields=fields):
                self.json("summary.json", dict(original, **fields))
                with self.assertRaises(ValueError):
                    self.verify()
        self.json("summary.json", original)
        (self.artifacts / "ci.log").unlink()
        with self.assertRaises(OSError):
            self.verify()

    def test_source_bytes_inventory_and_binary_are_independent_of_labels(self):
        self.lane("fast")
        source = self.source / "tests/fixture.py"
        original = source.read_bytes()
        source.write_bytes(b"changed source")
        with self.assertRaisesRegex(ValueError, "source contents differ"):
            self.verify()
        source.write_bytes(original)
        (self.source / "tests/new.py").write_text("not in tested snapshot")
        with self.assertRaisesRegex(ValueError, "inventory differs"):
            self.verify()
        (self.source / "tests/new.py").unlink()
        self.write("kuna", b"wrong executable")
        with self.assertRaisesRegex(ValueError, "executable digest differs"):
            self.verify()

    def test_source_manifest_omission_cannot_be_hidden_by_rehashing_summary(self):
        self.lane("fast")
        manifest = (self.artifacts / "source-sha256.txt").read_bytes().splitlines(keepends=True)
        data = b"".join(manifest[1:])
        self.write("source-sha256.txt", data)
        self.json(
            "summary.json",
            dict(self.read_json("summary.json"), source_manifest_sha256=sha256(data)),
        )
        with self.assertRaisesRegex(ValueError, "inventory differs"):
            self.verify()

    def test_labels_can_be_bound_but_do_not_supply_source_or_success(self):
        self.lane("fast")
        verify(self.artifacts, self.source, "fast", run_id="run-label", source_id="source-label")
        for values in [dict(run_id="wrong"), dict(source_id="wrong")]:
            with self.assertRaisesRegex(ValueError, "label differs"):
                verify(self.artifacts, self.source, "fast", **values)
        self.write("replay-again.json", b"different")
        with self.assertRaisesRegex(ValueError, "replay differs"):
            self.verify()

    def test_replay_requires_supported_shape_and_consistent_results(self):
        self.lane("fast")
        for path, value in [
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
        ]:
            capture = json.loads(json.dumps(self.replay))
            parent = capture
            for key in path[:-1]:
                parent = parent[key]
            if value is None:
                del parent[path[-1]]
            else:
                parent[path[-1]] = value
            self.write_replays(capture)
            with self.subTest(path=path), self.assertRaises((ValueError, KeyError)):
                self.verify()
        self.write_replays(self.replay)
        capture = json.loads(json.dumps(self.replay))
        capture["simulation"]["signature"] = 2**64 - 1
        self.write_replays(capture)
        self.verify()

    def test_completion_and_measurement_identity_controls(self):
        self.lane("all")
        for name, fields in [
            ("client-completed.json", dict(completed=False)),
            ("direct/repeat-2/client-completed.json", dict(completed=False)),
            ("benchmark-completed.json", dict(repetitions=2)),
            ("benchmark-identity.json", dict(binary_sha256="f" * 64)),
            ("client-identity.json", dict(configuration_sha256="0" * 64)),
        ]:
            original = self.read_json(name)
            self.json(name, dict(original, **fields))
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.verify("all")
            self.json(name, original)

    def test_client_baseline_and_invalid_compiler_controls(self):
        self.lane("client")
        original = self.read_json("results.json")
        for index, fields in [
            (2, dict(binary_sha256="f" * 64)),
            (8, dict(exit_code=0)),
            (8, dict(artifact_sha256="f" * 64)),
        ]:
            records = json.loads(json.dumps(original))
            records[index].update(fields)
            self.json("results.json", records)
            with self.subTest(index=index, fields=fields), self.assertRaises(ValueError):
                self.verify("client")
        self.json("results.json", original)
        self.write("invalid-source.log", b"no independent compiler failure")
        with self.assertRaisesRegex(ValueError, "invalid source control"):
            self.verify("client")

    def test_trace_probes_require_their_uncached_reference_not_only_mutual_agreement(self):
        self.lane("client")
        original = self.read_json("results.json")
        for field, value in [
            ("artifact_sha256", "d" * 64),
            ("artifact_manifest", {"libcache_probe.rlib": "d" * 64}),
        ]:
            records = json.loads(json.dumps(original))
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
        self.json("results.json", original)
        self.assertEqual(self.verify("client")["evidence"], "consistent")

    def test_probe_reference_digest_must_agree_with_its_artifact_inventory(self):
        for lane, prefix in [("client", ""), ("reuse", "reuse/a/")]:
            self.lane(lane)
            name = prefix + "probe-reference.json"
            reference = self.read_json(name)
            reference["artifact_manifest"]["libcache_probe.rlib"] = "f" * 64
            self.json(name, reference)
            records = self.read_json(prefix + "results.json")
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

    def test_population_and_empty_restart_require_zero_hits_and_write_errors(self):
        self.lane("client")
        for prefix in ("", "direct/repeat-1/"):
            name = prefix + "results.json"
            original = self.read_json(name)
            for index in (1, 4):
                for changed_stats in (
                    dict(cache_write_errors=1),
                    dict(cache_hits={"counts": {"Rust": 1}}),
                ):
                    records = json.loads(json.dumps(original))
                    records[index]["stats"]["stats"].update(changed_stats)
                    self.json(name, records)
                    with (
                        self.subTest(prefix=prefix, index=index, changed_stats=changed_stats),
                        self.assertRaisesRegex(ValueError, "hit/write control"),
                    ):
                        self.verify("client")
            self.json(name, original)

    def test_benchmark_hot_set_cannot_become_unique_key_work(self):
        self.lane("bench")
        name = "bench-repeat-0/benchmark.json"
        original = self.read_json(name)
        for index in (12, 13):
            windows = json.loads(json.dumps(original))
            windows[index]["workload"].update(
                unique_keys=128,
                size_distribution=[dict(body_bytes=65536, objects=128)],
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

    def test_benchmark_accounting_must_agree_across_saved_observers(self):
        self.lane("bench")
        name = "bench-repeat-0/benchmark.json"
        original = self.read_json(name)
        for fields in (
            dict(rejected=64),
            dict(admitted=dict(confirmed=0, unknown=0)),
            dict(admitted=dict(confirmed=64, unknown=1)),
            dict(statuses={"201": 0}),
        ):
            windows = json.loads(json.dumps(original))
            windows[0].update(fields)
            self.json(name, windows)
            with (
                self.subTest(fields=fields),
                self.assertRaisesRegex(ValueError, "outcome accounting"),
            ):
                self.verify("bench")

    def test_pressure_statuses_preserve_error_and_507_ambiguity(self):
        self.lane("bench")
        name = "bench-repeat-0/benchmark.json"
        original = self.read_json(name)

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
            windows = json.loads(json.dumps(original))
            pressure = windows[15]
            pressure.update(
                successful=1,
                rejected=383 if outcome == "rejection" else 0,
                admitted=dict(confirmed=1, unknown=0 if outcome == "rejection" else 383),
                statuses={"201": 1, status: 383},
                latency_ms={
                    group: dict(count=1 if group == "success" else (383 if group == outcome else 0))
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

    def test_history_reference_cannot_report_write_errors(self):
        self.lane("history")
        name = "history/reference/history.json"
        steps = self.read_json(name)
        steps[0]["result"]["stats"]["stats"]["cache_write_errors"] = 1
        steps[0]["result"]["history"]["cache_write_errors"] = 1
        self.json(name, steps)
        with self.assertRaisesRegex(ValueError, "reference has write errors"):
            self.verify("history")

    def test_history_summaries_must_match_raw_counters_at_each_step(self):
        self.lane("history")
        for run in ["reference", "repeat-0-quota-1073741824", "repeat-0-quota-16777216"]:
            name = f"history/{run}/history.json"
            original = self.read_json(name)
            for index in (0, len(original) - 1):
                for counter in ("cache_hits", "cache_misses", "cache_write_errors"):
                    for owner in ("raw", "summary"):
                        steps = json.loads(json.dumps(original))
                        result = steps[index]["result"]
                        if owner == "summary":
                            result["history"][counter] += 1
                        elif counter == "cache_write_errors":
                            result["stats"]["stats"][counter] += 1
                        else:
                            result["stats"]["stats"][counter]["counts"]["Rust"] += 1
                        self.json(name, steps)
                        with (
                            self.subTest(run=run, index=index, counter=counter, owner=owner),
                            self.assertRaisesRegex(ValueError, "history summary counters differ"),
                        ):
                            self.verify("history")
            self.json(name, original)
        self.assertEqual(self.verify("history")["evidence"], "consistent")

    def test_history_warm_acceptance_requires_raw_hits_without_misses(self):
        self.lane("history")
        for run in ["reference", "repeat-0-quota-1073741824"]:
            name = f"history/{run}/history.json"
            original = self.read_json(name)
            for counter, value in [("cache_misses", 33), ("cache_hits", 0)]:
                steps = json.loads(json.dumps(original))
                result = steps[-1]["result"]
                result["stats"]["stats"][counter]["counts"]["Rust"] = value
                result["history"][counter] = value
                self.json(name, steps)
                with (
                    self.subTest(run=run, counter=counter),
                    self.assertRaisesRegex(ValueError, "history did not regain warm hits"),
                ):
                    self.verify("history")
            self.json(name, original)

        name = "history/repeat-0-quota-16777216/history.json"
        steps = self.read_json(name)
        result = steps[-1]["result"]
        result["stats"]["stats"]["cache_misses"]["counts"]["Rust"] = 33
        result["history"]["cache_misses"] = 33
        result["stats"]["stats"]["cache_write_errors"] = 1
        result["history"]["cache_write_errors"] = 1
        self.json(name, steps)
        self.assertEqual(self.verify("history")["evidence"], "consistent")

    def test_benchmark_marker_cannot_hide_empty_or_corrupt_windows(self):
        self.lane("bench")
        original = self.read_json("bench-repeat-0/benchmark.json")
        for windows in [
            [],
            original[:-1],
            [dict(original[0], successful=0), *original[1:]],
            [dict(original[0], operations=0), *original[1:]],
        ]:
            self.json("bench-repeat-0/benchmark.json", windows)
            with self.assertRaises(ValueError):
                self.verify("bench")

    def test_history_marker_cannot_replace_matched_uncached_controls(self):
        self.lane("history")
        for name, value in [
            ("history/uncached-controls.json", {}),
            ("history/reference/history.json", []),
            ("history/repeat-0-quota-16777216/history-completed.json", dict(completed=False)),
        ]:
            original = self.read_json(name)
            self.json(name, value)
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.verify("history")
            self.json(name, original)
        name = "history/repeat-0-quota-16777216/history.json"
        steps = self.read_json(name)
        steps[2]["result"]["binary_sha256"] = "f" * 64
        self.json(name, steps)
        with self.assertRaisesRegex(ValueError, "uncached control"):
            self.verify("history")

    def test_history_output_must_match_its_own_input_control(self):
        self.lane("history")
        controls = self.read_json("history/uncached-controls.json")
        self.assertEqual(len(set(controls.values())), 11)
        name = "history/repeat-0-quota-16777216/history.json"
        steps = self.read_json(name)
        correct = steps[0]["result"]["binary_sha256"]
        wrong = next(checksum for checksum in controls.values() if checksum != correct)
        steps[0]["result"]["binary_sha256"] = wrong
        self.json(name, steps)
        with self.assertRaisesRegex(ValueError, "uncached control"):
            self.verify("history")

    def test_paths_links_special_files_and_bounds(self):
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

    def test_directory_links_and_changing_evidence_fail(self):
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

    def test_history_storage_and_workload_controls(self):
        self.lane("history")
        name = "history/repeat-0-quota-16777216/history.json"
        steps = self.read_json(name)
        steps[0]["workload"]["offered_keys"] = []
        self.json(name, steps)
        with self.assertRaisesRegex(ValueError, "not matched"):
            self.verify("history")
        self.history()
        name = "history/reference/step-00-store.json"
        self.json(
            name, dict(objects={}, probe=None, metadata_records=1, body_bytes=0, charged_bytes=0)
        )
        with self.assertRaisesRegex(ValueError, "storage bounds differ"):
            self.verify("history")

    def test_cli_corruption_is_nonzero_and_never_runs_evidence(self):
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
            redirect_stdout(io.StringIO()) as output,
            redirect_stderr(io.StringIO()) as error,
        ):
            self.assertEqual(main(), 1)
        self.assertEqual(output.getvalue(), "")
        self.assertIn("Inconsistent or incomplete", error.getvalue())


if __name__ == "__main__":
    unittest.main()
