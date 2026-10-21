"""Compare release history and forced key churn using the existing client fixture.

Trace runs record keys and payload sizes. Direct runs compare the same workloads at
matched byte quotas, checking outputs against uncached builds. Product limits stay unchanged.
"""

import argparse
import hashlib
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

from kuna_tooling.client import ClientSuite, measurement_identity, write_json
from kuna_tooling.client_records import BinaryOutput, CachedBuildResult
from kuna_tooling.server import Daemon
from kuna_tooling.trace_proxy import TraceEvent

METADATA_ENTRIES_MAX = 256
QUOTAS_BYTES = (1024 * 1048576, 16 * 1048576)
OBJECT_NAME = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class Revision:
    version: str
    commit: str
    lockfile_sha256: str


REVISIONS = (
    Revision(
        "15.0.0",
        "3a612f88b805e14aef45bfa43e25a54abc6297fc",
        "257bfa1eeacfa4d8222e2c50f9d2f8d15ef07e96adee46eaa87839f3b6cfa3b4",
    ),
    Revision(
        "15.1.0",
        "af60c2de9d85e7f3d81c78601669468cf02dabab",
        "658928bef2455826a883322110547971bb4cf20302cbc79d554149dae27e18a8",
    ),
    Revision(
        "15.2.0",
        "e89fff89ac9af12e8d4ce9d5fd07beb408ca730f",
        "7a7d39cda8a03930e578f1dbb724e055771901842eca239e03b01e19da946a64",
    ),
)


@dataclass(frozen=True)
class BuildInput:
    revision: Revision
    variant: int = 0

    @property
    def name(self) -> str:
        return f"{self.revision.version}-variant-{self.variant}"

    @property
    def rustflags(self) -> str:
        # Unused cfg flags force new cache keys. They don't represent ordinary source changes.
        return f"--cfg=kuna_history_{self.variant}" if self.variant else ""


def build_history() -> list[BuildInput]:
    releases = [BuildInput(revision) for revision in REVISIONS]
    churn = [BuildInput(REVISIONS[-1], variant) for variant in range(1, 9)]
    return [*releases, releases[0], *churn, releases[0], releases[-1], releases[-1]]


def select_input(suite: ClientSuite, build: BuildInput) -> None:
    subprocess.run(["git", "checkout", "--quiet", "--detach", build.revision.commit], check=True)
    lockfile_digest = hashlib.sha256(Path("Cargo.lock").read_bytes()).hexdigest()
    if lockfile_digest != build.revision.lockfile_sha256:
        raise RuntimeError("history fixture lockfile identity differs")

    suite.environment["RUSTFLAGS"] = build.rustflags


def prepare_revisions(evidence: Path) -> None:
    # The Linux runner owns this fresh fixture. Refuse tracked edits instead of overwriting them.
    subprocess.run(["git", "diff", "--exit-code"], check=True)
    subprocess.run(["git", "diff", "--cached", "--exit-code"], check=True)

    for revision in REVISIONS:
        with (evidence / f"fetch-{revision.version}.log").open("wb") as log:
            subprocess.run(
                ["git", "fetch", "--quiet", "--depth", "1", "origin", revision.commit],
                stdout=log,
                stderr=log,
                check=True,
            )
            subprocess.run(["git", "checkout", "--quiet", "--detach", revision.commit], check=True)
            if (
                hashlib.sha256(Path("Cargo.lock").read_bytes()).hexdigest()
                != revision.lockfile_sha256
            ):
                raise RuntimeError("history fixture lockfile identity differs")
            subprocess.run(["cargo", "fetch", "--locked"], stdout=log, stderr=log, check=True)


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


class StoredObject(TypedDict):
    body_bytes: int
    sha256: str


class ObservedWorkload(TypedDict):
    offered_keys: list[str]
    uploads: dict[str, StoredObject]
    get_statuses: dict[str, int]


class StoreSnapshot(TypedDict):
    objects: dict[str, StoredObject]
    probe: StoredObject | None
    metadata_records: int
    body_bytes: int
    charged_bytes: int
    allocated_file_bytes: int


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


class HistoryCacheObservation(HistoryObservation):
    cache_hits: int
    cache_misses: int
    cache_write_errors: int


class HistoryBuildResult(CachedBuildResult):
    input: BuildInputRecord
    history: HistoryCacheObservation


class HistoryStep(TypedDict):
    result: HistoryBuildResult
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


def store_snapshot(root: Path) -> StoreSnapshot:
    objects: dict[str, StoredObject] = {}
    probe: StoredObject | None = None
    file_allocated_bytes = 0

    for path in sorted(root.iterdir()):
        if path.name == ".kuna":
            continue
        if path.name != "probe" and OBJECT_NAME.fullmatch(path.name) is None:
            raise RuntimeError("history store has unsettled or unexpected files")

        with path.open("rb") as source:
            envelope_header = source.read(48)
            if len(envelope_header) != 48:
                raise RuntimeError("history store has a short envelope")

            envelope_magic = envelope_header[:8]
            body_bytes = int.from_bytes(envelope_header[8:16], "little")
            expected_digest = envelope_header[16:]
            body_digest = hashlib.sha256()
            received_body_bytes = 0
            while block := source.read(65536):
                received_body_bytes += len(block)
                body_digest.update(block)

        if (
            envelope_magic != b"KUNA0001"
            or body_bytes != received_body_bytes
            or body_digest.digest() != expected_digest
        ):
            raise RuntimeError("history store has an invalid envelope or body")

        file_metadata = path.stat()
        file_allocated_bytes += file_metadata.st_blocks * 512
        stored_object: StoredObject = {"body_bytes": body_bytes, "sha256": body_digest.hexdigest()}
        if path.name == "probe":
            probe = stored_object
        else:
            objects[path.name] = stored_object

    stored_objects = [*objects.values(), *([probe] if probe is not None else [])]
    return {
        "objects": objects,
        "probe": probe,
        "metadata_records": len(stored_objects),
        "body_bytes": sum(stored_object["body_bytes"] for stored_object in stored_objects),
        "charged_bytes": sum(stored_object["body_bytes"] + 48 for stored_object in stored_objects),
        "allocated_file_bytes": file_allocated_bytes,
    }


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


def require_output(result: BinaryOutput, expected_sha256: str) -> None:
    if result["binary_sha256"] != expected_sha256:
        raise RuntimeError("history compiler output differs from the uncached control")


def measure_history(
    work: Path,
    evidence: Path,
    steps: list[BuildInput],
    controls: dict[str, str],
    *,
    mode: str,
    quota_bytes: int,
    reference: list[ObservedWorkload] | None = None,
) -> list[HistoryStep]:
    evidence.mkdir()
    suite = ClientSuite(work, evidence, mode=mode)
    history_steps: list[HistoryStep] = []
    seen_keys: set[str] = set()

    try:
        suite.start_backend(evidence.name, capacity_bytes=quota_bytes)
        if not isinstance(suite.daemon, Daemon):
            raise RuntimeError("history storage observation requires a Kuna backend")
        cache_root = suite.daemon.root
        store_before = store_snapshot(cache_root)

        for step_index, build_input in enumerate(steps):
            build_name = f"step-{step_index:02}-{build_input.name}"
            select_input(suite, build_input)

            build_result = suite.build(build_name, expected_hits=None)
            require_output(build_result, controls[build_input.name])

            cache_counters = build_result["stats"]["stats"]
            if mode == "trace":
                proxy = suite.proxy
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

            history_result: HistoryBuildResult = {
                **build_result,
                "input": build_input_record(build_input),
                "history": {
                    **history_observation(
                        store_before, store_after, set(workload["offered_keys"]), seen_keys
                    ),
                    "cache_hits": sum(cache_counters["cache_hits"]["counts"].values()),
                    "cache_misses": sum(cache_counters["cache_misses"]["counts"].values()),
                    "cache_write_errors": cache_counters["cache_write_errors"],
                },
            }
            history_steps.append({"result": history_result, "workload": workload})
            write_json(evidence / f"step-{step_index:02}-store.json", store_after)
            write_json(evidence / "history.json", history_steps)

            seen_keys = known_keys
            store_before = store_after

        if mode == "trace" or quota_bytes == QUOTAS_BYTES[0]:
            final_history = history_steps[-1]["result"]["history"]
            if final_history["cache_misses"] or not final_history["cache_hits"]:
                raise RuntimeError("roomy history did not regain healthy warm hits")

        write_json(
            evidence / "history-completed.json",
            {"completed": True, "mode": mode, "quota_bytes": quota_bytes},
        )
        return history_steps
    finally:
        suite.close()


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
    prepare_revisions(evidence)

    with tempfile.TemporaryDirectory(prefix="kuna-history-") as directory:
        work = Path(directory)
        control_evidence = evidence / "controls"
        control_evidence.mkdir()
        control_suite = ClientSuite(work, control_evidence, mode="direct")
        control_digests: dict[str, str] = {}
        try:
            for build in dict.fromkeys(build_inputs):
                select_input(control_suite, build)
                control_result = control_suite.build(build.name, cached=False)
                control_digests[build.name] = control_result["binary_sha256"]
        finally:
            control_suite.close()
        write_json(evidence / "uncached-controls.json", control_digests)

        reference_steps = measure_history(
            work,
            evidence / "reference",
            build_inputs,
            control_digests,
            mode="trace",
            quota_bytes=QUOTAS_BYTES[0],
        )
        reference_workloads = [step["workload"] for step in reference_steps]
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
