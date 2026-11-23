"""Independent acceptance rules for sustained capacity qualification."""

import hashlib
from typing import Literal

from kuna_tooling.benchmark_capacity_fixture import Value
from kuna_tooling.evidence_json import count, number, object_record, require

Pressure = Literal["byte", "entry"]
Workload = tuple[list[Value], list[tuple[str, Value]], list[Value]]


def check_windows(retired: list[tuple[int, Pressure]]) -> None:
    require(
        sorted(retired) == [(rep, p) for rep in range(3) for p in ("byte", "entry")],
        "missing or duplicate retired capacity window",
    )


def check_resources(row: dict[str, object], *, population: bool = False) -> float:
    processes = object_record(row.get("processes"))
    require(set(processes) == {"kuna", "nginx"}, "missing service process")
    cpu = 0.0
    rss = 0
    for raw in processes.values():
        process = object_record(raw)
        used = number(process.get("cpu_seconds"))
        high_water = count(process.get("VmHWM_bytes"))
        require(used >= 0 and high_water > 0, "invalid process sample")
        cpu += used
        rss += high_water
    require(cpu == number(row.get("cpu")) and rss <= 256 * 2**20, "wrong CPU total or RSS breach")
    require(
        count(row.get("free_bytes")) >= (2 if population else 1) * 2**30 + 256 * 2**20
        and count(row.get("free_inodes")) >= (2000 if population else 1000),
        "insufficient filesystem headroom",
    )
    return cpu


def check_occupancy(pressure: Pressure, entries: int, charged: int) -> None:
    require(
        charged * 10 >= 9 * 2**30 if pressure == "byte" else entries >= 244,
        "insufficient steady occupancy",
    )


def check_round(row: dict[str, object], pressure: Pressure, initial_cpu: float) -> None:
    require(0 <= check_resources(row) - initial_cpu <= 900, "steady CPU breach")
    check_occupancy(pressure, count(row.get("live_entries")), count(row.get("live_bytes")))
    require(0 <= number(row.get("operator_seconds")) <= 2, "late protected inspection")


def check_plan(pressure: Pressure, workload: Workload) -> None:
    seed, offers, retained = workload
    sizes = [8388608] * 124 + [1048576, 65536, 4096] if pressure == "byte" else [65536] * 256
    cycle = (8388608, 8388608, 8388608, 1048576) if pressure == "byte" else (4096, 65536, 1048576)

    # Negative rounds name resident seed values. Nonnegative rounds name new arrivals.
    def matches(value: Value, turn: int, version: int) -> bool:
        index = len(sizes) + turn if turn < 0 else 1000 + turn
        size = sizes[turn] if turn < 0 else cycle[turn % len(cycle)]
        key = hashlib.sha256(f"standalone-v1/{index}".encode("ascii")).hexdigest()
        return (value.index, value.key, value.size_bytes, value.version) == (
            index,
            key,
            size,
            version,
        )

    require(
        len(seed) == len(sizes) and len(offers) == 1200 and len(retained) == 16,
        "wrong workload lengths",
    )
    for i, value in enumerate(seed):
        require(matches(value, i - len(seed), 0), f"{pressure} population {i}")
    slots = (
        ("GET", 4, 0),
        ("GET", 5, 0),
        ("PUT", 0, 0),
        ("PUT", 8, 1),
        ("GET", 4, 0),
        ("GET", 5, 0),
    )
    for i, (method, value) in enumerate(offers):
        turn, slot = divmod(i, 6)
        expected_method, age, version = slots[slot]
        require(
            method == expected_method and matches(value, turn - age, version),
            f"{pressure} steady offer {i}",
        )
    for turn, value in enumerate(retained, 184):
        require(matches(value, turn, int(turn < 192)), f"{pressure} retention {turn}")
