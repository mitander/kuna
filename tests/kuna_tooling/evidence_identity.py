"""Bind retained observations to source, executable and replay inputs, not workload meaning."""

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path

from kuna_tooling.evidence_files import (
    FILE_READ_BYTES_TOTAL_MAX,
    FILE_READ_COUNT_MAX,
    RETAINED_BINARY_BYTES_MAX,
    EvidenceFiles,
)
from kuna_tooling.evidence_json import digest, object_record, records, require, text
from kuna_tooling.source import source_paths


def measurement(
    files: EvidenceFiles, relative_path: str, binary_sha256: str, source_manifest_sha256: str
) -> dict[str, object]:
    measurement_identity = files.json(relative_path)
    require(
        measurement_identity["binary_sha256"] == binary_sha256
        and measurement_identity["source_manifest_sha256"] == source_manifest_sha256,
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
) -> None:
    manifest_bytes = files.read("source-sha256.txt")
    require(
        hashlib.sha256(manifest_bytes).hexdigest() == digest(summary["source_manifest_sha256"]),
        "source manifest digest differs",
    )

    source_sha256_by_path: dict[str, str] = {}
    for line in manifest_bytes.decode().splitlines():
        checksum, separator, relative_path = line.partition("  ")
        require(
            bool(separator) and relative_path not in source_sha256_by_path,
            "invalid/duplicate source record",
        )
        source_sha256_by_path[relative_path] = digest(checksum)

    require(
        0 < len(source_sha256_by_path) <= FILE_READ_COUNT_MAX, "source manifest count exceeds bound"
    )
    require(
        set(source_sha256_by_path) == set(source_paths(source.root)),
        "source path inventory differs",
    )
    for relative_path, sha256_expected in source_sha256_by_path.items():
        require(
            source.sha256(relative_path) == sha256_expected,
            "source contents differ: " + relative_path,
        )


def replay_integer(value: object, bits: int) -> int:
    if type(value) is not int or not 0 <= value < 2**bits:
        raise ValueError("invalid replay integer")
    return value


def replay_source_sha256(source: EvidenceFiles) -> str:
    # Bookmark schema 2 hashes sorted product inputs, not the run manifest:
    # path NUL contents NUL for each input. Rust Path ordering compares components.
    configuration_paths = {
        "Cargo.toml",
        "Cargo.lock",
        "rust-toolchain.toml",
        "rustfmt.toml",
        "clippy.toml",
        ".cargo/config.toml",
        "dprint.json",
        "ruff.toml",
    }
    source_hasher = hashlib.sha256()
    for relative_path in sorted(source_paths(source.root), key=lambda path: Path(path).parts):
        if relative_path.startswith("crates/") or relative_path in configuration_paths:
            source_hasher.update(relative_path.encode())
            source_hasher.update(b"\0")
            source_hasher.update(source.read(relative_path))
            source_hasher.update(b"\0")
    return source_hasher.hexdigest()


def verify_replay(files: EvidenceFiles, source: EvidenceFiles) -> None:
    replay_bytes = files.read("replay.json")
    require(replay_bytes == files.read("replay-again.json"), "exact-artifact replay differs")
    capture = object_record(json.loads(replay_bytes))
    require(capture["status"] == "passed", "incomplete or failed replay capture")

    # Rust owns simulation semantics and debug-page layouts. Retained verification only binds
    # equal captures to the requested replay and selected source inputs.
    bookmark = object_record(capture["bookmark"])
    require(
        replay_integer(bookmark["schema_version"], 32) == 2
        and replay_integer(bookmark["seed"], 64) == 7
        and replay_integer(bookmark["event_prefix"], 32) == 1000
        and bookmark["debug_stage"] == "complete",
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


def verify_run_files(
    files: EvidenceFiles,
    source_root: Path,
    summary: Mapping[str, object],
    phase_names_expected: list[str],
) -> str:
    phase_records = records(summary["phases"])
    require(
        [record["name"] for record in phase_records] == phase_names_expected,
        "phase inventory differs",
    )
    for record in phase_records:
        require(
            record["status"] == "passed" and record["log"] == text(record["name"]) + ".log",
            "incomplete phase or log identity differs",
        )
        if record["name"] in ("replay", "replay-again"):
            require(
                record.get("output") == text(record["name"]) + ".json",
                "replay output identity differs",
            )
        with files.file(text(record["log"]), FILE_READ_BYTES_TOTAL_MAX):
            pass

    source = EvidenceFiles(source_root)
    verify_source(files, source, summary)

    binary_sha256 = files.sha256("kuna", RETAINED_BINARY_BYTES_MAX)
    require(
        binary_sha256 == digest(summary["binary_sha256"])
        and files.read("binary-sha256.txt") == f"{binary_sha256}  kuna\n".encode(),
        "retained executable digest differs",
    )
    verify_replay(files, source)
    return binary_sha256
