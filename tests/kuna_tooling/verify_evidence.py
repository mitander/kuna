#!/usr/bin/env python3
"""Check saved Linux results without running binaries. Queue success needs separate confirmation."""

import argparse
import hashlib
import json
import math
import os
import re
import stat
import sys
from collections.abc import Generator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import BinaryIO, Literal, TypedDict

sys.dont_write_bytecode = True
from kuna_tooling.client_history import (  # noqa: E402
    METADATA_ENTRIES_MAX,
    QUOTAS_BYTES,
    build_history,
)
from kuna_tooling.evidence_json import (  # noqa: E402
    array,
    number,
    object_record,
    text,
)
from kuna_tooling.evidence_json import (  # noqa: E402
    records as object_records,
)
from kuna_tooling.source import ROOT, source_paths  # noqa: E402

JSON_BYTES_MAX = 4 * 1024 * 1024
TOTAL_BYTES_MAX = 512 * 1024 * 1024
FILES_MAX = 4000


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def digest(value: object) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError("invalid SHA-256 identity")
    return value


def count(value: object) -> int:
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ValueError("invalid observation count")
    return value


class CommonReport(TypedDict):
    """Observed source inventory and retained executable identity."""

    source_files: int
    binary_sha256: str


class SuiteReport(TypedDict):
    """Independent suite observations; consistency is not proof of queue success."""

    evidence: Literal["consistent"]
    lane: str
    benchmark_windows: int
    history_steps: int
    reuse_workers: int
    queue_outcome: Literal["not_verified"]


class ComparisonReport(TypedDict):
    """Comparison measurements are outside the retained verifier's current checks."""

    evidence: Literal["completion_and_identity_only"]


class LaneReport(CommonReport, SuiteReport):
    """Original single-lane verification result."""


class AssembledReport(CommonReport):
    """Ordered selected-suite observations and shared retained identities."""

    evidence: Literal["consistent"]
    suites: dict[str, SuiteReport | ComparisonReport]
    queue_outcome: Literal["not_verified"]


class EvidenceFiles:
    """Limit reads under a root the caller keeps unchanged, without following artifact links."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.budgeted_bytes = 0
        self.file_read_count = 0

    @contextmanager
    def file(
        self, relative: str, limit_bytes: int = JSON_BYTES_MAX
    ) -> Generator[tuple[BinaryIO, int], None, None]:
        require(0 < len(relative.encode()) <= 4096, "invalid evidence path")
        path_parts = relative.split("/")
        require(
            len(path_parts) <= 64
            and all(part not in ("", ".", "..") for part in path_parts)
            and all(character.isprintable() for character in relative),
            "unsafe evidence path",
        )

        self.file_read_count += 1
        require(self.file_read_count <= FILES_MAX, "evidence file count exceeds bound")

        with ExitStack() as opened_descriptors:
            directory_fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            opened_descriptors.callback(os.close, directory_fd)
            for part in path_parts[:-1]:
                directory_fd = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory_fd
                )
                opened_descriptors.callback(os.close, directory_fd)
            file_fd = os.open(
                path_parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd
            )
            opened_descriptors.callback(os.close, file_fd)

            file_stat_before = os.fstat(file_fd)
            require(
                stat.S_ISREG(file_stat_before.st_mode) and file_stat_before.st_nlink == 1,
                "evidence must be standalone regular files",
            )
            require(file_stat_before.st_size <= limit_bytes, "evidence file exceeds byte bound")

            self.budgeted_bytes += file_stat_before.st_size
            require(
                self.budgeted_bytes <= TOTAL_BYTES_MAX, "evidence reads exceed total byte bound"
            )

            with os.fdopen(os.dup(file_fd), "rb") as stream:
                yield stream, file_stat_before.st_size

            file_stat_after = os.fstat(file_fd)
            require(
                (
                    file_stat_before.st_size,
                    file_stat_before.st_mtime_ns,
                    file_stat_before.st_ctime_ns,
                )
                == (
                    file_stat_after.st_size,
                    file_stat_after.st_mtime_ns,
                    file_stat_after.st_ctime_ns,
                ),
                "evidence changed during verification",
            )

    def read(self, relative: str) -> bytes:
        with self.file(relative) as (stream, file_size_bytes):
            file_contents = stream.read(file_size_bytes + 1)
            require(len(file_contents) == file_size_bytes, "evidence file size changed")
            return file_contents

    def sha256(self, relative: str, limit_bytes: int = JSON_BYTES_MAX) -> str:
        with self.file(relative, limit_bytes) as (stream, file_size_bytes):
            hasher = hashlib.sha256()
            remaining_bytes = file_size_bytes

            while remaining_bytes:
                block = stream.read(min(65536, remaining_bytes))
                require(bool(block), "evidence file truncated")
                hasher.update(block)
                remaining_bytes -= len(block)

            require(not stream.read(1), "evidence file grew")
            return hasher.hexdigest()

    def json(self, relative: str) -> dict[str, object]:
        return object_record(json.loads(self.read(relative)))

    def records(self, relative: str) -> list[dict[str, object]]:
        return object_records(json.loads(self.read(relative)))

    def completed(self, relative: str) -> dict[str, object]:
        value = self.json(relative)
        require(value.get("completed") is True, "missing completion in " + relative)
        return value


def measurement(
    files: EvidenceFiles, name: str, binary_sha256: str, source_sha256: str
) -> dict[str, object]:
    measurement_identity = files.json(name)
    require(
        measurement_identity["binary_sha256"] == binary_sha256
        and measurement_identity["source_manifest_sha256"] == source_sha256,
        "measurement source/binary identity differs",
    )

    configuration = object_record(measurement_identity["configuration"])
    configuration_sha256 = hashlib.sha256(
        json.dumps(configuration, sort_keys=True).encode()
    ).hexdigest()
    require(
        digest(measurement_identity["configuration_sha256"]) == configuration_sha256,
        "measurement configuration digest differs",
    )
    return configuration


def verify_source(
    files: EvidenceFiles, source: EvidenceFiles, summary: Mapping[str, object]
) -> int:
    manifest_bytes = files.read("source-sha256.txt")
    require(
        hashlib.sha256(manifest_bytes).hexdigest() == digest(summary["source_manifest_sha256"]),
        "source manifest digest differs",
    )

    source_checksums: dict[str, str] = {}
    for line in manifest_bytes.decode().splitlines():
        checksum, separator, relative = line.partition("  ")
        require(
            bool(separator) and relative not in source_checksums, "invalid/duplicate source record"
        )
        source_checksums[relative] = digest(checksum)
    require(0 < len(source_checksums) <= FILES_MAX, "source manifest count exceeds bound")
    require(
        set(source_checksums) == set(source_paths(source.root)), "source path inventory differs"
    )

    for relative, expected_sha256 in source_checksums.items():
        require(source.sha256(relative) == expected_sha256, "source contents differ: " + relative)
    return len(source_checksums)


def replay_integer(value: object, bits: int) -> int:
    if type(value) is not int or not 0 <= value < 2**bits:
        raise ValueError("invalid replay integer")
    return value


def verify_debug_page(page: Mapping[str, object]) -> None:
    require(
        type(page) is dict
        and set(page)
        == {
            "schema_version",
            "event_position",
            "reserved_bytes",
            "stored_bytes",
            "disk_bytes_max",
            "admission_rejection_count",
            "stale_count",
            "last_admission_failure",
            "uploads",
            "readers",
            "entries",
            "next_slot",
            "transfers_truncated",
        },
        "incomplete fixed-history page",
    )
    require(replay_integer(page["schema_version"], 32) == 1, "unsupported Core page schema")
    for field in (
        "event_position",
        "reserved_bytes",
        "stored_bytes",
        "disk_bytes_max",
        "admission_rejection_count",
        "stale_count",
    ):
        replay_integer(page[field], 64)
    require(
        page["disk_bytes_max"] == 1024
        and replay_integer(page["reserved_bytes"], 64) + replay_integer(page["stored_bytes"], 64)
        <= replay_integer(page["disk_bytes_max"], 64)
        and page["last_admission_failure"] is None
        and page["next_slot"] is None
        and page["transfers_truncated"] is False,
        "fixed-history page bounds differ",
    )

    # Neither stop has an active transfer. Core's own tests check relationships between pools.
    for field in ("uploads", "readers"):
        require(page[field] == [None] * 16, "fixed-history transfers differ")
    entries = array(page["entries"])
    require(
        len(entries) == 16 and entries[4:] == [None] * 12,
        "fixed-history entry page differs",
    )
    for slot, raw_entry in enumerate(entries[:4]):
        entry = object_record(raw_entry)
        require(
            set(entry) == {"slot", "generation", "state", "body_bytes", "reader_count"},
            "incomplete fixed-history entry",
        )
        require(replay_integer(entry["slot"], 32) == slot, "fixed-history entry slot differs")
        replay_integer(entry["generation"], 64)
        replay_integer(entry["body_bytes"], 64)
        replay_integer(entry["reader_count"], 32)
        require(
            entry["state"] in ("free", "private", "live", "retired", "garbage"),
            "invalid fixed-history entry state",
        )


def replay_source_sha256(source: EvidenceFiles) -> str:
    # Bookmark schema 2 hashes sorted product inputs, not the lane manifest:
    # path NUL contents NUL for each input.
    configuration_paths = {
        "Cargo.toml",
        "Cargo.lock",
        "rust-toolchain.toml",
        "rustfmt.toml",
        "rustfmt-nightly.toml",
        ".cargo/config.toml",
        "dprint.json",
        "ruff.toml",
    }
    source_hasher = hashlib.sha256()

    # Rust Path ordering compares components: files/faults.rs sorts before files.rs.
    for relative in sorted(source_paths(source.root), key=lambda path: Path(path).parts):
        if relative.startswith("crates/") or relative in configuration_paths:
            source_hasher.update(relative.encode())
            source_hasher.update(b"\0")
            source_hasher.update(source.read(relative))
            source_hasher.update(b"\0")
    return source_hasher.hexdigest()


def verify_replay(files: EvidenceFiles, source: EvidenceFiles) -> None:
    replay_bytes = files.read("replay.json")
    require(replay_bytes == files.read("replay-again.json"), "exact-artifact replay differs")

    capture = object_record(json.loads(replay_bytes))
    require(
        set(capture) == {"status", "bookmark", "simulation", "debug"}
        and capture["status"] == "passed",
        "incomplete or failed replay capture",
    )

    bookmark = object_record(capture["bookmark"])
    require(
        set(bookmark)
        == {
            "schema_version",
            "source_sha256",
            "compiler_version",
            "target",
            "config",
            "initial_state",
            "scheduler_version",
            "seed",
            "event_prefix",
            "debug_stage",
        },
        "incomplete replay bookmark",
    )
    require(
        replay_integer(bookmark["schema_version"], 32) == 2
        and replay_integer(bookmark["seed"], 64) == 7
        and replay_integer(bookmark["event_prefix"], 32) == 1000
        and replay_integer(bookmark["scheduler_version"], 32) in (3, 4)
        and bookmark["initial_state"] == "two_complete_values_v1"
        and bookmark["debug_stage"] == "complete"
        and bookmark["config"]
        == {"disk_bytes_max": 512, "entries_max": 4, "uploads_max": 2, "readers_max": 2},
        "unsupported replay bookmark",
    )
    require(
        digest(bookmark["source_sha256"]) == replay_source_sha256(source),
        "replay source identity differs",
    )
    for field in ("compiler_version", "target"):
        value = bookmark[field]
        require(
            type(value) is str and 0 < len(value) <= 256 and value.isprintable(),
            "missing replay build identity",
        )

    simulation = object_record(capture["simulation"])
    require(
        set(simulation)
        == {"signature", "events", "coverage", "published_count", "semantic_coverage"},
        "incomplete simulation result",
    )
    replay_integer(simulation["signature"], 64)
    event_count = replay_integer(simulation["events"], 32)
    require(
        event_count == bookmark["event_prefix"]
        and replay_integer(simulation["published_count"], 32) <= event_count
        and replay_integer(simulation["coverage"], 16) & ~0x1FFF == 0,
        "simulation result differs from replay bookmark",
    )

    semantic_coverage = object_record(simulation["semantic_coverage"])
    require(
        set(semantic_coverage)
        == {
            "cancel_with_pending_io",
            "stale_completion_after_reuse",
            "failed_publication",
            "replacement_with_pinned_reader",
            "metadata_exhaustion",
            "failed_write_after_partial",
        },
        "incomplete semantic coverage",
    )
    for value in semantic_coverage.values():
        replay_integer(value, 32)

    debug = object_record(capture["debug"])
    require(
        set(debug) == {"schema_version", "stage", "cancelled", "reused", "stale_accepted", "final"}
        and replay_integer(debug["schema_version"], 32) == 1
        and debug["stage"] == bookmark["debug_stage"]
        and type(debug["reused"]) is dict
        and set(debug["reused"]) == {"slot", "generation"},
        "incomplete or unsupported fixed-history result",
    )
    replay_integer(object_record(debug["reused"])["slot"], 32)
    replay_integer(object_record(debug["reused"])["generation"], 64)
    for stop in ("cancelled", "final"):
        verify_debug_page(object_record(debug[stop]))

    # Use the reviewed expected result instead of reimplementing the debug flow.
    expected_history = source.json("crates/kuna-server/src/snapshots/cancel_reuse.json")
    observed_history = {
        "schema_version": debug["schema_version"],
        "cancelled": {
            field: object_record(debug["cancelled"])[field]
            for field in ("event_position", "reserved_bytes", "stored_bytes")
        },
        "reused_generation": object_record(debug["reused"])["generation"],
        "stale_accepted": debug["stale_accepted"],
        "complete": {
            field: object_record(debug["final"])[field]
            for field in ("event_position", "reserved_bytes", "stored_bytes", "stale_count")
        },
    }
    require(
        type(debug["stale_accepted"]) is bool and observed_history == expected_history,
        "fixed debug history differs from semantic expectation",
    )


def client_statistics(result: Mapping[str, object]) -> dict[str, object]:
    envelope = object_record(result["stats"])
    return object_record(envelope["stats"])


def client_counts(statistics: Mapping[str, object], counter: str) -> dict[str, object]:
    group = object_record(statistics[counter])
    return object_record(group["counts"])


def hits(result: Mapping[str, object]) -> int:
    values = client_counts(client_statistics(result), "cache_hits")
    return sum(count(value) for value in values.values())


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
    else:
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


def benchmark_windows() -> list[tuple[str, int, int, int, bool, bool]]:
    # List expected workloads here instead of deriving them from benchmark() results.
    windows = [
        (method, size_bytes, concurrency, operation_count, False, False)
        for size_bytes, operation_count in [(4096, 64), (1048576, 32), (8388608, 16)]
        for concurrency in (1, 8)
        for method in ("PUT", "GET")
    ]
    return [
        *windows,
        ("PUT", 65536, 8, 128, False, False),
        ("GET", 65536, 8, 128, False, False),
        ("GET", 1048576, 1, 16, False, False),
        ("PUT", 65536, 8, 384, True, False),
        ("PUT", 65536, 8, 384, True, False),
        ("PUT", 65536, 8, 384, True, True),
    ]


def verify_benchmark_outcomes(window: Mapping[str, object]) -> None:
    offered_count = count(window["offered"])
    successful_count = count(window["successful"])
    outcome_counts = {
        name: count(object_record(value)["count"])
        for name, value in object_record(window["latency_ms"]).items()
    }
    require(
        set(outcome_counts) == {"success", "rejection", "miss", "error", "timeout"},
        "benchmark outcome inventory differs",
    )

    status_counts = {
        status: count(value) for status, value in object_record(window["statuses"]).items()
    }
    success_status = "201" if window["method"] == "PUT" else "200"
    require(
        all(
            re.fullmatch(r"[1-5][0-9]{2}|None", status)
            and (not status.startswith("2") or status == success_status)
            for status in status_counts
        ),
        "invalid benchmark status inventory",
    )

    require(
        offered_count
        == window["operations"]
        == sum(outcome_counts.values())
        == sum(status_counts.values())
        and successful_count == outcome_counts["success"] == status_counts.get(success_status, 0)
        and count(window["rejected"]) == outcome_counts["rejection"]
        and count(object_record(window["admitted"])["confirmed"]) == successful_count
        and count(object_record(window["admitted"])["unknown"])
        == offered_count - successful_count - outcome_counts["rejection"],
        "benchmark outcome accounting differs",
    )

    miss_count = status_counts.get("404", 0) if window["method"] == "GET" else 0
    known_rejection_count = sum(status_counts.get(status, 0) for status in ("409", "413", "503"))

    # Saved windows omit response bodies. A 507 can be an error or a rejection.
    # Check that the recorded split is consistent. Without the body, it can't prove rejection.
    rejected_507_count = outcome_counts["rejection"] - known_rejection_count
    require(
        0 <= rejected_507_count <= status_counts.get("507", 0)
        and outcome_counts["timeout"] <= status_counts.get("None", 0),
        "benchmark status/outcome classifications differ",
    )

    classified_statuses = {success_status, "409", "413", "503", "507", "None"}
    if window["method"] == "GET":
        classified_statuses.add("404")
    known_error_count = sum(
        value for status, value in status_counts.items() if status not in classified_statuses
    )
    expected_error_count = (
        known_error_count
        + status_counts.get("507", 0)
        - rejected_507_count
        + status_counts.get("None", 0)
        - outcome_counts["timeout"]
    )
    require(
        outcome_counts["miss"] == miss_count and outcome_counts["error"] == expected_error_count,
        "benchmark status/outcome classifications differ",
    )

    require(
        successful_count > 0 and (bool(window["pressure"]) or successful_count == offered_count),
        "benchmark lacks required healthy progress",
    )


def verify_benchmark(files: EvidenceFiles, configuration: Mapping[str, object]) -> int:
    repetition_count = count(configuration["repetitions"])
    require(
        1 <= repetition_count <= 5
        and configuration["response_hashing"] is True
        and configuration["transfer_quota_bytes"] == 1073741824
        and configuration["pressure_quota_bytes"] == 16777216,
        "invalid benchmark controls",
    )
    require(
        files.completed("benchmark-completed.json")["repetitions"] == repetition_count,
        "benchmark repetition count differs",
    )

    for repetition in range(repetition_count):
        windows = files.records(f"bench-repeat-{repetition}/benchmark.json")
        require(len(windows) == 18, "incomplete benchmark windows")
        for window_index, (window, expected_window) in enumerate(
            zip(windows, benchmark_windows(), strict=True)
        ):
            require(
                tuple(
                    window[key]
                    for key in (
                        "method",
                        "size_bytes",
                        "concurrency",
                        "operations",
                        "pressure",
                        "inspection",
                    )
                )
                == expected_window,
                "benchmark workload differs",
            )
            verify_benchmark_outcomes(window)

            offered_count = count(window["offered"])
            workload = object_record(window["workload"])
            key_count = 16 if window_index in (12, 13) else offered_count
            body_bytes = number(window["size_bytes"])
            require(
                count(workload["unique_keys"]) == key_count
                and workload["size_distribution"]
                == [{"body_bytes": body_bytes, "objects": key_count}]
                and count(workload["unique_body_bytes"]) == key_count * body_bytes
                and count(workload["retained_payload_bytes"]) == key_count * body_bytes
                and count(workload["expected_digest_bytes"]) == key_count * 32
                and count(workload["reused_operations"]) == offered_count - key_count
                and count(workload["first_offered_put_keys"])
                == (key_count if window["method"] == "PUT" else 0)
                and count(workload["repeated_put_attempts"])
                == (offered_count - key_count if window["method"] == "PUT" else 0),
                "benchmark cardinality/size/reuse controls differ",
            )

        page_advice_file_count = object_record(windows[14]["workload"])["page_advice_files"]
        require(
            isinstance(page_advice_file_count, (int, float)) and page_advice_file_count > 0,
            "missing cold-page advice observation",
        )
        require(
            [window.get("comparison") for window in windows[-2:]] == ["inspection_pair"] * 2
            and [window.get("initial_store") for window in windows[-2:]] == ["empty"] * 2,
            "missing matched inspection pair",
        )
    return repetition_count * 18


def verify_history(files: EvidenceFiles, configuration: Mapping[str, object]) -> int:
    history_inputs: list[dict[str, object]] = [
        {**asdict(build), "rustflags": build.rustflags} for build in build_history()
    ]
    repetition_count = count(configuration["repetitions"])
    require(
        1 <= repetition_count <= 3
        and configuration["inputs"] == history_inputs
        and configuration["quotas_bytes"] == list(QUOTAS_BYTES)
        and configuration["metadata_entries"] == METADATA_ENTRIES_MAX,
        "history workload controls differ",
    )

    marker = files.completed("history/history-completed.json")
    require(marker["repetitions"] == repetition_count, "history repetition count differs")

    control_digests = files.json("history/uncached-controls.json")
    control_names = {
        f"{object_record(item['revision'])['version']}-variant-{item['variant']}"
        for item in history_inputs
    }
    require(set(control_digests) == control_names, "history uncached control inventory differs")
    control_results = files.records("history/controls/results.json")
    require(
        len(control_results) == len(control_names)
        and {item["name"] for item in control_results} == control_names,
        "incomplete uncached history outputs",
    )
    for result in control_results:
        require(
            result["exit_code"] == 0
            and digest(result["binary_sha256"]) == digest(control_digests[text(result["name"])]),
            "uncached history output differs",
        )

    history_runs = [("reference", "trace", QUOTAS_BYTES[0])]
    history_runs.extend(
        (f"repeat-{repetition}-quota-{quota_bytes}", "direct", quota_bytes)
        for repetition in range(repetition_count)
        for quota_bytes in QUOTAS_BYTES
    )
    reference_steps: list[dict[str, object]] | None = None
    for name, mode, quota_bytes in history_runs:
        prefix = "history/" + name + "/"
        completion = files.completed(prefix + "history-completed.json")
        require(
            completion["mode"] == mode and completion["quota_bytes"] == quota_bytes,
            "history completion controls differ",
        )

        steps = files.records(prefix + "history.json")
        require(len(steps) == len(history_inputs), "incomplete history steps")
        if reference_steps is None:
            reference_steps = steps
        seen_keys: set[str] = set()
        for index, (step, expected_input) in enumerate(zip(steps, history_inputs, strict=True)):
            result = object_record(step["result"])
            key = f"{object_record(expected_input['revision'])['version']}-variant-{expected_input['variant']}"
            require(
                result["input"] == expected_input
                and result["mode"] == mode
                and result["exit_code"] == 0
                and digest(result["binary_sha256"]) == control_digests[key],
                "history output differs from uncached control",
            )

            statistics = client_statistics(result)
            miss_counts = client_counts(statistics, "cache_misses")
            raw_counters = {
                "cache_hits": hits(result),
                "cache_misses": sum(count(value) for value in miss_counts.values()),
                "cache_write_errors": count(statistics["cache_write_errors"]),
            }
            require(
                all(
                    count(object_record(result["history"])[counter]) == value
                    for counter, value in raw_counters.items()
                ),
                "history summary counters differ from raw statistics",
            )
            if mode == "trace":
                require(
                    raw_counters["cache_write_errors"] == 0,
                    "history reference has write errors",
                )

            require(
                step["workload"] == reference_steps[index]["workload"],
                "history workloads are not matched",
            )
            offered_keys = array(object_record(step["workload"])["offered_keys"])
            require(
                len(offered_keys) <= FILES_MAX,
                "invalid history offered keys",
            )
            seen_keys.update(digest(key) for key in offered_keys)

            store_snapshot = files.json(prefix + f"step-{index:02}-store.json")
            stored_objects = object_record(store_snapshot["objects"])
            require(
                len(stored_objects) <= METADATA_ENTRIES_MAX,
                "invalid history store inventory",
            )

            stored_values = list(stored_objects.values()) + (
                [store_snapshot["probe"]] if store_snapshot["probe"] is not None else []
            )
            for object_name, raw_value in stored_objects.items():
                value = object_record(raw_value)
                digest(object_name)
                digest(value["sha256"])

            stored_body_bytes = sum(
                count(object_record(value)["body_bytes"]) for value in stored_values
            )

            require(set(stored_objects) <= seen_keys, "history store has unobserved keys")
            require(
                count(store_snapshot["metadata_records"])
                == len(stored_values)
                <= METADATA_ENTRIES_MAX
                and count(store_snapshot["body_bytes"]) == stored_body_bytes
                and count(store_snapshot["charged_bytes"])
                == stored_body_bytes + 48 * len(stored_values)
                <= quota_bytes,
                "history independent storage bounds differ",
            )
            if index == len(history_inputs) - 1 and (
                mode == "trace" or quota_bytes == QUOTAS_BYTES[0]
            ):
                require(
                    raw_counters["cache_hits"] > 0 and raw_counters["cache_misses"] == 0,
                    "history did not regain warm hits",
                )

    if reference_steps is None:
        raise ValueError("missing history reference")
    distinct_keys = {
        digest(key)
        for step in reference_steps
        for key in array(object_record(step["workload"])["offered_keys"])
    }
    require(
        len(distinct_keys) > METADATA_ENTRIES_MAX and marker["distinct_keys"] == len(distinct_keys),
        "history churn control differs",
    )
    return len(history_runs) * len(history_inputs)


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

    worker_layouts = object_records(configuration["workers"])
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
        records = files.records(prefix + worker + "/results.json")
        expected_build_names = [
            "uncached-reference",
            *(["populate"] if worker == "a" else ["cross-root"]),
            "same-root-warm",
            "valid-probe",
            "warm-probe",
            "invalid-source",
        ]
        require(
            [record["name"] for record in records] == expected_build_names,
            "qualification build inventory differs",
        )
        build_results = {text(record["name"]): record for record in records}
        workers[worker] = build_results

        uncached_result = records[0]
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

        for record in records[:3]:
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

    for worker in ("a", "b"):
        http_probes = [
            object_record(json.loads(line))
            for line in files.read(prefix + worker + "/http.jsonl").splitlines()
        ]
        require(
            all(
                any(
                    record["phase"] == "simultaneous-probe-startup"
                    and record["method"] == method
                    and record["path"] == "/rust-ci/v1/.sccache_check"
                    and record["status"] in statuses
                    for record in http_probes
                )
                for method, statuses in (("GET", {200, 404}), ("PUT", {200, 201, 204}))
            ),
            "missing simultaneous worker probes",
        )
    return len(workers)


def verify_run_files(
    files: EvidenceFiles, source_root: Path, summary: Mapping[str, object], phases: list[str]
) -> CommonReport:
    require(
        [phase["name"] for phase in object_records(summary["phases"])] == phases,
        "phase inventory differs",
    )
    for phase in object_records(summary["phases"]):
        require(
            phase["status"] == "passed" and phase["log"] == text(phase["name"]) + ".log",
            "incomplete phase or log identity differs",
        )
        if phase["name"] in ("replay", "replay-again"):
            require(
                phase.get("output") == text(phase["name"]) + ".json",
                "replay output identity differs",
            )

        # Read the file rather than trusting the summary's path. Large logs don't need parsing.
        with files.file(text(phase["log"]), TOTAL_BYTES_MAX):
            pass

    source = EvidenceFiles(source_root)
    source_file_count = verify_source(files, source, summary)

    binary_sha256 = files.sha256("kuna", 128 * 1024 * 1024)
    require(
        binary_sha256 == digest(summary["binary_sha256"])
        and files.read("binary-sha256.txt") == f"{binary_sha256}  kuna\n".encode(),
        "retained executable digest differs",
    )

    verify_replay(files, source)
    return CommonReport(source_files=source_file_count, binary_sha256=binary_sha256)


def verify_suite(
    files: EvidenceFiles, lane: str, binary_sha256: str, source_sha256: str
) -> SuiteReport:
    if lane in ("all", "client", "history"):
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
        if lane != "history":
            configuration = measurement(
                files, "direct/client-identity.json", binary_sha256, source_sha256
            )
            require(
                configuration["mode"] == "direct"
                and configuration["repetitions"] == 3
                and configuration["build_jobs"] == 4
                and configuration["incremental"] is False
                and configuration["backend_quota_bytes"] == 1073741824,
                "direct client controls differ",
            )
            for repetition in range(3):
                verify_client(files, f"direct/repeat-{repetition}/", "direct")

    benchmark_window_count = 0
    if lane in ("all", "bench"):
        benchmark_window_count = verify_benchmark(
            files, measurement(files, "benchmark-identity.json", binary_sha256, source_sha256)
        )

    history_step_count = 0
    if lane == "history":
        history_step_count = verify_history(
            files, measurement(files, "history/history-identity.json", binary_sha256, source_sha256)
        )

    reuse_worker_count = 0
    if lane == "reuse":
        reuse_worker_count = verify_reuse(
            files, measurement(files, "reuse/identity.json", binary_sha256, source_sha256)
        )
        direct_configuration = measurement(
            files, "direct/client-identity.json", binary_sha256, source_sha256
        )
        require(
            direct_configuration["mode"] == "direct"
            and direct_configuration["repetitions"] == 1
            and direct_configuration["build_jobs"] == 4
            and direct_configuration["incremental"] is False
            and direct_configuration["backend_quota_bytes"] == 1073741824,
            "reuse direct controls differ",
        )
        verify_client(files, "direct/", "direct")

    return SuiteReport(
        evidence="consistent",
        lane=lane,
        benchmark_windows=benchmark_window_count,
        history_steps=history_step_count,
        reuse_workers=reuse_worker_count,
        queue_outcome="not_verified",
    )


def verify(
    artifacts: Path,
    source_root: Path,
    lane: str,
    run_id: str | None = None,
    source_id: str | None = None,
) -> LaneReport:
    """Read original single-lane records against their exact producer source."""
    files = EvidenceFiles(artifacts)
    summary = files.json("summary.json")
    require("schema_version" not in summary, "unsupported run schema")
    require(
        lane in ("fast", "all", "client", "bench", "history", "reuse"),
        "original comparison records have no retained verifier",
    )
    require(summary["lane"] == lane and summary["status"] == "passed", "lane did not complete")
    verify_labels(summary, run_id, source_id)

    expected_phases = ["bootstrap", "setup", "ci", "native", "replay", "replay-again", "versions"]
    if lane in ("all", "client", "history", "reuse"):
        expected_phases += ["client-clone", "client-identity", "client"]
    if lane in ("all", "bench"):
        expected_phases += ["benchmark"]

    common_report = verify_run_files(files, source_root, summary, expected_phases)
    suite_report = verify_suite(
        files, lane, common_report["binary_sha256"], digest(summary["source_manifest_sha256"])
    )
    return {**suite_report, **common_report}


def verify_labels(summary: Mapping[str, object], run_id: str | None, source_id: str | None) -> None:
    if run_id is not None:
        require(summary["run_id"] == run_id, "caller run label differs")
    if source_id is not None:
        require(summary["source_id"] == source_id, "caller source label differs")


def verify_assembled_data(
    artifacts: Path, source_root: Path, summary: Mapping[str, object]
) -> AssembledReport:
    """Check completed workload observations, also used before the runner marks success.

    This does not establish runner completion. The public verifier additionally
    requires a passed summary and completed verification. Expectations below are
    specified independently of the coordinator's dispatch.
    """
    require(summary.get("schema_version") == 2, "unsupported run schema")
    selected_suites = array(summary["suites"])
    require(len(selected_suites) <= 2, "invalid suite inventory")
    suite_names = [text(suite) for suite in selected_suites]
    require(len(set(suite_names)) == len(suite_names), "duplicate suite selection")
    suite_phases = {
        "client": ["client-trace", "client-direct"],
        "reuse": ["reuse-workers", "reuse-direct"],
        "history": ["history-trace", "history-sweep"],
        "bench": ["benchmark"],
        "comparison-baseline": ["comparison-prepare", "comparison"],
        "comparison-all": ["comparison-prepare", "comparison"],
    }
    require(all(suite in suite_phases for suite in suite_names), "unknown suite")
    require(
        len(suite_names) <= 1 or set(suite_names) == {"client", "reuse"},
        "unsupported suite combination",
    )

    expected_phases = ["bootstrap", "setup", "ci", "native", "replay", "replay-again", "versions"]
    if any(suite != "bench" for suite in suite_names):
        expected_phases += ["client-clone", "client-identity", "client-prepare"]
    for suite in suite_names:
        expected_phases += suite_phases[suite]

    files = EvidenceFiles(artifacts)
    common_report = verify_run_files(files, source_root, summary, expected_phases)

    suite_observations: dict[str, SuiteReport | ComparisonReport] = {}
    for suite in suite_names:
        suite_files = EvidenceFiles(artifacts / suite)
        if suite.startswith("comparison-"):
            configuration = measurement(
                suite_files,
                "comparison/identity.json",
                common_report["binary_sha256"],
                digest(summary["source_manifest_sha256"]),
            )
            comparison_phase = suite.removeprefix("comparison-")
            require(
                configuration["phase"] == comparison_phase and configuration["repetitions"] == 3,
                "comparison configuration differs",
            )

            completion = suite_files.completed("comparison/comparison-completed.json")
            require(
                completion["phase"] == comparison_phase and completion["repetitions"] == 3,
                "comparison completion differs",
            )
            suite_observations[suite] = {"evidence": "completion_and_identity_only"}
        else:
            suite_observations[suite] = verify_suite(
                suite_files,
                suite,
                common_report["binary_sha256"],
                digest(summary["source_manifest_sha256"]),
            )

    return AssembledReport(
        evidence="consistent",
        suites=suite_observations,
        **common_report,
        queue_outcome="not_verified",
    )


def verify_assembled(
    artifacts: Path,
    source_root: Path,
    expected: list[str],
    run_id: str | None = None,
    source_id: str | None = None,
) -> AssembledReport:
    summary = EvidenceFiles(artifacts).json("summary.json")
    require(summary["status"] == "passed", "run did not complete")
    require(summary["suites"] == expected, "selected suites differ from expectation")
    require(
        object_record(summary["verification"])["status"] == "passed",
        "verification did not complete",
    )

    verify_labels(summary, run_id, source_id)
    return verify_assembled_data(artifacts, source_root, summary)


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifacts", type=Path)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument(
        "--lane",
        choices=[
            "fast",
            "all",
            "client",
            "bench",
            "history",
            "reuse",
        ],
        help="read original lane-format records, not assembled runs",
    )
    selection.add_argument(
        "--expect", nargs="*", help="exact ordered suite selection (empty for common checks)"
    )
    parser.add_argument("--source-root", type=Path, default=ROOT)
    parser.add_argument("--run-id")
    parser.add_argument("--source-id")
    args = parser.parse_args(arguments)

    try:
        if args.expect is not None:
            report = verify_assembled(
                args.artifacts, args.source_root, args.expect, args.run_id, args.source_id
            )
        else:
            report = verify(
                args.artifacts, args.source_root, args.lane, args.run_id, args.source_id
            )
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
        print(f"Inconsistent or incomplete evidence: {str(error)!r}", file=sys.stderr)
        return 1

    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
