"""Run bounded HTTP campaigns on Linux against the supplied Kuna binary and owned storage."""

import http.client
import json
import os
from pathlib import Path
from typing import Literal, TypedDict, TypeGuard

from kuna_tooling.benchmark_evidence import verify_benchmark
from kuna_tooling.benchmark_workload import WorkloadResult, workload
from kuna_tooling.measurement import measurement_identity, write_json
from kuna_tooling.resources import FixtureResources
from kuna_tooling.server import Daemon

TRANSFER_QUOTA_BYTES = 1024 * 1048576
PRESSURE_QUOTA_BYTES = 16 * 1048576


class InspectionPairResult(WorkloadResult):
    comparison: str
    initial_store: str


class AllocationCapture(TypedDict):
    application_allocations: int
    application_allocated_bytes: int


def _is_allocation_capture(value: object) -> TypeGuard[AllocationCapture]:
    return isinstance(value, dict) and all(
        field in value and isinstance(value[field], int) and not isinstance(value[field], bool)
        for field in ("application_allocations", "application_allocated_bytes")
    )


def capture(port: int) -> AllocationCapture:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("GET", "/_inspect")
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError("inspection failed")

        observation: object = json.loads(response.read())
        if not _is_allocation_capture(observation):
            raise RuntimeError("inspection has invalid allocation counters")
        return observation
    finally:
        connection.close()


def require_bounded_allocations(
    initial_capture: AllocationCapture, final_capture: AllocationCapture
) -> None:
    # DESIGN permits one cached std channel-wait context per worker: four calls, 256 bytes.
    # Apply this budget once across the daemon's whole workload, not per operation or window.
    limits: tuple[
        tuple[Literal["application_allocations", "application_allocated_bytes"], int], ...
    ] = (
        ("application_allocations", 4),
        ("application_allocated_bytes", 256),
    )
    for field, delta_max in limits:
        counter_delta = final_capture[field] - initial_capture[field]
        if not 0 <= counter_delta <= delta_max:
            raise RuntimeError(
                f"allocator delta outside bounded runtime budget: {field}: "
                f"{initial_capture[field]} -> {final_capture[field]} (limit {delta_max})"
            )


def benchmark(evidence: Path) -> list[WorkloadResult | InspectionPairResult]:
    results: list[WorkloadResult | InspectionPairResult] = []
    for pressure in (False, True):
        with FixtureResources() as resources:
            root = resources.directory(prefix=f"kuna-bench-transfer-{pressure}-")
            window_plan = (
                [(65536, 8, 384, "PUT")]
                if pressure
                else [
                    (size_bytes, concurrency, operation_count, method)
                    for size_bytes, operation_count in ((4096, 64), (1048576, 32), (8388608, 16))
                    for concurrency in (1, 8)
                    for method in ("PUT", "GET")
                ]
            )
            disk_bytes_max = PRESSURE_QUOTA_BYTES if pressure else TRANSFER_QUOTA_BYTES

            daemon = Daemon(root, disk_bytes_max=disk_bytes_max)
            resources.callback(daemon.stop)
            daemon.start()
            if daemon.process is None:
                raise RuntimeError("benchmark daemon did not start")

            initial_capture = capture(daemon.port)
            write_json(evidence / f"bench-initial-capture-{pressure}.json", initial_capture)

            for size_bytes, concurrency, operation_count, method in window_plan:
                result = workload(
                    daemon.port,
                    daemon.process.pid,
                    size_bytes,
                    concurrency,
                    operation_count,
                    method,
                    pressure=pressure,
                )
                successful_count = result["successful"]
                if successful_count == 0 or (not pressure and successful_count != operation_count):
                    raise RuntimeError("benchmark did not make expected healthy progress")
                results.append(result)

            if not pressure:
                for method in ("PUT", "GET"):
                    result = workload(
                        daemon.port, daemon.process.pid, 65536, 8, 128, method, key_count=16
                    )
                    if result["successful"] != 128:
                        raise RuntimeError("reuse benchmark did not make healthy progress")
                    results.append(result)

                result = workload(
                    daemon.port, daemon.process.pid, 1048576, 1, 16, "GET", cold_pages_root=root
                )
                if result["successful"] != 16:
                    raise RuntimeError("cold-advised benchmark did not make healthy progress")
                results.append(result)

            final_capture = capture(daemon.port)
            write_json(evidence / f"bench-capture-{pressure}.json", final_capture)
            require_bounded_allocations(initial_capture, final_capture)
            write_json(evidence / "benchmark.json", results)

    # Start with matching empty stores and uploads. Timing includes the extra HTTP round trips.
    for is_inspection_enabled in (False, True):
        with FixtureResources() as resources:
            root = resources.directory(prefix=f"kuna-bench-inspection-{is_inspection_enabled}-")
            daemon = Daemon(root, disk_bytes_max=PRESSURE_QUOTA_BYTES)
            resources.callback(daemon.stop)
            daemon.start()
            if daemon.process is None:
                raise RuntimeError("benchmark daemon did not start")

            initial_capture = capture(daemon.port)
            write_json(
                evidence / f"inspection-initial-{is_inspection_enabled}-capture.json",
                initial_capture,
            )

            result = workload(
                daemon.port,
                daemon.process.pid,
                65536,
                8,
                384,
                "PUT",
                pressure=True,
                include_inspection=is_inspection_enabled,
            )
            if result["successful"] == 0:
                raise RuntimeError("inspection workload did not make healthy progress")
            results.append({"comparison": "inspection_pair", "initial_store": "empty", **result})

            final_capture = capture(daemon.port)
            write_json(evidence / f"inspection-{is_inspection_enabled}-capture.json", final_capture)
            require_bounded_allocations(initial_capture, final_capture)
            write_json(evidence / "benchmark.json", results)
    return results


def main() -> None:
    evidence = Path(os.environ["KUNA_ARTIFACT_DIR"]).resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    repetition_count = int(os.environ.get("KUNA_BENCH_REPETITIONS", "3"))
    if not 1 <= repetition_count <= 5:
        raise ValueError("KUNA_BENCH_REPETITIONS must be between 1 and 5")

    standalone = os.environ.get("KUNA_BENCH_STANDALONE", "0")
    if standalone == "1":
        raise ValueError("KUNA_BENCH_STANDALONE=1 selected the retired closed-loop baseline")
    if standalone not in {"0", "capacity"}:
        raise ValueError("KUNA_BENCH_STANDALONE must be 0 or capacity")

    configuration: dict[str, object] = {
        "repetitions": repetition_count,
        "transfer_quota_bytes": TRANSFER_QUOTA_BYTES,
        "pressure_quota_bytes": PRESSURE_QUOTA_BYTES,
        "response_hashing": True,
    }
    if standalone == "capacity":
        configuration["standalone"] = standalone
    write_json(evidence / "benchmark-identity.json", measurement_identity(evidence, configuration))

    retired_repetitions: list[list[WorkloadResult | InspectionPairResult]] = []
    for repetition in range(repetition_count):
        repetition_evidence = evidence / f"bench-repeat-{repetition}"
        repetition_evidence.mkdir(exist_ok=True)
        retired_repetitions.append(benchmark(repetition_evidence))

    # Acceptance uses the actual observations, after all daemons and stores retire.
    # Saved windows remain measurement output, not another acceptance input.
    verify_benchmark(retired_repetitions, configuration)
    if standalone == "capacity":
        from kuna_tooling.benchmark_capacity import capacity

        capacity(evidence)

    write_json(
        evidence / "benchmark-completed.json", {"completed": True, "repetitions": repetition_count}
    )


if __name__ == "__main__":
    main()
