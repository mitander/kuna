"""Judge live HTTP measurements independently of workload dispatch and producer records.

The command supplies its existing observations after daemon retirement. Required
repetitions and windows are expectations here, not a second saved-report format.
"""

import hashlib
import re
from collections.abc import Mapping, Sequence

from kuna_tooling.evidence_json import array, count, number, object_record, require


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


def verify_standalone(repetitions: Sequence[Mapping[str, object]]) -> None:
    """Expect the finite protected baseline independently of its dispatcher and result types."""
    require(len(repetitions) == 2, "standalone requires two fresh-store repetitions")
    inventory = {
        "populate": {"PUT": 240},
        "mixed-1": {"PUT": 64, "GET": 128},
        "mixed-4": {"PUT": 64, "GET": 128},
        "retention": {"GET": 16},
        "pinned": {"PUT": 2, "GET": 1},
        "recovered": {"GET": 16},
    }
    for repetition in repetitions:
        require(repetition.get("retired") is True, "standalone processes did not retire")
        operations = [object_record(item) for item in array(repetition["operations"])]
        require(len(operations) == 659, "standalone required-operation inventory differs")
        require(
            {operation["phase"] for operation in operations} == set(inventory),
            "standalone phase inventory differs",
        )
        for phase, methods in inventory.items():
            selected = [operation for operation in operations if operation["phase"] == phase]
            require(
                {method: sum(item["method"] == method for item in selected) for method in methods}
                == methods
                and len(selected) == sum(methods.values()),
                "standalone required method inventory differs",
            )
        for operation in operations:
            require(
                operation["status"] == (201 if operation["method"] == "PUT" else 200)
                and operation["outcome"] == "success"
                and 0 <= number(operation["elapsed_ms"]) <= 5000,
                "standalone unsuccessful work or operation budget exceeded",
            )

        def key(index: int) -> str:
            return hashlib.sha256(f"standalone-v1/{index}".encode()).hexdigest()

        population_keys = {key(index) for index in range(240)}
        require(
            {item["key"] for item in operations if item["phase"] == "populate"} == population_keys,
            "standalone population key inventory differs",
        )
        populated = object_record(repetition["populated"])
        require(
            set(object_record(populated["objects"])) == population_keys
            and populated["body_bytes"] == 1041301504
            and populated["charged_bytes"] == 1041313024,
            "standalone near-full population differs",
        )
        for size, expected in ((8388608, 112), (1048576, 96), (65536, 16), (4096, 16)):
            require(
                sum(
                    operation["body_bytes"] == size
                    for operation in operations
                    if operation["phase"] == "populate"
                )
                == expected,
                "standalone population distribution differs",
            )
        for phase, start in (("mixed-1", 0), ("mixed-4", 32)):
            expected_mixed: list[tuple[str, str, int, int]] = []
            sizes = (4096, 65536, 1048576, 8388608)
            for index in range(start, start + 32):
                # Specify the required schedule from its inputs, not the dispatcher's results.
                previous = key(238) if index == 0 else key(999 + index)
                previous_size = 4096 if index == 0 else sizes[(index - 1) % 4]
                older = key(237 + index) if index < 2 else key(998 + index)
                older_size = 4096 if index < 2 else sizes[(index - 2) % 4]
                expected_mixed.extend(
                    [
                        ("GET", older, 0, older_size),
                        ("GET", previous, 0, previous_size),
                        ("PUT", key(1000 + index), 0, sizes[index % 4]),
                        ("PUT", key(239), index + 1, 4096),
                        ("GET", key(1000 + index), 0, sizes[index % 4]),
                        ("GET", key(239), index + 1, 4096),
                    ]
                )
            require(
                [
                    (item["method"], item["key"], item["version"], item["body_bytes"])
                    for item in operations
                    if item["phase"] == phase
                ]
                == expected_mixed,
                "standalone mixed key/version/size inventory differs",
            )
        for phase in ("retention", "recovered"):
            require(
                {item["key"] for item in operations if item["phase"] == phase}
                == {key(index) for index in range(1048, 1064)},
                "standalone retained key inventory differs",
            )
        require(
            repetition["before_restart"] == repetition["after_restart"]
            and 0 < number(repetition["recovery_seconds"]) <= 30
            and 0 <= number(object_record(repetition["cleanup"])["seconds"]) <= 5
            and object_record(repetition["pinned"])["old_body_bytes"] == 8388608
            and object_record(repetition["pinned"])["old_exact"] is True
            and 0 <= number(repetition["operator_ms"]) <= 2000,
            "standalone pin/cleanup/recovery/operator observations differ",
        )
        captures = object_record(repetition["captures"])
        require(
            set(captures) == {"initial", "populated", "mixed-1", "mixed-4", "settled", "recovered"},
            "standalone physical capture inventory differs",
        )
        for value in captures.values():
            capture = object_record(value)
            require(
                sum(
                    count(object_record(capture[name])["VmHWM_bytes"]) for name in ("kuna", "nginx")
                )
                <= 268435456
                and count(capture["available_bytes"]) >= 1073741824
                and count(capture["available_inodes"]) >= 1000,
                "standalone physical headroom budget exceeded",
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
    require(
        len(repetitions) == repetition_count,
        "benchmark repetition count differs",
    )
    for windows in repetitions:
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
