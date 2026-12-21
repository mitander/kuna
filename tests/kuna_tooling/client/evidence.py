"""Check compiler outputs, cache statistics and HTTP traffic during a client run.

This module specifies the expected builds and artifact counts independently of the driver, so a
skipped build still fails the check. It doesn't import the driver's record types. Callers keep the
raw observations for diagnosis, not for a second pass over saved reports.
"""

import re
from collections.abc import Mapping, Sequence

from kuna_tooling.evidence_json import count, digest, object_record, require, text
from kuna_tooling.server import object_path

_WRITER_BUILDS = ("uncached-clean", "populate", "warm", "crash-restart", "empty-restart")


def require_output(result: Mapping[str, object], reference: Mapping[str, object]) -> None:
    expected_artifacts = object_record(reference["artifact_manifest"])
    # Equality alone accepts two empty inventories. These counts belong to the pinned
    # workload, independently of the producer's artifact discovery and compiler counters.
    require(
        all(
            sum(name.endswith(suffix) for name in expected_artifacts) == expected_count
            for suffix, expected_count in ((".rlib", 33), (".rmeta", 33), (".d", 34))
        ),
        "client artifact inventory differs",
    )
    for value in expected_artifacts.values():
        digest(value)
    require(
        result["exit_code"] == 0
        and result["argv"] == ["cargo", "build", "--locked", "--offline", "-j", "4", "--bin", "rg"]
        and digest(result["binary_sha256"]) == digest(reference["binary_sha256"])
        and object_record(result["artifact_manifest"]) == expected_artifacts,
        "client output differs from this worker's uncached control",
    )


def _statistics(result: Mapping[str, object]) -> dict[str, object]:
    envelope = object_record(result["stats"])
    return object_record(envelope["stats"])


def _counts(statistics: Mapping[str, object], counter: str) -> dict[str, object]:
    group = object_record(statistics[counter])
    return object_record(group["counts"])


def _hits(result: Mapping[str, object]) -> int:
    values = _counts(_statistics(result), "cache_hits")
    return sum(count(value) for value in values.values())


def _verify_cached_build_counts(result: Mapping[str, object], expected_hits: int) -> None:
    statistics = _statistics(result)
    hit_count = _hits(result)
    miss_count = sum(count(value) for value in _counts(statistics, "cache_misses").values())
    require(
        hit_count + miss_count == 33
        and hit_count == expected_hits
        and count(statistics["cache_write_errors"]) == 0
        and count(statistics["cache_writes"]) == miss_count,
        "client hit/write control differs",
    )


def verify_writer(records: Sequence[Mapping[str, object]]) -> None:
    require(
        [record["name"] for record in records] == list(_WRITER_BUILDS),
        "writer build inventory differs",
    )
    uncached_reference = records[0]
    for record in records:
        require_output(record, uncached_reference)

    for cached_build in records[1:]:
        expected_hits = 33 if cached_build["name"] in ("warm", "crash-restart") else 0
        _verify_cached_build_counts(cached_build, expected_hits)


def verify_workers(layouts: Sequence[Mapping[str, object]]) -> None:
    require(
        len(layouts) == 2
        and all(
            len({layout[field] for layout in layouts}) == 2
            for field in ("source_root", "target", "client_socket", "client_configuration")
        ),
        "client workers do not have independent paths",
    )
    for layout in layouts:
        environment = object_record(layout["environment"])
        require(
            layout["source_commit"] == "e89fff89ac9af12e8d4ce9d5fd07beb408ca730f"
            and layout["lockfile_sha256"]
            == "7a7d39cda8a03930e578f1dbb724e055771901842eca239e03b01e19da946a64"
            and environment["RUSTFLAGS"] is None
            and environment["CARGO_ENCODED_RUSTFLAGS"] is None
            and environment["CARGO_INCREMENTAL"] == "0"
            and environment["RUSTUP_TOOLCHAIN"] == "1.98.0",
            "client source or compiler environment differs",
        )


def verify_faults(
    records: Sequence[Mapping[str, object]],
    reference: Mapping[str, object],
    trace: Sequence[Mapping[str, object]],
    invalid_log: bytes,
) -> None:
    require(
        [record["name"] for record in records]
        == [
            *_WRITER_BUILDS,
            "interrupted",
            "repaired",
            "probe-warm",
            "invalid-source",
            "unavailable-runtime",
            "unavailable-startup",
        ],
        "client fault inventory differs",
    )
    writer_build_count = len(_WRITER_BUILDS)
    verify_writer(records[:writer_build_count])

    artifacts = object_record(reference["artifact_manifest"])
    require(
        reference["exit_code"] == 0
        and set(artifacts) == {"libcache_probe.rlib", "cache_probe.d"}
        and digest(artifacts["libcache_probe.rlib"]) == digest(reference["artifact_sha256"]),
        "missing uncached probe reference",
    )
    for value in artifacts.values():
        digest(value)

    probes = {record["name"]: record for record in records[writer_build_count:]}
    for name in ("interrupted", "repaired", "probe-warm", "unavailable-runtime"):
        result = probes[name]
        require(
            result["exit_code"] == 0
            and digest(result["artifact_sha256"]) == digest(reference["artifact_sha256"])
            and result["artifact_manifest"] == artifacts,
            "probe output differs from its uncached control",
        )

    for name, expected_hits, expected_writes, expected_errors in (
        ("interrupted", 0, 0, 1),
        ("repaired", 0, 1, 0),
        ("probe-warm", 1, 0, 0),
    ):
        statistics = _statistics(probes[name])
        require(
            _hits(probes[name]) == expected_hits
            and sum(count(value) for value in _counts(statistics, "cache_misses").values())
            == 1 - expected_hits
            and count(statistics["cache_writes"]) == expected_writes
            and count(statistics["cache_write_errors"]) == expected_errors,
            "missing interruption/repair control",
        )

    invalid = probes["invalid-source"]
    require(
        count(invalid["exit_code"]) > 0
        and invalid["artifact_sha256"] is None
        and not any(
            name.endswith((".rlib", ".rmeta"))
            for name in object_record(invalid["artifact_manifest"])
        )
        and _hits(invalid) == 0
        and b"E0425" in invalid_log,
        "invalid source control differs",
    )
    require(count(probes["unavailable-startup"]["exit_code"]) > 0, "missing startup rejection")

    _verify_repair(trace)


def _verify_repair(trace: Sequence[Mapping[str, object]]) -> None:
    path = interrupted_upload_path(trace)
    transfers = [
        event
        for event in trace
        if (event.get("fault") or event["phase"] in ("repaired", "probe-warm"))
        and event["method"] in ("GET", "PUT")
        and event["path"] != "/rust-ci/v1/.sccache_check"
    ]
    # Handlers append after sending their replies, not necessarily in request order.
    transfers.sort(key=lambda event: count(event.get("request_number")))
    require(
        len({event["request_number"] for event in transfers}) == len(transfers)
        and [
            (event["phase"], event["method"], event["path"], event.get("status"))
            for event in transfers
        ]
        == [
            ("interrupted", "PUT", path, None),
            ("repaired", "GET", path, 404),
            ("repaired", "PUT", path, 201),
            ("probe-warm", "GET", path, 200),
        ],
        "missing or out-of-order repair of interrupted object",
    )

    # Recompiling the same outputs can produce a different archive. Only the repair was published.
    _, _, repair, warm = transfers
    require(
        0 < count(repair.get("request_bytes")) == count(warm.get("response_bytes"))
        and digest(repair.get("request_sha256")) == digest(warm.get("response_sha256")),
        "warm download differs from repaired archive",
    )


def interrupted_upload_path(trace: Sequence[Mapping[str, object]]) -> str:
    """Identify the one physically observed, timely retired interruption before allowing repair."""
    faults = [record for record in trace if record.get("fault")]
    require(
        len(faults) == 1
        and faults[0]["fault"] == "interrupted_upstream_put"
        and faults[0]["method"] == "PUT"
        and faults[0]["phase"] == "interrupted"
        and 0 < count(faults[0]["forwarded_bytes"]) < count(faults[0]["request_bytes"])
        and count(faults[0].get("private_prefix_bytes")) == count(faults[0]["forwarded_bytes"])
        and count(faults[0].get("private_retirement_ns")) <= 2_000_000_000,
        "missing interrupted upload observation",
    )
    path = text(faults[0]["path"])
    key = path.rsplit("/", 1)[-1]
    require(
        re.fullmatch(r"[0-9a-f]{64}", key) is not None and path == object_path(key),
        "invalid interrupted object path",
    )
    return path


def verify_startup(traces: Sequence[Sequence[Mapping[str, object]]]) -> None:
    require(len(traces) == 2, "missing simultaneous workers")
    put_attempts: list[tuple[int, Mapping[str, object]]] = []
    for worker_index, trace in enumerate(traces):
        probes = [
            record
            for record in trace
            if record["phase"] == "simultaneous-probe-startup"
            and record["path"] == "/rust-ci/v1/.sccache_check"
        ]
        if worker_index == 1:
            require(
                all(
                    record["phase"] == "simultaneous-probe-startup"
                    and (
                        (
                            record["path"] == "/rust-ci/v1/.sccache_check"
                            and record["method"] in ("GET", "PUT")
                        )
                        or (record["path"] == "/rust-ci/v1/" and record["method"] == "PROPFIND")
                    )
                    for record in trace
                ),
                "startup-only worker sent non-probe traffic",
            )
        for method, statuses in (("GET", {200, 404}), ("PUT", {200, 201, 204, 409})):
            attempts = [record for record in probes if record["method"] == method]
            require(
                bool(attempts) and all(record.get("status") in statuses for record in attempts),
                "missing simultaneous worker probes or unexpected response",
            )
            if method == "PUT":
                put_attempts.extend((worker_index, record) for record in attempts)

    published = {
        (worker_index, count(record["request_bytes"]), digest(record["request_sha256"]))
        for worker_index, record in put_attempts
        if record["status"] in {200, 201, 204}
    }
    require(bool(published), "missing successful simultaneous probe write")
    for worker_index, record in put_attempts:
        if record["status"] == 409:
            matching_write = (
                1 - worker_index,
                count(record["request_bytes"]),
                digest(record["request_sha256"]),
            )
            require(
                matching_write in published,
                "simultaneous probe conflict has no matching successful write",
            )


def verify_reader(
    records: Sequence[Mapping[str, object]], writer_reference: Mapping[str, object]
) -> None:
    require(
        [record["name"] for record in records]
        == ["reader-warm", "reader-miss-control", "reader-miss"],
        "reader build inventory differs",
    )
    warm, uncached_miss_reference, miss = records
    require_output(warm, writer_reference)
    require_output(uncached_miss_reference, uncached_miss_reference)
    require_output(miss, uncached_miss_reference)

    warm_statistics = _statistics(warm)
    miss_statistics = _statistics(miss)
    require(
        _hits(warm) == 33
        and count(warm_statistics["cache_writes"]) == 0
        and count(warm_statistics["cache_write_errors"]) == 0
        and _hits(miss) == 0
        and sum(count(value) for value in _counts(miss_statistics, "cache_misses").values()) == 33
        and count(miss_statistics["cache_writes"]) == 0
        and count(miss_statistics["cache_write_errors"]) == 33,
        "reader output or read-only counters differ",
    )
