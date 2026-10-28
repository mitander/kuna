"""Compare release history and forced key churn using the existing client fixture.

Trace runs record keys and payload sizes. Direct runs compare the same workloads at
matched byte quotas, checking outputs against uncached builds. Product limits stay unchanged.
"""

import argparse
import hashlib
import json
import os
import re
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import TypedDict

from kuna_tooling.client_fixture import ClientFixture
from kuna_tooling.history_inputs import (
    METADATA_ENTRIES_MAX,
    QUOTAS_BYTES,
    REVISIONS,
    BuildInput,
    build_history,
)
from kuna_tooling.measurement import (
    StoredObject,
    StoreSnapshot,
    measurement_identity,
    require_output,
    store_snapshot,
    write_json,
)
from kuna_tooling.ripgrep import RipgrepWorkload
from kuna_tooling.ripgrep_profile import prepare_revisions, select_revision
from kuna_tooling.trace_proxy import TraceEvent

OBJECT_NAME = re.compile(r"[0-9a-f]{64}")


def select_input(source_root: Path, build: BuildInput) -> None:
    select_revision(source_root, build.revision)


class RevisionRecord(TypedDict):
    version: str
    commit: str
    lockfile_sha256: str


class BuildInputRecord(TypedDict):
    revision: RevisionRecord
    variant: int
    rustflags: str


def build_input_record(build: BuildInput) -> BuildInputRecord:
    return {
        "revision": {
            "version": build.revision.version,
            "commit": build.revision.commit,
            "lockfile_sha256": build.revision.lockfile_sha256,
        },
        "variant": build.variant,
        "rustflags": build.rustflags,
    }


class ObservedWorkload(TypedDict):
    offered_keys: list[str]
    uploads: dict[str, StoredObject]
    get_statuses: dict[str, int]


class HistoryObservation(TypedDict):
    offered_keys: int
    first_seen_keys: int
    reused_keys: int
    requested_resident_before: int
    requested_absent_before: int
    evicted_keys: list[str]
    added_resident_keys: int
    resident_objects: int
    metadata_records: int
    charged_bytes: int
    allocated_file_bytes: int


class HistoryStep(TypedDict):
    build: str
    store: StoreSnapshot


class TracedHistoryStep(HistoryStep):
    workload: ObservedWorkload


def observed_workload(records: Sequence[TraceEvent]) -> ObservedWorkload:
    offered_keys: set[str] = set()
    uploads: dict[str, StoredObject] = {}
    get_statuses: dict[str, int] = {}
    for record in records:
        key = record["path"].rsplit("/", 1)[-1]
        if OBJECT_NAME.fullmatch(key) is None:
            continue
        if record["method"] not in {"GET", "PUT"}:
            continue
        if "status" not in record:
            raise KeyError("status")

        if record["method"] == "GET":
            offered_keys.add(key)
            status_key = str(record["status"])
            get_statuses[status_key] = get_statuses.get(status_key, 0) + 1
        elif record["method"] == "PUT" and record["status"] == 201:
            uploads[key] = {
                "body_bytes": record["request_bytes"],
                "sha256": record["request_sha256"],
            }

    return {"offered_keys": sorted(offered_keys), "uploads": uploads, "get_statuses": get_statuses}


def history_observation(
    before: StoreSnapshot, after: StoreSnapshot, offered: set[str], seen: set[str]
) -> HistoryObservation:
    resident_keys_before = set(before["objects"])
    resident_keys_after = set(after["objects"])
    return {
        "offered_keys": len(offered),
        "first_seen_keys": len(offered - seen),
        "reused_keys": len(offered & seen),
        "requested_resident_before": len(offered & resident_keys_before),
        "requested_absent_before": len(offered - resident_keys_before),
        "evicted_keys": sorted(resident_keys_before - resident_keys_after),
        "added_resident_keys": len(resident_keys_after - resident_keys_before),
        "resident_objects": len(resident_keys_after),
        "metadata_records": after["metadata_records"],
        "charged_bytes": after["charged_bytes"],
        "allocated_file_bytes": after["allocated_file_bytes"],
    }


def measure_history(
    work: Path,
    evidence: Path,
    steps: list[BuildInput],
    controls: dict[str, str],
    *,
    mode: str,
    quota_bytes: int,
    reference: list[ObservedWorkload] | None = None,
) -> list[ObservedWorkload]:
    """Retain run-specific observations and return trace workloads for matched direct runs."""
    evidence.mkdir()
    fixture = ClientFixture(work, evidence, mode=mode)
    ripgrep = RipgrepWorkload(fixture)
    history_steps: list[HistoryStep | TracedHistoryStep] = []
    traced_workloads: list[ObservedWorkload] = []
    seen_keys: set[str] = set()

    try:
        fixture.start_backend(evidence.name, capacity_bytes=quota_bytes)
        if fixture.daemon is None:
            raise RuntimeError("history storage observation requires a running backend")
        cache_root = fixture.daemon.root
        store_before = store_snapshot(cache_root)

        for step_index, build_input in enumerate(steps):
            build_name = f"step-{step_index:02}-{build_input.name}"
            select_input(fixture.source_root, build_input)

            build_result = ripgrep.build(
                build_name, expected_hits=None, rustflags=build_input.rustflags
            )
            require_output(build_result, controls[build_input.name])

            cache_counters = build_result["stats"]["stats"]
            if mode == "trace":
                proxy = fixture.proxy
                if proxy is None:
                    raise RuntimeError("history trace requires a proxy")
                if cache_counters["cache_write_errors"]:
                    raise RuntimeError("reference trace could not populate cache objects")

                # The proxy records after forwarding the response. Wait for all successful PUTs
                # using the client's settled write count, not the server's own counters.
                for _ in range(100):
                    with proxy.lock:
                        build_records = [
                            record for record in proxy.records if record["phase"] == build_name
                        ]
                    workload = observed_workload(build_records)
                    expected_read_count = sum(
                        cache_counters["cache_hits"]["counts"].values()
                    ) + sum(cache_counters["cache_misses"]["counts"].values())
                    if (
                        len(workload["uploads"]) >= cache_counters["cache_writes"]
                        and sum(workload["get_statuses"].values()) >= expected_read_count
                    ):
                        break
                    time.sleep(0.01)
                else:
                    raise RuntimeError("reference upload observations did not settle")
            else:
                if reference is None:
                    raise RuntimeError("direct history requires matched trace workloads")
                workload = reference[step_index]

            for _ in range(100):
                if not any(path.name.startswith(".upload-") for path in cache_root.iterdir()):
                    break
                time.sleep(0.01)
            else:
                raise RuntimeError("private history storage did not settle")

            store_after = store_snapshot(cache_root)
            if (
                store_after["metadata_records"] > METADATA_ENTRIES_MAX
                or store_after["charged_bytes"] > quota_bytes
            ):
                raise RuntimeError("independent history storage bounds failed")

            known_keys = seen_keys | set(workload["offered_keys"])
            if not set(store_after["objects"]) <= known_keys:
                raise RuntimeError("direct cache keys differ from the matched trace workload")

            # The workload already retained the build in results.json. Store only this run's
            # namespace observations here. Direct runs use the reference trace's workload.
            history_step: HistoryStep | TracedHistoryStep = {
                "build": build_name,
                "store": store_after,
            }
            if mode == "trace":
                history_step = {**history_step, "workload": workload}
                traced_workloads.append(workload)
            history_steps.append(history_step)
            write_json(evidence / "history.json", history_steps)

            cache_hit_count = sum(cache_counters["cache_hits"]["counts"].values())
            cache_miss_count = sum(cache_counters["cache_misses"]["counts"].values())
            summary = {
                **history_observation(
                    store_before, store_after, set(workload["offered_keys"]), seen_keys
                ),
                "cache_hits": cache_hit_count,
                "cache_misses": cache_miss_count,
                "cache_write_errors": cache_counters["cache_write_errors"],
            }
            print(build_name, json.dumps(summary, sort_keys=True), flush=True)

            if step_index == len(steps) - 1 and (mode == "trace" or quota_bytes == QUOTAS_BYTES[0]):
                if cache_miss_count or not cache_hit_count:
                    raise RuntimeError("roomy history did not regain healthy warm hits")

            seen_keys = known_keys
            store_before = store_after

        write_json(
            evidence / "history-completed.json",
            {"completed": True, "mode": mode, "quota_bytes": quota_bytes},
        )
        return traced_workloads
    finally:
        fixture.close()


def run(evidence: Path, repetitions: int) -> None:
    build_inputs = build_history()
    configuration = {
        "repetitions": repetitions,
        "quotas_bytes": QUOTAS_BYTES,
        "metadata_entries": METADATA_ENTRIES_MAX,
        "inputs": [build_input_record(build) for build in build_inputs],
        "synthetic_churn": "eight unused cfg variants, not observed team activity",
        "page_cache": "uncontrolled; untimed file snapshots read bodies between builds",
        "sccache_sha256": hashlib.sha256(
            Path(os.environ["SCCACHE_BINARY"]).read_bytes()
        ).hexdigest(),
    }
    write_json(evidence / "history-identity.json", measurement_identity(evidence, configuration))
    prepare_revisions(Path.cwd().resolve(), evidence, REVISIONS)

    with tempfile.TemporaryDirectory(prefix="kuna-history-") as directory:
        work = Path(directory)
        control_evidence = evidence / "controls"
        control_evidence.mkdir()
        control_fixture = ClientFixture(work, control_evidence, mode="direct")
        control_workload = RipgrepWorkload(control_fixture)
        control_digests: dict[str, str] = {}
        try:
            for build in dict.fromkeys(build_inputs):
                select_input(control_fixture.source_root, build)
                control_result = control_workload.build(
                    build.name, cached=False, rustflags=build.rustflags
                )
                control_digests[build.name] = control_result["binary_sha256"]
        finally:
            control_fixture.close()
        reference_workloads = measure_history(
            work,
            evidence / "reference",
            build_inputs,
            control_digests,
            mode="trace",
            quota_bytes=QUOTAS_BYTES[0],
        )
        distinct_offered_keys = {
            key for workload in reference_workloads for key in workload["offered_keys"]
        }
        if len(distinct_offered_keys) <= METADATA_ENTRIES_MAX:
            raise RuntimeError("bounded churn did not exceed the metadata limit")

        for repetition in range(repetitions):
            quota_order = QUOTAS_BYTES if repetition % 2 == 0 else tuple(reversed(QUOTAS_BYTES))
            for quota_bytes in quota_order:
                measure_history(
                    work,
                    evidence / f"repeat-{repetition}-quota-{quota_bytes}",
                    build_inputs,
                    control_digests,
                    mode="direct",
                    quota_bytes=quota_bytes,
                    reference=reference_workloads,
                )

    write_json(
        evidence / "history-completed.json",
        {
            "schema_version": 1,
            "completed": True,
            "repetitions": repetitions,
            "distinct_keys": len(distinct_offered_keys),
        },
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repetitions", type=int, choices=(1, 2, 3), default=2)
    arguments = parser.parse_args()

    evidence = Path(os.environ["KUNA_ARTIFACT_DIR"]).resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    run(evidence, arguments.repetitions)


if __name__ == "__main__":
    main()
