"""Check that the HTTP benchmark ran every required window and accounted for every request.

The runner supplies the measurements after the servers exit. This module defines the expected
windows and checks the repetition count independently of the scheduling code. It doesn't import
the runner's record types or reload a saved report.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from kuna_tooling.evidence_json import count, object_record, require


@dataclass(frozen=True)
class _ExpectedWindow:
    method: str
    size_bytes: int
    concurrency: int
    operations: int
    key_count: int | None = None
    cold_pages: bool = False
    pressure: bool = False
    inspection: bool = False


# Deriving these from dispatch would let a missing workload validate itself.
_EXPECTED_WINDOWS = (
    *(
        _ExpectedWindow(method, size_bytes, concurrency, operations)
        for size_bytes, operations in ((4096, 64), (1048576, 32), (8388608, 16))
        for concurrency in (1, 8)
        for method in ("PUT", "GET")
    ),
    _ExpectedWindow("PUT", 65536, 8, 128, key_count=16),
    _ExpectedWindow("GET", 65536, 8, 128, key_count=16),
    _ExpectedWindow("GET", 1048576, 1, 16, cold_pages=True),
    _ExpectedWindow("PUT", 65536, 8, 384, pressure=True),
    _ExpectedWindow("PUT", 65536, 8, 384, pressure=True, inspection=True),
)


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
    # Aggregate windows omit response bodies. A 507 can be an error or a rejection.
    # Check that the recorded split is consistent, not proof of rejection.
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


def verify_benchmark(
    repetitions: Sequence[Sequence[Mapping[str, object]]], configuration: Mapping[str, object]
) -> None:
    repetition_count = count(configuration["repetitions"])
    require(
        1 <= repetition_count <= 5
        and configuration["response_hashing"] is True
        and configuration["transfer_quota_bytes"] == 1073741824
        and configuration["pressure_quota_bytes"] == 16777216,
        "invalid benchmark controls",
    )
    require(len(repetitions) == repetition_count, "benchmark repetition count differs")

    for windows in repetitions:
        require(len(windows) == len(_EXPECTED_WINDOWS), "incomplete benchmark windows")
        for window, expected in zip(windows, _EXPECTED_WINDOWS, strict=True):
            require(
                window["method"] == expected.method
                and count(window["size_bytes"]) == expected.size_bytes
                and count(window["concurrency"]) == expected.concurrency
                and count(window["operations"]) == expected.operations
                and window["pressure"] is expected.pressure
                and window["inspection"] is expected.inspection,
                "benchmark workload differs",
            )
            verify_benchmark_outcomes(window)

            workload = object_record(window["workload"])
            key_count = expected.operations if expected.key_count is None else expected.key_count
            reused = expected.operations - key_count
            require(
                count(workload["unique_keys"]) == key_count
                and workload["size_distribution"]
                == [{"body_bytes": expected.size_bytes, "objects": key_count}]
                and count(workload["unique_body_bytes"]) == key_count * expected.size_bytes
                and count(workload["retained_payload_bytes"]) == key_count * expected.size_bytes
                and count(workload["expected_digest_bytes"]) == key_count * 32
                and count(workload["reused_operations"]) == reused
                and count(workload["first_offered_put_keys"])
                == (key_count if expected.method == "PUT" else 0)
                and count(workload["repeated_put_attempts"])
                == (reused if expected.method == "PUT" else 0),
                "benchmark cardinality/size/reuse controls differ",
            )

            if expected.cold_pages:
                require(
                    count(workload["page_advice_files"]) > 0, "missing cold-page advice observation"
                )
            if expected.pressure:
                require(
                    window.get("comparison") == "inspection_pair"
                    and window.get("initial_store") == "empty",
                    "missing matched inspection pair",
                )
                inspections = count(window["inspection_count"])
                if expected.inspection:
                    require(inspections == expected.operations, "inspection-on count differs")
                else:
                    require(inspections == 0, "inspection-off count differs")
