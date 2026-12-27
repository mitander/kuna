"""Compare live ripgrep builds with the pinned inventory and their uncached controls."""

from collections.abc import Mapping, Sequence
from typing import NamedTuple

from kuna_tooling.evidence_json import count, digest, object_record, require

Build = Mapping[str, object]


class CacheCounts(NamedTuple):
    hits: int
    misses: int
    writes: int
    write_errors: int


def cache_counts(snapshot: object) -> CacheCounts:
    stats = object_record(object_record(snapshot)["stats"])

    def rust(counter: str) -> int:
        counts = object_record(object_record(stats[counter])["counts"])
        require(not counts.keys() - {"Rust"}, "unexpected compiler in sccache statistics")
        return count(counts.get("Rust", 0))

    return CacheCounts(
        rust("cache_hits"),
        rust("cache_misses"),
        count(stats["cache_writes"]),
        count(stats["cache_write_errors"]),
    )


def _compare(reference: Build, *builds: Build, flags: str | None = None) -> None:
    artifacts = object_record(reference["artifact_manifest"])
    # Equality alone would accept two equally incomplete inventories.
    require(
        len(artifacts) == 100
        and all(
            sum(name.endswith(suffix) for name in artifacts) == expected
            for suffix, expected in ((".rlib", 33), (".rmeta", 33), (".d", 34))
        ),
        "incomplete ripgrep artifact inventory",
    )
    for value in artifacts.values():
        digest(value)
    require(not reference["wrapper"] and "stats" not in reference, "cached reference build")
    for build in (reference, *builds):
        require(
            count(build["exit_code"]) == 0
            and build["argv"]
            == ["cargo", "build", "--locked", "--offline", "-j", "4", "--bin", "rg"]
            and build["rustflags"] == flags
            and digest(build["binary_sha256"]) == reference["binary_sha256"]
            and object_record(build["artifact_manifest"]) == artifacts,
            f"{build['name']}: build failed or differs from uncached control",
        )


def _check_cache(build: Build, role: str | None, expected: CacheCounts) -> None:
    require(
        bool(build["wrapper"])
        and build["username"] == role
        and build["read_only"] is (role == "reader"),
        f"{build['name']}: wrong sccache role",
    )
    snapshot = object_record(build["stats"])
    observed = cache_counts(snapshot)
    require(observed == expected, f"{build['name']}: expected {expected}, got {observed}")

    # sccache 0.18 also counts timeouts and read failures as misses. In particular,
    # MissType::CacheReadError increments cache_errors, not cache_read_errors.
    stats = object_record(snapshot["stats"])
    errors = object_record(object_record(stats["cache_errors"])["counts"])
    require(
        not any(count(value) for value in errors.values())
        and count(stats["cache_read_errors"]) == 0
        and count(stats["cache_timeouts"]) == 0
        and count(stats["forced_recaches"]) == 0,
        f"{build['name']}: failed or bypassed cache lookup",
    )


def verify_plain(builds: Sequence[Build]) -> None:
    require(
        [b["name"] for b in builds] == ["uncached-clean", "populate", "warm"],
        "missing client build",
    )
    reference, populate, warm = builds
    _compare(reference, populate, warm)
    _check_cache(populate, None, CacheCounts(0, 33, 33, 0))
    _check_cache(warm, None, CacheCounts(33, 0, 0, 0))


def verify_protected(writer: Sequence[Build], reader: Sequence[Build]) -> None:
    require([b["name"] for b in writer] == ["uncached-clean", "populate"], "missing writer build")
    require(
        [b["name"] for b in reader] == ["reader-warm", "reader-miss-control", "reader-miss"],
        "missing reader build",
    )
    reference, populate = writer
    warm, changed, miss = reader
    _compare(reference, populate, warm)
    _compare(changed, miss, flags="--cfg=access_reader_miss")
    require(
        changed["artifact_manifest"] != reference["artifact_manifest"], "unchanged miss control"
    )
    _check_cache(populate, "writer", CacheCounts(0, 33, 33, 0))
    _check_cache(warm, "reader", CacheCounts(33, 0, 0, 0))
    # In READ_ONLY mode sccache counts local write refusals as write errors.
    _check_cache(miss, "reader", CacheCounts(0, 33, 0, 33))
