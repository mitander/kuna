"""Judge live HTTP measurements independently of workload dispatch and producer records.

The command supplies its existing observations after daemon retirement. Required
repetitions and windows are expectations here, not a second saved-report format.
"""

import re
from collections.abc import Mapping, Sequence

from kuna_tooling.evidence_json import count, number, object_record, require


def benchmark_windows() -> list[tuple[str, int, int, int, bool, bool]]:
    # Deriving these from dispatch would let a missing workload validate itself.
    transfer_windows = [
        (method, size_bytes, concurrency, operation_count, False, False)
        for size_bytes, operation_count in [(4096, 64), (1048576, 32), (8388608, 16)]
        for concurrency in (1, 8)
        for method in ("PUT", "GET")
    ]
    return [
        *transfer_windows,
        ("PUT", 65536, 8, 128, False, False),
        ("GET", 65536, 8, 128, False, False),
        ("GET", 1048576, 1, 16, False, False),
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

    expected_windows = benchmark_windows()
    for windows in repetitions:
        require(len(windows) == len(expected_windows), "incomplete benchmark windows")
        for window_index, (window, expected_window) in enumerate(
            zip(windows, expected_windows, strict=True)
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
        inspection_off, inspection_on = windows[-2:]
        require(count(inspection_off["inspection_count"]) == 0, "inspection-off count differs")
        require(
            count(inspection_on["inspection_count"]) == count(inspection_on["offered"]),
            "inspection-on count differs",
        )
