"""Check recovered files, hits and misses. Compare timings only after both servers exit."""

import hashlib
from collections.abc import Sequence
from statistics import median
from typing import TypedDict

from kuna_tooling.evidence_json import count, object_record, require
from kuna_tooling.measurement import StoredObject, StoreSnapshot


class Sample(TypedDict):
    files: int
    entries_max: int
    block: int
    arm: str
    pid: int
    core_pool_bytes: int
    startup_seconds: float
    startup_cpu_ticks: int
    misses: int
    miss_seconds: float
    miss_cpu_ticks: int
    verified_hits: int
    stored_bytes: int
    reserved_bytes: int
    retired: bool


def check_store(snapshot: StoreSnapshot, expected: dict[str, StoredObject], files: int) -> None:
    other_sizes = [value["body_bytes"] for key, value in expected.items() if key != "0" * 64]
    require(
        len(expected) == files
        and snapshot["objects"] == expected
        and snapshot["probe"] is None
        and snapshot["metadata_records"] == files
        and snapshot["body_bytes"] == 16_777_216
        and snapshot["charged_bytes"] == 16_777_216 + 48 * files
        and expected["0" * 64]["body_bytes"] == 4096
        and max(other_sizes) - min(other_sizes) <= 1,
        "recovery inventory differs",
    )


def check_hit(response: tuple[int, bytes], expected: StoredObject) -> None:
    status, body = response
    require(
        status == 200
        and len(body) == expected["body_bytes"]
        and hashlib.sha256(body).hexdigest() == expected["sha256"],
        f"incorrect recovered hit: HTTP {status}, {len(body)} bytes",
    )


def check_miss(response: tuple[int, bytes]) -> None:
    # The router's generic 404 carries text. Only an object miss has the empty body.
    require(response == (404, b""), f"expected object miss, got HTTP {response[0]}")


def check_inspection(record: object, pid: int, files: int) -> tuple[int, int]:
    inspection = object_record(record)
    require(count(inspection["process_id"]) == pid, "inspection PID differs")
    core = object_record(inspection["core"])
    stored, reserved = count(core["stored_bytes"]), count(core["reserved_bytes"])
    _check_charges(files, stored, reserved)
    return stored, reserved


def _check_charges(files: int, stored: int, reserved: int) -> None:
    require(
        stored == 16_777_216 + 48 * files and reserved == 0,
        f"wrong charges: stored={stored}, reserved={reserved}",
    )


def _comparison(
    values: Sequence[float], resolution: float, sufficient: bool, *, divisor: int = 1
) -> dict[str, object]:
    # Values are in block order, reference first within each pair regardless of execution order.
    reference, candidate = values[::2], values[1::2]
    differences = [b - a for a, b in zip(reference, candidate, strict=True)]
    delta = median(differences)

    # Keep CPU samples in integer ticks through classification. Dividing first can round a
    # difference at the resolution threshold just above it.
    inconclusive = (
        not sufficient or abs(delta) <= resolution or min(differences) <= 0 <= max(differences)
    )

    def spread(arm: Sequence[float]) -> list[float]:
        return [v / divisor for v in (min(arm), median(arm), max(arm))]

    return {
        "reference_min_median_max": spread(reference),
        "candidate_min_median_max": spread(candidate),
        "paired_differences": [d / divisor for d in differences],
        "median_difference": delta / divisor,
        "inconclusive": inconclusive,
    }


def compare(
    samples: list[Sample], ticks_per_second: int, clock_seconds: float
) -> list[dict[str, object]]:
    # Specify the required inventory independently of the loops dispatching the two binaries.
    cases = [(256, 256), (256, 4096), (1024, 4096), (4096, 4096)]
    expected = [
        (block, files, slots, arm)
        for block in range(8)
        for files, slots in cases
        for arm in (("reference", "candidate") if block % 2 else ("candidate", "reference"))
    ]
    actual = [(s["block"], s["files"], s["entries_max"], s["arm"]) for s in samples]
    require(actual == expected, "missing, duplicate or out-of-order recovery samples")
    measured = [s for s in samples if s["block"] != 0]
    fastest_ticks = max(1, min(s["miss_cpu_ticks"] for s in samples if s["block"] == 0))
    misses = min(262144, (8192 * 80 + fastest_ticks - 1) // fastest_ticks)
    for s in samples:
        require(s["retired"], "daemon did not retire")
        require(s["pid"] > 0 and s["core_pool_bytes"] > 0, "missing startup evidence")
        require(s["verified_hits"] == s["files"], "missing recovered hits")
        _check_charges(s["files"], s["stored_bytes"], s["reserved_bytes"])
        require(
            s["misses"] == (misses if s["block"] else 8192) and misses > 0, "miss count differs"
        )
        require(s["miss_cpu_ticks"] >= 0, "process CPU regressed")

    results: list[dict[str, object]] = []
    for files, slots in cases:
        paired = sorted(
            (s for s in measured if (s["files"], s["entries_max"]) == (files, slots)),
            key=lambda s: (s["block"], s["arm"] == "candidate"),
        )
        # User and system time are separately quantized. Misses also subtract a start reading.
        results.append(
            {
                "files": files,
                "entries_max": slots,
                "startup_seconds": _comparison(
                    [s["startup_seconds"] for s in paired], clock_seconds, True
                ),
                "startup_cpu_seconds": _comparison(
                    [s["startup_cpu_ticks"] for s in paired],
                    2,
                    all(s["startup_cpu_ticks"] >= 2 for s in paired),
                    divisor=ticks_per_second,
                ),
                "miss_seconds": _comparison(
                    [s["miss_seconds"] for s in paired], clock_seconds, True
                ),
                "cpu_seconds_per_miss": _comparison(
                    [s["miss_cpu_ticks"] for s in paired],
                    4,
                    all(s["miss_cpu_ticks"] >= 50 for s in paired),
                    divisor=ticks_per_second * misses,
                ),
            }
        )
    return results
