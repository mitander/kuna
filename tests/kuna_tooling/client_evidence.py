"""Accept saved client conformance observations without importing the scenario or workload."""

from kuna_tooling.evidence_files import EvidenceFiles
from kuna_tooling.evidence_identity import measurement
from kuna_tooling.evidence_json import count, digest, object_record, require
from kuna_tooling.sccache_evidence import client_statistics, hits


def verify_client(files: EvidenceFiles, prefix: str, mode: str) -> None:
    marker = files.completed(prefix + "client-completed.json")
    records = files.records(prefix + "results.json")
    build_names = ["uncached-clean", "populate", "warm", "crash-restart", "empty-restart"]
    expected_names = build_names + (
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
    require(
        [record["name"] for record in records] == expected_names, "client build inventory differs"
    )
    baseline_binary_sha256 = digest(records[0]["binary_sha256"])
    for record in records:
        name = record["name"]
        require(record["mode"] == mode, "client mode differs")
        if name in ("invalid-source", "unavailable-startup"):
            require(count(record["exit_code"]) > 0, "missing negative client control")
        else:
            require(count(record["exit_code"]) == 0, "client command failed")
        if name in build_names:
            require(
                digest(record["binary_sha256"]) == baseline_binary_sha256,
                "client output differs from uncached control",
            )
        if name in ("populate", "empty-restart", "warm", "crash-restart"):
            expected_hit_count = 33 if name in ("warm", "crash-restart") else 0
            require(
                hits(record) == expected_hit_count
                and count(client_statistics(record)["cache_write_errors"]) == 0,
                "client hit/write control differs",
            )
    if mode == "direct":
        require(marker["mode"] == "direct", "direct completion mode differs")
        return

    fault = object_record(marker["fault"])
    require(
        marker["builds"] == 5
        and fault["fault"] == "interrupted_upstream_put"
        and fault["method"] == "PUT"
        and fault["phase"] == "interrupted"
        and 0 < count(fault["forwarded_bytes"]) < count(fault["request_bytes"]),
        "trace interruption completion differs",
    )
    probe_results = {record["name"]: record for record in records[5:]}
    probe_reference = files.json(prefix + "probe-reference.json")
    require(
        probe_reference["exit_code"] == 0
        and digest(object_record(probe_reference["artifact_manifest"])["libcache_probe.rlib"])
        == digest(probe_reference["artifact_sha256"]),
        "missing uncached probe reference",
    )
    probe_sha256 = digest(probe_reference["artifact_sha256"])
    require(
        all(
            digest(probe_results[name]["artifact_sha256"]) == probe_sha256
            and probe_results[name]["artifact_manifest"] == probe_reference["artifact_manifest"]
            for name in ("interrupted", "repaired", "probe-warm", "unavailable-runtime")
        ),
        "probe repair/fallback differs from independent output",
    )
    require(
        hits(probe_results["probe-warm"]) == 1
        and client_statistics(probe_results["interrupted"])["cache_write_errors"] == 1,
        "missing interruption/repair control",
    )
    invalid_result = probe_results["invalid-source"]
    require(
        invalid_result["artifact_sha256"] is None
        and not any(
            name.endswith((".rlib", ".rmeta"))
            for name in object_record(invalid_result["artifact_manifest"])
        )
        and hits(invalid_result) == 0
        and b"E0425" in files.read(prefix + "invalid-source.log"),
        "invalid source control differs",
    )


def verify_trace(files: EvidenceFiles, binary_sha256: str, source_sha256: str) -> None:
    configuration = measurement(files, "client-identity.json", binary_sha256, source_sha256)
    require(
        configuration["mode"] == "trace"
        and configuration["repetitions"] == 1
        and configuration["build_jobs"] == 4
        and configuration["incremental"] is False
        and configuration["backend_quota_bytes"] == 1073741824,
        "trace client controls differ",
    )
    verify_client(files, "", "trace")


def verify_direct(
    files: EvidenceFiles, binary_sha256: str, source_sha256: str, repetitions: int
) -> None:
    configuration = measurement(files, "direct/client-identity.json", binary_sha256, source_sha256)
    require(
        configuration["mode"] == "direct"
        and configuration["repetitions"] == repetitions
        and configuration["build_jobs"] == 4
        and configuration["incremental"] is False
        and configuration["backend_quota_bytes"] == 1073741824,
        "direct client controls differ" if repetitions == 3 else "reuse direct controls differ",
    )
    for repetition in range(repetitions):
        prefix = f"direct/repeat-{repetition}/" if repetitions > 1 else "direct/"
        verify_client(files, prefix, "direct")
