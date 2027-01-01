"""Independent acceptance rules for sustained capacity qualification."""

import hashlib

from kuna_tooling.capacity.records import Operation, Pressure, Value, Work, Workload
from kuna_tooling.evidence_json import count, number, object_record, require


def check_campaign(retired: list[str]) -> None:
    windows = [f"{rep}-{pressure}" for rep in range(3) for pressure in ("byte", "entry")]
    require(
        sorted(retired) == [*windows, "multi-victim"],
        "missing or duplicate retired capacity trial",
    )


def check_trial(name: str, completed: list[str]) -> None:
    """Match live outcomes, including the fresh key read back after each crash."""
    if name == "multi-victim":
        required = ["multi-victim"]
    else:
        required = ["population", "steady", "retention"]
        if name.endswith("-byte"):
            replaced = Value(9000, 8388608, 1).key
            required.extend(
                [
                    "pinned replacement",
                    f"partial GET {replaced}",
                    "partial GET settled",
                    "partial PUT",
                    "failed unlink",
                    "paused GET settled",
                    "repair",
                    "fresh work",
                ]
            )
        recovery_keys = (22000, 22001) if name.endswith("-byte") else (22000,)
        for index in recovery_keys:
            key = hashlib.sha256(f"standalone-v1/{index}".encode()).hexdigest()
            required.extend(["restart ready", f"recovered {key}"])
    require(
        completed == required, f"missing, duplicate or wrong capacity work: {name}: {completed}"
    )


def check_fault_operations(results: list[Operation]) -> None:
    """The paused and corrupt GETs must each occur once, outside healthy service."""
    old = Value(9000, 8388608)
    new = Value(9000, 8388608, 1)
    corrupt = Value(9002, 4096)
    repaired = Value(9002, 4096, 1)
    fresh = Value(9005, 65536)
    required: list[Work] = [
        ("PUT", old),
        ("PUT", new),
        ("GET", new),
        ("PUT", corrupt),
        ("PUT", repaired),
        ("GET", repaired),
        ("PUT", fresh),
        ("GET", fresh),
    ]
    require(len(results) == 10, "missing or duplicate fault request")
    for row, value, status in ((results[3], new, 504), (results[5], corrupt, 500)):
        require(
            (row["method"], row["key"], row["version"], row["status"], row["outcome"])
            == ("GET", value.key, value.version, status, "error")
            and 0 <= row["elapsed_ms"] <= 5000,
            "wrong fault response",
        )
    healthy = results[:3] + results[4:5] + results[6:]
    check_operations(required, healthy)
    check_body_digests(required, healthy)


def check_resources(
    row: dict[str, object], *, population: bool = False, previous: dict[str, object] | None = None
) -> float:
    processes = object_record(row.get("processes"))
    roles = ("kuna", "nginx", "verifier")
    require(set(processes) == set(roles), "missing service process")
    prior = object_record(previous.get("processes")) if previous is not None else None
    pids: set[int] = set()
    cpu_seconds_total = 0.0
    rss_high_water_bytes_total = 0
    for name in roles:
        process = object_record(processes[name])
        pid = count(process.get("pid"))
        start_ticks = count(process.get("start_ticks"))
        require(pid > 1 and pid not in pids, "invalid or duplicate service PID")
        pids.add(pid)
        cpu_seconds = number(process.get("cpu_seconds"))
        if prior is not None:
            old = object_record(prior.get(name))
            require(
                (pid, start_ticks) == (count(old.get("pid")), count(old.get("start_ticks")))
                and cpu_seconds >= number(old.get("cpu_seconds")),
                "service identity changed or CPU counter regressed",
            )
        rss_high_water_bytes = count(process.get("VmHWM_bytes"))
        require(cpu_seconds >= 0 and rss_high_water_bytes > 0, "invalid process sample")
        cpu_seconds_total += cpu_seconds
        rss_high_water_bytes_total += rss_high_water_bytes

    require(
        cpu_seconds_total == number(row.get("cpu")) and rss_high_water_bytes_total <= 256 * 2**20,
        "wrong CPU total or RSS breach",
    )
    free_bytes_min = (2 if population else 1) * 2**30 + 256 * 2**20
    free_inode_count_min = 2000 if population else 1000
    require(
        count(row.get("free_bytes")) >= free_bytes_min
        and count(row.get("free_inodes")) >= free_inode_count_min,
        "insufficient filesystem headroom",
    )
    return cpu_seconds_total


def check_steady_cpu(cpu_seconds: float, *, cpu_seconds_initial: float) -> None:
    # The ten-minute steady window permits 1.5 cores across all three service processes.
    require(0 <= cpu_seconds - cpu_seconds_initial <= 900, "steady CPU breach")


def check_occupancy(pressure: Pressure, live_entry_count: int, live_charge_bytes: int) -> None:
    require(
        live_charge_bytes * 10 >= 9 * 2**30 if pressure == "byte" else live_entry_count >= 244,
        "insufficient steady occupancy",
    )


def check_round(
    row: dict[str, object],
    pressure: Pressure,
    cpu_seconds_initial: float,
    *,
    previous: dict[str, object] | None = None,
) -> None:
    check_steady_cpu(
        check_resources(row, previous=previous), cpu_seconds_initial=cpu_seconds_initial
    )
    check_occupancy(pressure, count(row.get("live_entries")), count(row.get("live_bytes")))
    require(0 <= number(row.get("operator_seconds")) <= 2, "late protected inspection")


def check_plan(pressure: Pressure, workload: Workload) -> None:
    seed, plan, retained = workload
    seed_sizes_bytes = (
        [8388608] * 124 + [1048576, 65536, 4096] if pressure == "byte" else [65536] * 256
    )
    arrival_cycle_bytes = (
        (8388608, 8388608, 8388608, 1048576) if pressure == "byte" else (4096, 65536, 1048576)
    )

    # Negative rounds name resident seed values. Nonnegative rounds name new arrivals.
    def matches(value: Value, turn: int, version: int) -> bool:
        index = len(seed_sizes_bytes) + turn if turn < 0 else 1000 + turn
        body_bytes = (
            seed_sizes_bytes[turn]
            if turn < 0
            else arrival_cycle_bytes[turn % len(arrival_cycle_bytes)]
        )
        key = hashlib.sha256(f"standalone-v1/{index}".encode("ascii")).hexdigest()
        return (value.index, value.key, value.size_bytes, value.version) == (
            index,
            key,
            body_bytes,
            version,
        )

    require(
        len(seed) == len(seed_sizes_bytes) and len(plan) == 1200 and len(retained) == 16,
        "wrong workload lengths",
    )
    for index, value in enumerate(seed):
        require(matches(value, index - len(seed), 0), f"{pressure} population {index}")

    round_slots = (
        ("GET", 4, 0),
        ("GET", 5, 0),
        ("PUT", 0, 0),
        ("PUT", 8, 1),
        ("GET", 4, 0),
        ("GET", 5, 0),
    )
    for sequence, (method, value) in enumerate(plan):
        turn, slot = divmod(sequence, 6)
        method_expected, age_rounds, version = round_slots[slot]
        require(
            method == method_expected and matches(value, turn - age_rounds, version),
            f"{pressure} steady offer {sequence}",
        )

    for turn, value in enumerate(retained, 184):
        require(matches(value, turn, int(turn < 192)), f"{pressure} retention {turn}")


def check_operations(plan: list[Work], results: list[Operation]) -> None:
    require(len(results) == len(plan), "missing required work")
    for (method, value), result in zip(plan, results, strict=True):
        require(
            (
                result["method"],
                result["key"],
                result["version"],
                result["body_bytes"],
                result["outcome"],
            )
            == (method, value.key, value.version, value.size_bytes, "success"),
            "wrong or unsuccessful scheduled work",
        )
        require(
            result["status"] == (200 if method == "GET" else 201)
            and result["response_bytes"] == (value.size_bytes if method == "GET" else 0)
            and isinstance(result["response_sha256"], str),
            "wrong HTTP response for scheduled work",
        )


def check_service(plan: list[Work], results: list[Operation]) -> None:
    require(len(results) == len(plan) == 1200, "missing required work")
    check_operations(plan, results)
    for method, request_count_expected, p99_ms_max in (("GET", 800, 4000), ("PUT", 400, 2000)):
        latencies_ms = [result["elapsed_ms"] for result in results if result["method"] == method]
        require(
            len(latencies_ms) == request_count_expected
            and all(0 <= elapsed_ms <= 5000 for elapsed_ms in latencies_ms)
            and sorted(latencies_ms)[99 * request_count_expected // 100] <= p99_ms_max,
            f"{method} inventory or latency breach",
        )


def check_body_digests(plan: list[Work], results: list[Operation]) -> None:
    """Check saved HTTP digests against the predeclared recipe, not the outcome label."""
    digests: dict[Value, str] = {}
    empty = hashlib.sha256(b"").hexdigest()
    for (method, value), result in zip(plan, results, strict=True):
        if value not in digests:
            source = f"standalone-v1/{value.index}/{value.version}".encode("ascii")
            digests[value] = hashlib.sha256(
                hashlib.shake_256(source).digest(value.size_bytes)
            ).hexdigest()
        require(
            result["request_sha256"] == (digests[value] if method == "PUT" else None),
            "wrong request digest for scheduled work",
        )
        require(
            result["response_sha256"] == (digests[value] if method == "GET" else empty),
            "wrong response digest for scheduled work",
        )
