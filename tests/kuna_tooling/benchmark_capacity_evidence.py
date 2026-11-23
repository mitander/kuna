"""Independent acceptance rules for sustained capacity qualification."""

import hashlib
from typing import Literal

from kuna_tooling.benchmark_capacity_fixture import Value
from kuna_tooling.evidence_json import count, number, object_record, require

Pressure = Literal["byte", "entry"]
Workload = tuple[list[Value], list[tuple[str, Value]], list[Value]]


def check_windows(retired_windows: list[tuple[int, Pressure]]) -> None:
    require(
        sorted(retired_windows)
        == [(repetition, pressure) for repetition in range(3) for pressure in ("byte", "entry")],
        "missing or duplicate retired capacity window",
    )


def check_resources(row: dict[str, object], *, population: bool = False) -> float:
    processes = object_record(row.get("processes"))
    require(set(processes) == {"kuna", "nginx"}, "missing service process")
    total_cpu_seconds = 0.0
    total_rss_high_water_bytes = 0
    for raw in processes.values():
        process = object_record(raw)
        cpu_seconds = number(process.get("cpu_seconds"))
        rss_high_water_bytes = count(process.get("VmHWM_bytes"))
        require(cpu_seconds >= 0 and rss_high_water_bytes > 0, "invalid process sample")
        total_cpu_seconds += cpu_seconds
        total_rss_high_water_bytes += rss_high_water_bytes

    require(
        total_cpu_seconds == number(row.get("cpu")) and total_rss_high_water_bytes <= 256 * 2**20,
        "wrong CPU total or RSS breach",
    )
    free_bytes_min = (2 if population else 1) * 2**30 + 256 * 2**20
    free_inode_count_min = 2000 if population else 1000
    require(
        count(row.get("free_bytes")) >= free_bytes_min
        and count(row.get("free_inodes")) >= free_inode_count_min,
        "insufficient filesystem headroom",
    )
    return total_cpu_seconds


def check_steady_cpu(cpu_seconds: float, *, baseline_seconds: float) -> None:
    # The ten-minute steady window permits 1.5 cores across the two service processes.
    require(0 <= cpu_seconds - baseline_seconds <= 900, "steady CPU breach")


def check_occupancy(pressure: Pressure, live_entry_count: int, live_charge_bytes: int) -> None:
    require(
        live_charge_bytes * 10 >= 9 * 2**30 if pressure == "byte" else live_entry_count >= 244,
        "insufficient steady occupancy",
    )


def check_round(row: dict[str, object], pressure: Pressure, initial_cpu_seconds: float) -> None:
    check_steady_cpu(check_resources(row), baseline_seconds=initial_cpu_seconds)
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
        expected_method, age_rounds, version = round_slots[slot]
        require(
            method == expected_method and matches(value, turn - age_rounds, version),
            f"{pressure} steady offer {sequence}",
        )

    for turn, value in enumerate(retained, 184):
        require(matches(value, turn, int(turn < 192)), f"{pressure} retention {turn}")
