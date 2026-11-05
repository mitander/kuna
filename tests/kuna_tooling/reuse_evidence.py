"""Accept worker-local reuse controls independently of worker orchestration and records."""

import json
import math
from collections.abc import Mapping

from kuna_tooling.evidence_files import EvidenceFiles
from kuna_tooling.evidence_json import count, digest, number, object_record, records, require, text
from kuna_tooling.sccache_evidence import client_counts, client_statistics, hits


def verify_reuse(files: EvidenceFiles, configuration: Mapping[str, object]) -> int:
    prefix = "reuse/"
    marker = files.completed(prefix + "completed.json")
    require(
        marker.get("phase") == "reuse" and marker.get("workers") == 2,
        "incomplete client reuse qualification",
    )
    require(
        configuration["build"]
        == ["cargo", "build", "--locked", "--offline", "-j", "4", "--bin", "rg"]
        and configuration["incremental"] is False
        and configuration["rustflags"] is None
        and configuration["cargo_encoded_rustflags"] is None
        and configuration["normalization"] == "none"
        and configuration["key_prefix"] == "rust-ci/v1",
        "qualification workload controls differ",
    )
    worker_layouts = records(configuration["workers"])
    require(
        len(worker_layouts) == 2
        and all(
            len({layout[field] for layout in worker_layouts}) == 2
            for field in ("source_root", "target", "client_socket", "client_configuration")
        ),
        "qualification workers do not have independent paths",
    )
    for layout in worker_layouts:
        environment = object_record(layout["environment"])
        require(
            layout["source_commit"] == "e89fff89ac9af12e8d4ce9d5fd07beb408ca730f"
            and layout["lockfile_sha256"]
            == "7a7d39cda8a03930e578f1dbb724e055771901842eca239e03b01e19da946a64"
            and environment["RUSTFLAGS"] is None
            and environment["CARGO_ENCODED_RUSTFLAGS"] is None
            and environment["CARGO_INCREMENTAL"] == "0"
            and environment["RUSTUP_TOOLCHAIN"] == "1.98.0",
            "qualification worker source or compiler environment differs",
        )

    workers: dict[str, dict[str, dict[str, object]]] = {}
    for worker in ("a", "b"):
        build_records = files.records(prefix + worker + "/results.json")
        expected_build_names = [
            "uncached-reference",
            *(["populate"] if worker == "a" else ["cross-root"]),
            "same-root-warm",
            "valid-probe",
            "warm-probe",
            "invalid-source",
        ]
        require(
            [record["name"] for record in build_records] == expected_build_names,
            "qualification build inventory differs",
        )
        build_results = {text(record["name"]): record for record in build_records}
        workers[worker] = build_results
        uncached_result = build_records[0]
        expected_artifact_manifest = object_record(uncached_result["artifact_manifest"])
        require(
            all(
                sum(name.endswith(suffix) for name in expected_artifact_manifest)
                == expected_artifact_count
                for suffix, expected_artifact_count in ((".rlib", 33), (".rmeta", 33), (".d", 34))
            ),
            "qualification artifact inventory differs",
        )
        for value in expected_artifact_manifest.values():
            digest(value)
        for record in build_records[:3]:
            require(
                all(
                    field in record
                    for field in ("exit_code", "binary_sha256", "artifact_manifest", "seconds")
                ),
                "missing client build observations",
            )
            require(
                record["exit_code"] == 0
                and digest(record["binary_sha256"]) == digest(uncached_result["binary_sha256"])
                and record["artifact_manifest"] == expected_artifact_manifest,
                "qualification output differs from this worker's uncached control",
            )
            elapsed_seconds = number(record["seconds"])
            require(
                math.isfinite(elapsed_seconds) and elapsed_seconds >= 0,
                "invalid qualification elapsed time",
            )
        require(
            hits(build_results["same-root-warm"]) == 33
            and client_statistics(build_results["same-root-warm"])["cache_write_errors"] == 0,
            "qualification lost same-root warm hits",
        )
        probe_reference = files.json(prefix + worker + "/probe-reference.json")
        require(
            probe_reference["exit_code"] == 0
            and digest(object_record(probe_reference["artifact_manifest"])["libcache_probe.rlib"])
            == digest(probe_reference["artifact_sha256"]),
            "missing uncached probe reference",
        )
        for name in ("valid-probe", "warm-probe"):
            require(
                build_results[name]["exit_code"] == 0
                and digest(build_results[name]["artifact_sha256"])
                == digest(probe_reference["artifact_sha256"])
                and build_results[name]["artifact_manifest"]
                == probe_reference["artifact_manifest"],
                "probe output differs from its uncached control",
            )
        population_statistics = client_statistics(build_results["valid-probe"])
        warm_statistics = client_statistics(build_results["warm-probe"])
        require(
            hits(build_results["valid-probe"]) == 0
            and hits(build_results["warm-probe"]) == 1
            and sum(
                count(value)
                for value in client_counts(population_statistics, "cache_misses").values()
            )
            == 1
            and sum(
                count(value) for value in client_counts(warm_statistics, "cache_misses").values()
            )
            == 0
            and count(population_statistics["cache_writes"]) == 1
            and count(warm_statistics["cache_writes"]) == 0
            and population_statistics["cache_write_errors"] == 0
            and warm_statistics["cache_write_errors"] == 0,
            "probe population or warm-hit control differs",
        )
        invalid_result = build_results["invalid-source"]
        require(
            invalid_result["exit_code"] != 0
            and invalid_result["artifact_sha256"] is None
            and hits(invalid_result) == 0
            and not any(
                name.endswith((".rlib", ".rmeta"))
                for name in object_record(invalid_result["artifact_manifest"])
            )
            and b"E0425" in files.read(prefix + worker + "/invalid-source.log"),
            "missing invalid-compilation control",
        )

    reuse_summary = files.json(prefix + "summary.json")
    for name, result in (
        ("same_root", workers["a"]["same-root-warm"]),
        ("cross_root", workers["b"]["cross-root"]),
        ("worker_b_warm", workers["b"]["same-root-warm"]),
    ):
        hit_count = hits(result)
        miss_counts = client_counts(client_statistics(result), "cache_misses")
        miss_count = sum(count(value) for value in miss_counts.values())
        require(hit_count + miss_count == 33, "reuse compilation inventory differs")
        require(
            object_record(reuse_summary[name])["hits"] == hit_count
            and object_record(reuse_summary[name])["misses"] == miss_count
            and object_record(reuse_summary[name])["hit_fraction"]
            == hit_count / (hit_count + miss_count),
            "reuse observations differ",
        )
    probe_writes: list[tuple[str, dict[str, object]]] = []
    for worker in ("a", "b"):
        http_records = [
            object_record(json.loads(line))
            for line in files.read(prefix + worker + "/http.jsonl").splitlines()
        ]
        http_probes = [
            record
            for record in http_records
            if record["phase"] == "simultaneous-probe-startup"
            and record["path"] == "/rust-ci/v1/.sccache_check"
        ]
        for method, statuses in (("GET", {200, 404}), ("PUT", {200, 201, 204, 409})):
            attempts = [record for record in http_probes if record["method"] == method]
            require(
                bool(attempts) and all(record["status"] in statuses for record in attempts),
                "missing simultaneous worker probes or unexpected response",
            )
            if method == "PUT":
                probe_writes.extend((worker, record) for record in attempts)

    # Simultaneous clients share the fixed startup key. A legitimate 409 is not publication:
    # require a matching successful write in this same startup pair, not merely client exit zero.
    published = {
        (worker, count(record["request_bytes"]), digest(record["request_sha256"]))
        for worker, record in probe_writes
        if record["status"] in {200, 201, 204}
    }
    require(bool(published), "missing successful simultaneous probe write")
    for worker, record in probe_writes:
        if record["status"] == 409:
            other = "b" if worker == "a" else "a"
            require(
                (other, count(record["request_bytes"]), digest(record["request_sha256"]))
                in published,
                "simultaneous probe conflict has no matching successful write",
            )
    return len(workers)
