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
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from pathlib import Path

sys.dont_write_bytecode = True
from kuna_tooling.client_history import (  # noqa: E402
    METADATA_ENTRIES_MAX,
    QUOTAS_BYTES,
    build_history,
)
from kuna_tooling.source import ROOT, source_paths  # noqa: E402

JSON_BYTES_MAX = 4 * 1024 * 1024
TOTAL_BYTES_MAX = 512 * 1024 * 1024
FILES_MAX = 4000


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def digest(value: object) -> str:
    require(
        isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None,
        "invalid SHA-256 identity",
    )
    return value


def count(value: object) -> int:
    require(type(value) is int and 0 <= value <= 2**63 - 1, "invalid observation count")
    return value


class EvidenceFiles:
    """Limit reads under a root that the caller keeps unchanged, without following artifact links."""

    def __init__(self, root: Path):
        self.root = root
        self.budgeted_bytes = 0
        self.files_read = 0

    @contextmanager
    def file(self, relative: str, limit: int = JSON_BYTES_MAX):
        require(
            isinstance(relative, str) and 0 < len(relative.encode()) <= 4096,
            "invalid evidence path",
        )
        parts = relative.split("/")
        require(
            len(parts) <= 64
            and all(part not in ("", ".", "..") for part in parts)
            and all(character.isprintable() for character in relative),
            "unsafe evidence path",
        )
        self.files_read += 1
        require(self.files_read <= FILES_MAX, "evidence file count exceeds bound")
        with ExitStack() as opened:
            directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            opened.callback(os.close, directory)
            for part in parts[:-1]:
                directory = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
                )
                opened.callback(os.close, directory)
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            opened.callback(os.close, fd)
            before = os.fstat(fd)
            require(
                stat.S_ISREG(before.st_mode) and before.st_nlink == 1,
                "evidence must be standalone regular files",
            )
            require(before.st_size <= limit, "evidence file exceeds byte bound")
            self.budgeted_bytes += before.st_size
            require(
                self.budgeted_bytes <= TOTAL_BYTES_MAX, "evidence reads exceed total byte bound"
            )
            with os.fdopen(os.dup(fd), "rb") as stream:
                yield stream, before.st_size
            after = os.fstat(fd)
            require(
                (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                == (after.st_size, after.st_mtime_ns, after.st_ctime_ns),
                "evidence changed during verification",
            )

    def read(self, relative: str) -> bytes:
        with self.file(relative) as (stream, size):
            data = stream.read(size + 1)
            require(len(data) == size, "evidence file size changed")
            return data

    def sha256(self, relative: str, limit: int = JSON_BYTES_MAX) -> str:
        with self.file(relative, limit) as (stream, size):
            hasher = hashlib.sha256()
            remaining = size
            while remaining:
                block = stream.read(min(65536, remaining))
                require(bool(block), "evidence file truncated")
                hasher.update(block)
                remaining -= len(block)
            require(not stream.read(1), "evidence file grew")
            return hasher.hexdigest()

    def json(self, relative: str, expected_type=dict):
        value = json.loads(self.read(relative))
        require(type(value) is expected_type, "unexpected JSON shape in " + relative)
        return value

    def completed(self, relative: str) -> dict:
        value = self.json(relative)
        require(value.get("completed") is True, "missing completion in " + relative)
        return value


def measurement(files: EvidenceFiles, name: str, binary_sha256: str, source_sha256: str) -> dict:
    identity = files.json(name)
    require(
        identity["binary_sha256"] == binary_sha256
        and identity["source_manifest_sha256"] == source_sha256,
        "measurement source/binary identity differs",
    )
    configuration = identity["configuration"]
    require(type(configuration) is dict, "invalid measurement configuration")
    observed = hashlib.sha256(json.dumps(configuration, sort_keys=True).encode()).hexdigest()
    require(
        digest(identity["configuration_sha256"]) == observed,
        "measurement configuration digest differs",
    )
    return configuration


def verify_source(files: EvidenceFiles, source: EvidenceFiles, summary: dict) -> int:
    manifest = files.read("source-sha256.txt")
    require(
        hashlib.sha256(manifest).hexdigest() == digest(summary["source_manifest_sha256"]),
        "source manifest digest differs",
    )
    records = {}
    for line in manifest.decode().splitlines():
        checksum, separator, relative = line.partition("  ")
        require(bool(separator) and relative not in records, "invalid/duplicate source record")
        records[relative] = digest(checksum)
    require(0 < len(records) <= FILES_MAX, "source manifest count exceeds bound")
    require(set(records) == set(source_paths(source.root)), "source path inventory differs")
    for relative, expected in records.items():
        require(source.sha256(relative) == expected, "source contents differ: " + relative)
    return len(records)


def replay_integer(value: object, bits: int) -> int:
    require(type(value) is int and 0 <= value < 2**bits, "invalid replay integer")
    return value


def verify_debug_page(page: dict) -> None:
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
        and page["reserved_bytes"] + page["stored_bytes"] <= page["disk_bytes_max"]
        and page["last_admission_failure"] is None
        and page["next_slot"] is None
        and page["transfers_truncated"] is False,
        "fixed-history page bounds differ",
    )

    # Neither stop has an active transfer. Core's own tests check relationships between pools.
    for field in ("uploads", "readers"):
        require(page[field] == [None] * 16, "fixed-history transfers differ")
    entries = page["entries"]
    require(
        type(entries) is list and len(entries) == 16 and entries[4:] == [None] * 12,
        "fixed-history entry page differs",
    )
    for slot, entry in enumerate(entries[:4]):
        require(
            type(entry) is dict
            and set(entry) == {"slot", "generation", "state", "body_bytes", "reader_count"},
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
    # Bookmark schema 2 hashes sorted product inputs as path NUL contents NUL, not the lane manifest.
    configuration = {
        "Cargo.toml",
        "Cargo.lock",
        "rust-toolchain.toml",
        "rustfmt.toml",
        "rustfmt-nightly.toml",
        ".cargo/config.toml",
        "dprint.json",
        "ruff.toml",
    }
    identity = hashlib.sha256()

    # Rust Path ordering compares components: files/faults.rs sorts before files.rs.
    for relative in sorted(source_paths(source.root), key=lambda path: Path(path).parts):
        if relative.startswith("crates/") or relative in configuration:
            identity.update(relative.encode())
            identity.update(b"\0")
            identity.update(source.read(relative))
            identity.update(b"\0")
    return identity.hexdigest()


def verify_replay(files: EvidenceFiles, source: EvidenceFiles) -> None:
    replay = files.read("replay.json")
    require(replay == files.read("replay-again.json"), "exact-artifact replay differs")
    capture = json.loads(replay)
    require(
        type(capture) is dict
        and set(capture) == {"status", "bookmark", "simulation", "debug"}
        and capture["status"] == "passed",
        "incomplete or failed replay capture",
    )
    bookmark = capture["bookmark"]
    require(
        type(bookmark) is dict
        and set(bookmark)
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
        and replay_integer(bookmark["scheduler_version"], 32) == 3
        and bookmark["initial_state"] == "two_complete_values_v1"
        and bookmark["debug_stage"] == "complete"
        and bookmark["config"]
        == dict(disk_bytes_max=512, entries_max=4, uploads_max=2, readers_max=2),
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

    simulation = capture["simulation"]
    require(
        type(simulation) is dict
        and set(simulation)
        == {"signature", "events", "coverage", "published_count", "semantic_coverage"},
        "incomplete simulation result",
    )
    replay_integer(simulation["signature"], 64)
    events = replay_integer(simulation["events"], 32)
    require(
        events == bookmark["event_prefix"]
        and replay_integer(simulation["published_count"], 32) <= events
        and replay_integer(simulation["coverage"], 16) & ~0x1FFF == 0,
        "simulation result differs from replay bookmark",
    )
    semantic = simulation["semantic_coverage"]
    require(
        type(semantic) is dict
        and set(semantic)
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
    for value in semantic.values():
        replay_integer(value, 32)

    debug = capture["debug"]
    require(
        type(debug) is dict
        and set(debug)
        == {"schema_version", "stage", "cancelled", "reused", "stale_accepted", "final"}
        and replay_integer(debug["schema_version"], 32) == 1
        and debug["stage"] == bookmark["debug_stage"]
        and type(debug["reused"]) is dict
        and set(debug["reused"]) == {"slot", "generation"},
        "incomplete or unsupported fixed-history result",
    )
    replay_integer(debug["reused"]["slot"], 32)
    replay_integer(debug["reused"]["generation"], 64)
    for stop in ("cancelled", "final"):
        verify_debug_page(debug[stop])

    # Use the reviewed expected result instead of reimplementing the debug flow.
    expected = source.json("crates/kuna-server/src/snapshots/cancel_reuse.json")
    observed = dict(
        schema_version=debug["schema_version"],
        cancelled={
            field: debug["cancelled"][field]
            for field in ("event_position", "reserved_bytes", "stored_bytes")
        },
        reused_generation=debug["reused"]["generation"],
        stale_accepted=debug["stale_accepted"],
        complete={
            field: debug["final"][field]
            for field in ("event_position", "reserved_bytes", "stored_bytes", "stale_count")
        },
    )
    require(
        type(debug["stale_accepted"]) is bool and observed == expected,
        "fixed debug history differs from semantic expectation",
    )


def hits(result: dict) -> int:
    values = result["stats"]["stats"]["cache_hits"]["counts"]
    require(type(values) is dict, "invalid client hit counts")
    return sum(count(value) for value in values.values())


def verify_client(files: EvidenceFiles, prefix: str, mode: str) -> None:
    marker = files.completed(prefix + "client-completed.json")
    records = files.json(prefix + "results.json", list)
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
    require([record["name"] for record in records] == names, "client build inventory differs")
    baseline = digest(records[0]["binary_sha256"])
    for record in records:
        name = record["name"]
        require(record["mode"] == mode, "client mode differs")
        if name in ("invalid-source", "unavailable-startup"):
            require(count(record["exit_code"]) > 0, "missing negative client control")
        else:
            require(count(record["exit_code"]) == 0, "client command failed")
        if name in builds:
            require(
                digest(record["binary_sha256"]) == baseline,
                "client output differs from uncached control",
            )
        if name in ("populate", "empty-restart", "warm", "crash-restart"):
            expected_hits = 33 if name in ("warm", "crash-restart") else 0
            require(
                hits(record) == expected_hits
                and count(record["stats"]["stats"]["cache_write_errors"]) == 0,
                "client hit/write control differs",
            )
    if mode == "direct":
        require(marker["mode"] == "direct", "direct completion mode differs")
    else:
        fault = marker["fault"]
        require(
            marker["builds"] == 5
            and fault["fault"] == "interrupted_upstream_put"
            and fault["method"] == "PUT"
            and fault["phase"] == "interrupted"
            and 0 < count(fault["forwarded_bytes"]) < count(fault["request_bytes"]),
            "trace interruption completion differs",
        )
        probes = {record["name"]: record for record in records[5:]}
        reference = files.json(prefix + "probe-reference.json")
        require(
            reference["exit_code"] == 0
            and digest(reference["artifact_manifest"]["libcache_probe.rlib"])
            == digest(reference["artifact_sha256"]),
            "missing uncached probe reference",
        )
        probe_digest = digest(reference["artifact_sha256"])
        require(
            all(
                digest(probes[name]["artifact_sha256"]) == probe_digest
                and probes[name]["artifact_manifest"] == reference["artifact_manifest"]
                for name in ("interrupted", "repaired", "probe-warm", "unavailable-runtime")
            ),
            "probe repair/fallback differs from independent output",
        )
        require(
            hits(probes["probe-warm"]) == 1
            and probes["interrupted"]["stats"]["stats"]["cache_write_errors"] == 1,
            "missing interruption/repair control",
        )
        invalid = probes["invalid-source"]
        require(
            invalid["artifact_sha256"] is None
            and not any(name.endswith((".rlib", ".rmeta")) for name in invalid["artifact_manifest"])
            and hits(invalid) == 0
            and b"E0425" in files.read(prefix + "invalid-source.log"),
            "invalid source control differs",
        )


def benchmark_windows() -> list[tuple]:
    # List expected workloads here instead of deriving them from benchmark() results.
    windows = [
        (method, size, concurrency, operations, False, False)
        for size, operations in [(4096, 64), (1048576, 32), (8388608, 16)]
        for concurrency in (1, 8)
        for method in ("PUT", "GET")
    ]
    return windows + [
        ("PUT", 65536, 8, 128, False, False),
        ("GET", 65536, 8, 128, False, False),
        ("GET", 1048576, 1, 16, False, False),
        ("PUT", 65536, 8, 384, True, False),
        ("PUT", 65536, 8, 384, True, False),
        ("PUT", 65536, 8, 384, True, True),
    ]


def verify_benchmark_outcomes(window: dict) -> None:
    offered = count(window["offered"])
    successful = count(window["successful"])
    outcomes = {name: count(value["count"]) for name, value in window["latency_ms"].items()}
    require(
        set(outcomes) == {"success", "rejection", "miss", "error", "timeout"},
        "benchmark outcome inventory differs",
    )
    statuses = {status: count(value) for status, value in window["statuses"].items()}
    success_status = "201" if window["method"] == "PUT" else "200"
    require(
        all(
            re.fullmatch(r"[1-5][0-9]{2}|None", status)
            and (not status.startswith("2") or status == success_status)
            for status in statuses
        ),
        "invalid benchmark status inventory",
    )
    require(
        offered == window["operations"] == sum(outcomes.values()) == sum(statuses.values())
        and successful == outcomes["success"] == statuses.get(success_status, 0)
        and count(window["rejected"]) == outcomes["rejection"]
        and count(window["admitted"]["confirmed"]) == successful
        and count(window["admitted"]["unknown"]) == offered - successful - outcomes["rejection"],
        "benchmark outcome accounting differs",
    )

    misses = statuses.get("404", 0) if window["method"] == "GET" else 0
    known_rejections = sum(statuses.get(status, 0) for status in ("409", "413", "503"))

    # Saved windows omit response bodies. A 507 can be an error or a rejection.
    # Check that the recorded split is consistent. Without the body, it can't prove rejection.
    rejected_507 = outcomes["rejection"] - known_rejections
    require(
        0 <= rejected_507 <= statuses.get("507", 0)
        and outcomes["timeout"] <= statuses.get("None", 0),
        "benchmark status/outcome classifications differ",
    )
    classified = {success_status, "409", "413", "503", "507", "None"}
    if window["method"] == "GET":
        classified.add("404")
    known_errors = sum(value for status, value in statuses.items() if status not in classified)
    expected_errors = (
        known_errors
        + statuses.get("507", 0)
        - rejected_507
        + statuses.get("None", 0)
        - outcomes["timeout"]
    )
    require(
        outcomes["miss"] == misses and outcomes["error"] == expected_errors,
        "benchmark status/outcome classifications differ",
    )
    require(
        successful > 0 and (window["pressure"] or successful == offered),
        "benchmark lacks required healthy progress",
    )


def verify_benchmark(files: EvidenceFiles, configuration: dict) -> int:
    repetitions = count(configuration["repetitions"])
    require(
        1 <= repetitions <= 5
        and configuration["response_hashing"] is True
        and configuration["transfer_quota_bytes"] == 1073741824
        and configuration["pressure_quota_bytes"] == 16777216,
        "invalid benchmark controls",
    )
    require(
        files.completed("benchmark-completed.json")["repetitions"] == repetitions,
        "benchmark repetition count differs",
    )
    for repetition in range(repetitions):
        windows = files.json(f"bench-repeat-{repetition}/benchmark.json", list)
        require(len(windows) == 18, "incomplete benchmark windows")
        for index, (window, expected) in enumerate(zip(windows, benchmark_windows(), strict=True)):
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
                == expected,
                "benchmark workload differs",
            )
            verify_benchmark_outcomes(window)
            offered = count(window["offered"])
            workload = window["workload"]
            key_count = 16 if index in (12, 13) else offered
            size_bytes = window["size_bytes"]
            require(
                count(workload["unique_keys"]) == key_count
                and workload["size_distribution"]
                == [{"body_bytes": size_bytes, "objects": key_count}]
                and count(workload["unique_body_bytes"]) == key_count * size_bytes
                and count(workload["retained_payload_bytes"]) == key_count * size_bytes
                and count(workload["expected_digest_bytes"]) == key_count * 32
                and count(workload["reused_operations"]) == offered - key_count
                and count(workload["first_offered_put_keys"])
                == (key_count if window["method"] == "PUT" else 0)
                and count(workload["repeated_put_attempts"])
                == (offered - key_count if window["method"] == "PUT" else 0),
                "benchmark cardinality/size/reuse controls differ",
            )
        require(
            windows[14]["workload"]["page_advice_files"] > 0, "missing cold-page advice observation"
        )
        require(
            [window.get("comparison") for window in windows[-2:]] == ["inspection_pair"] * 2
            and [window.get("initial_store") for window in windows[-2:]] == ["empty"] * 2,
            "missing matched inspection pair",
        )
    return repetitions * 18


def verify_history(files: EvidenceFiles, configuration: dict) -> int:
    inputs = [{**asdict(build), "rustflags": build.rustflags} for build in build_history()]
    repetitions = count(configuration["repetitions"])
    require(
        1 <= repetitions <= 3
        and configuration["inputs"] == inputs
        and configuration["quotas_bytes"] == list(QUOTAS_BYTES)
        and configuration["metadata_entries"] == METADATA_ENTRIES_MAX,
        "history workload controls differ",
    )
    marker = files.completed("history/history-completed.json")
    require(marker["repetitions"] == repetitions, "history repetition count differs")
    controls = files.json("history/uncached-controls.json")
    names = {f"{item['revision']['version']}-variant-{item['variant']}" for item in inputs}
    require(set(controls) == names, "history uncached control inventory differs")
    control_results = files.json("history/controls/results.json", list)
    require(
        len(control_results) == len(names) and {item["name"] for item in control_results} == names,
        "incomplete uncached history outputs",
    )
    for result in control_results:
        require(
            result["exit_code"] == 0
            and digest(result["binary_sha256"]) == digest(controls[result["name"]]),
            "uncached history output differs",
        )
    runs = [("reference", "trace", QUOTAS_BYTES[0])]
    runs.extend(
        (f"repeat-{repetition}-quota-{quota}", "direct", quota)
        for repetition in range(repetitions)
        for quota in QUOTAS_BYTES
    )
    reference = None
    for name, mode, quota in runs:
        prefix = "history/" + name + "/"
        completion = files.completed(prefix + "history-completed.json")
        require(
            completion["mode"] == mode and completion["quota_bytes"] == quota,
            "history completion controls differ",
        )
        steps = files.json(prefix + "history.json", list)
        require(len(steps) == len(inputs), "incomplete history steps")
        if reference is None:
            reference = steps
        seen_keys = set()
        for index, (step, expected_input) in enumerate(zip(steps, inputs, strict=True)):
            result = step["result"]
            key = f"{expected_input['revision']['version']}-variant-{expected_input['variant']}"
            require(
                result["input"] == expected_input
                and result["mode"] == mode
                and result["exit_code"] == 0
                and digest(result["binary_sha256"]) == controls[key],
                "history output differs from uncached control",
            )
            stats = result["stats"]["stats"]
            miss_counts = stats["cache_misses"]["counts"]
            require(type(miss_counts) is dict, "invalid history miss counts")
            raw_counters = {
                "cache_hits": hits(result),
                "cache_misses": sum(count(value) for value in miss_counts.values()),
                "cache_write_errors": count(stats["cache_write_errors"]),
            }
            require(
                all(
                    count(result["history"][counter]) == value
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
                step["workload"] == reference[index]["workload"],
                "history workloads are not matched",
            )
            offered_keys = step["workload"]["offered_keys"]
            require(
                type(offered_keys) is list and len(offered_keys) <= FILES_MAX,
                "invalid history offered keys",
            )
            seen_keys.update(digest(key) for key in offered_keys)
            store = files.json(prefix + f"step-{index:02}-store.json")
            objects = store["objects"]
            require(
                type(objects) is dict and len(objects) <= METADATA_ENTRIES_MAX,
                "invalid history store inventory",
            )
            values = list(objects.values()) + (
                [store["probe"]] if store["probe"] is not None else []
            )
            for object_name, value in objects.items():
                digest(object_name)
                digest(value["sha256"])
            body_bytes = sum(count(value["body_bytes"]) for value in values)
            require(set(objects) <= seen_keys, "history store has unobserved keys")
            require(
                count(store["metadata_records"]) == len(values) <= METADATA_ENTRIES_MAX
                and count(store["body_bytes"]) == body_bytes
                and count(store["charged_bytes"]) == body_bytes + 48 * len(values) <= quota,
                "history independent storage bounds differ",
            )
            if index == len(inputs) - 1 and (mode == "trace" or quota == QUOTAS_BYTES[0]):
                require(
                    raw_counters["cache_hits"] > 0 and raw_counters["cache_misses"] == 0,
                    "history did not regain warm hits",
                )
    keys = {key for step in reference for key in step["workload"]["offered_keys"]}
    require(
        all(digest(key) for key in keys)
        and len(keys) > METADATA_ENTRIES_MAX
        and marker["distinct_keys"] == len(keys),
        "history churn control differs",
    )
    return len(runs) * len(inputs)


def verify_reuse(files: EvidenceFiles, configuration: dict) -> int:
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
    layouts = configuration["workers"]
    require(
        len(layouts) == 2
        and all(
            len({layout[field] for layout in layouts}) == 2
            for field in ("source_root", "target", "client_socket", "client_configuration")
        ),
        "qualification workers do not have independent paths",
    )
    for layout in layouts:
        require(
            layout["source_commit"] == "e89fff89ac9af12e8d4ce9d5fd07beb408ca730f"
            and layout["lockfile_sha256"]
            == "7a7d39cda8a03930e578f1dbb724e055771901842eca239e03b01e19da946a64"
            and layout["environment"]["RUSTFLAGS"] is None
            and layout["environment"]["CARGO_ENCODED_RUSTFLAGS"] is None
            and layout["environment"]["CARGO_INCREMENTAL"] == "0"
            and layout["environment"]["RUSTUP_TOOLCHAIN"] == "1.98.0",
            "qualification worker source or compiler environment differs",
        )
    workers = {}
    for worker in ("a", "b"):
        records = files.json(prefix + worker + "/results.json", list)
        names = [
            "uncached-reference",
            *(["populate"] if worker == "a" else ["cross-root"]),
            "same-root-warm",
            "valid-probe",
            "warm-probe",
            "invalid-source",
        ]
        require(
            [record["name"] for record in records] == names, "qualification build inventory differs"
        )
        indexed = {record["name"]: record for record in records}
        workers[worker] = indexed
        baseline = records[0]
        expected_artifacts = baseline["artifact_manifest"]
        require(
            type(expected_artifacts) is dict
            and all(
                sum(name.endswith(suffix) for name in expected_artifacts) == expected
                for suffix, expected in ((".rlib", 33), (".rmeta", 33), (".d", 34))
            ),
            "qualification artifact inventory differs",
        )
        for value in expected_artifacts.values():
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
                and digest(record["binary_sha256"]) == digest(baseline["binary_sha256"])
                and record["artifact_manifest"] == expected_artifacts,
                "qualification output differs from this worker's uncached control",
            )
            require(
                type(record["seconds"]) in (int, float)
                and math.isfinite(record["seconds"])
                and record["seconds"] >= 0,
                "invalid qualification elapsed time",
            )
        require(
            hits(indexed["same-root-warm"]) == 33
            and indexed["same-root-warm"]["stats"]["stats"]["cache_write_errors"] == 0,
            "qualification lost same-root warm hits",
        )
        probe = files.json(prefix + worker + "/probe-reference.json")
        require(
            probe["exit_code"] == 0
            and digest(probe["artifact_manifest"]["libcache_probe.rlib"])
            == digest(probe["artifact_sha256"]),
            "missing uncached probe reference",
        )
        for name in ("valid-probe", "warm-probe"):
            require(
                indexed[name]["exit_code"] == 0
                and digest(indexed[name]["artifact_sha256"]) == digest(probe["artifact_sha256"])
                and indexed[name]["artifact_manifest"] == probe["artifact_manifest"],
                "probe output differs from its uncached control",
            )
        population = indexed["valid-probe"]["stats"]["stats"]
        warm = indexed["warm-probe"]["stats"]["stats"]
        require(
            hits(indexed["valid-probe"]) == 0
            and hits(indexed["warm-probe"]) == 1
            and sum(count(value) for value in population["cache_misses"]["counts"].values()) == 1
            and sum(count(value) for value in warm["cache_misses"]["counts"].values()) == 0
            and count(population["cache_writes"]) == 1
            and count(warm["cache_writes"]) == 0
            and population["cache_write_errors"] == 0
            and warm["cache_write_errors"] == 0,
            "probe population or warm-hit control differs",
        )
        invalid = indexed["invalid-source"]
        require(
            invalid["exit_code"] != 0
            and invalid["artifact_sha256"] is None
            and hits(invalid) == 0
            and not any(name.endswith((".rlib", ".rmeta")) for name in invalid["artifact_manifest"])
            and b"E0425" in files.read(prefix + worker + "/invalid-source.log"),
            "missing invalid-compilation control",
        )
    reuse = files.json(prefix + "summary.json")
    for name, result in (
        ("same_root", workers["a"]["same-root-warm"]),
        ("cross_root", workers["b"]["cross-root"]),
        ("worker_b_warm", workers["b"]["same-root-warm"]),
    ):
        hits_count = hits(result)
        misses_count = sum(
            count(value) for value in result["stats"]["stats"]["cache_misses"]["counts"].values()
        )
        require(hits_count + misses_count == 33, "reuse compilation inventory differs")
        require(
            reuse[name]["hits"] == hits_count
            and reuse[name]["misses"] == misses_count
            and reuse[name]["hit_fraction"] == hits_count / (hits_count + misses_count),
            "reuse observations differ",
        )
    for worker in ("a", "b"):
        probes = [
            json.loads(line) for line in files.read(prefix + worker + "/http.jsonl").splitlines()
        ]
        require(
            all(
                any(
                    record["phase"] == "simultaneous-probe-startup"
                    and record["method"] == method
                    and record["path"] == "/rust-ci/v1/.sccache_check"
                    and record["status"] in statuses
                    for record in probes
                )
                for method, statuses in (("GET", {200, 404}), ("PUT", {200, 201, 204}))
            ),
            "missing simultaneous worker probes",
        )
    return len(workers)


def verify_run_files(
    files: EvidenceFiles, source_root: Path, summary: dict, phases: list[str]
) -> dict:
    require([phase["name"] for phase in summary["phases"]] == phases, "phase inventory differs")
    for phase in summary["phases"]:
        require(
            phase["status"] == "passed" and phase["log"] == phase["name"] + ".log",
            "incomplete phase or log identity differs",
        )
        if phase["name"] in ("replay", "replay-again"):
            require(
                phase.get("output") == phase["name"] + ".json", "replay output identity differs"
            )

        # Read the file rather than trusting the summary's path. Large logs don't need parsing.
        with files.file(phase["log"], TOTAL_BYTES_MAX):
            pass
    source = EvidenceFiles(source_root)
    source_count = verify_source(files, source, summary)
    binary_sha256 = files.sha256("kuna", 128 * 1024 * 1024)
    require(
        binary_sha256 == digest(summary["binary_sha256"])
        and files.read("binary-sha256.txt") == f"{binary_sha256}  kuna\n".encode(),
        "retained executable digest differs",
    )
    verify_replay(files, source)
    return dict(source_files=source_count, binary_sha256=binary_sha256)


def verify_suite(files: EvidenceFiles, lane: str, binary_sha256: str, source_sha256: str) -> dict:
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
    windows = 0
    if lane in ("all", "bench"):
        windows = verify_benchmark(
            files, measurement(files, "benchmark-identity.json", binary_sha256, source_sha256)
        )
    history_steps = 0
    if lane == "history":
        history_steps = verify_history(
            files, measurement(files, "history/history-identity.json", binary_sha256, source_sha256)
        )
    reuse_workers = 0
    if lane == "reuse":
        reuse_workers = verify_reuse(
            files, measurement(files, "reuse/identity.json", binary_sha256, source_sha256)
        )
        direct = measurement(files, "direct/client-identity.json", binary_sha256, source_sha256)
        require(
            direct["mode"] == "direct"
            and direct["repetitions"] == 1
            and direct["build_jobs"] == 4
            and direct["incremental"] is False
            and direct["backend_quota_bytes"] == 1073741824,
            "reuse direct controls differ",
        )
        verify_client(files, "direct/", "direct")
    return dict(
        evidence="consistent",
        lane=lane,
        benchmark_windows=windows,
        history_steps=history_steps,
        reuse_workers=reuse_workers,
        queue_outcome="not_verified",
    )


def verify(artifacts: Path, source_root: Path, lane: str, run_id=None, source_id=None) -> dict:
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
    phases = ["bootstrap", "setup", "ci", "native", "replay", "replay-again", "versions"]
    if lane in ("all", "client", "history", "reuse"):
        phases += ["client-clone", "client-identity", "client"]
    if lane in ("all", "bench"):
        phases += ["benchmark"]
    common = verify_run_files(files, source_root, summary, phases)
    result = verify_suite(files, lane, common["binary_sha256"], summary["source_manifest_sha256"])
    return {**result, **common}


def verify_labels(summary: dict, run_id, source_id) -> None:
    if run_id is not None:
        require(summary["run_id"] == run_id, "caller run label differs")
    if source_id is not None:
        require(summary["source_id"] == source_id, "caller source label differs")


def verify_assembled_data(artifacts: Path, source_root: Path, summary: dict) -> dict:
    """Check completed workload observations, also used before the runner marks success.

    This does not establish runner completion. The public verifier additionally
    requires a passed summary and completed verification. Expectations below are
    specified independently of the coordinator's dispatch.
    """
    require(summary.get("schema_version") == 2, "unsupported run schema")
    suites = summary["suites"]
    require(type(suites) is list and len(suites) <= 2, "invalid suite inventory")
    require(all(type(suite) is str for suite in suites), "invalid suite name")
    require(len(set(suites)) == len(suites), "duplicate suite selection")
    suite_phases = {
        "client": ["client-trace", "client-direct"],
        "reuse": ["reuse-workers", "reuse-direct"],
        "history": ["history-trace", "history-sweep"],
        "bench": ["benchmark"],
        "comparison-baseline": ["comparison-prepare", "comparison"],
        "comparison-all": ["comparison-prepare", "comparison"],
    }
    require(all(suite in suite_phases for suite in suites), "unknown suite")
    require(
        len(suites) <= 1 or set(suites) == {"client", "reuse"},
        "unsupported suite combination",
    )
    phases = ["bootstrap", "setup", "ci", "native", "replay", "replay-again", "versions"]
    if any(suite != "bench" for suite in suites):
        phases += ["client-clone", "client-identity", "client-prepare"]
    for suite in suites:
        phases += suite_phases[suite]
    files = EvidenceFiles(artifacts)
    common = verify_run_files(files, source_root, summary, phases)
    observations = {}
    for suite in suites:
        suite_files = EvidenceFiles(artifacts / suite)
        if suite.startswith("comparison-"):
            configuration = measurement(
                suite_files,
                "comparison/identity.json",
                common["binary_sha256"],
                summary["source_manifest_sha256"],
            )
            phase = suite.removeprefix("comparison-")
            require(
                configuration["phase"] == phase and configuration["repetitions"] == 3,
                "comparison configuration differs",
            )
            completion = suite_files.completed("comparison/comparison-completed.json")
            require(
                completion["phase"] == phase and completion["repetitions"] == 3,
                "comparison completion differs",
            )
            observations[suite] = {"evidence": "completion_and_identity_only"}
        else:
            observations[suite] = verify_suite(
                suite_files, suite, common["binary_sha256"], summary["source_manifest_sha256"]
            )
    return dict(evidence="consistent", suites=observations, **common, queue_outcome="not_verified")


def verify_assembled(
    artifacts: Path, source_root: Path, expected: list[str], run_id=None, source_id=None
) -> dict:
    summary = EvidenceFiles(artifacts).json("summary.json")
    require(summary["status"] == "passed", "run did not complete")
    require(summary["suites"] == expected, "selected suites differ from expectation")
    require(summary["verification"]["status"] == "passed", "verification did not complete")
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
            result = verify_assembled(
                args.artifacts, args.source_root, args.expect, args.run_id, args.source_id
            )
        else:
            result = verify(
                args.artifacts, args.source_root, args.lane, args.run_id, args.source_id
            )
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
        print(f"Inconsistent or incomplete evidence: {str(error)!r}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
