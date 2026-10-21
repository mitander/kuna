"""Compare release history and forced key churn using the existing client fixture.

Trace runs record keys and payload sizes. Direct runs compare the same workloads at
matched byte quotas, checking outputs against uncached builds. Product limits stay unchanged.
"""

import argparse
import hashlib
import os
import re
import struct
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from kuna_tooling.client import ClientSuite, measurement_identity, write_json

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


def observed_workload(records: list[dict]) -> dict:
    offered = set()
    uploads = {}
    get_statuses = {}
    for record in records:
        key = record["path"].rsplit("/", 1)[-1]
        if OBJECT_NAME.fullmatch(key) is None:
            continue
        if record["method"] == "GET":
            offered.add(key)
            status = str(record["status"])
            get_statuses[status] = get_statuses.get(status, 0) + 1
        elif record["method"] == "PUT" and record["status"] == 201:
            uploads[key] = {
                "body_bytes": record["request_bytes"],
                "sha256": record["request_sha256"],
            }
    return {"offered_keys": sorted(offered), "uploads": uploads, "get_statuses": get_statuses}


def store_snapshot(root: Path) -> dict:
    objects = {}
    probe = None
    allocated_bytes = 0
    for path in sorted(root.iterdir()):
        if path.name == ".kuna":
            continue
        if path.name != "probe" and OBJECT_NAME.fullmatch(path.name) is None:
            raise RuntimeError("history store has unsettled or unexpected files")
        with path.open("rb") as source:
            header = source.read(48)
            if len(header) != 48:
                raise RuntimeError("history store has a short envelope")
            magic, body_bytes, expected_digest = struct.unpack("<8sQ32s", header)
            digest = hashlib.sha256()
            received_bytes = 0
            while block := source.read(65536):
                received_bytes += len(block)
                digest.update(block)
        if (
            magic != b"KUNA0001"
            or body_bytes != received_bytes
            or digest.digest() != expected_digest
        ):
            raise RuntimeError("history store has an invalid envelope or body")
        metadata = path.stat()
        allocated_bytes += metadata.st_blocks * 512
        value = {"body_bytes": body_bytes, "sha256": digest.hexdigest()}
        if path.name == "probe":
            probe = value
        else:
            objects[path.name] = value
    values = [*objects.values(), *([probe] if probe is not None else [])]
    return {
        "objects": objects,
        "probe": probe,
        "metadata_records": len(values),
        "body_bytes": sum(value["body_bytes"] for value in values),
        "charged_bytes": sum(value["body_bytes"] + 48 for value in values),
        "allocated_file_bytes": allocated_bytes,
    }


def history_observation(before: dict, after: dict, offered: set[str], seen: set[str]) -> dict:
    before_keys = set(before["objects"])
    after_keys = set(after["objects"])
    return {
        "offered_keys": len(offered),
        "first_seen_keys": len(offered - seen),
        "reused_keys": len(offered & seen),
        "requested_resident_before": len(offered & before_keys),
        "requested_absent_before": len(offered - before_keys),
        "evicted_keys": sorted(before_keys - after_keys),
        "added_resident_keys": len(after_keys - before_keys),
        "resident_objects": len(after_keys),
        "metadata_records": after["metadata_records"],
        "charged_bytes": after["charged_bytes"],
        "allocated_file_bytes": after["allocated_file_bytes"],
    }


def require_output(result: dict, expected_sha256: str) -> None:
    if result["binary_sha256"] != expected_sha256:
        raise RuntimeError("history compiler output differs from the uncached control")


def measure_history(
    work: Path,
    evidence: Path,
    steps: list[BuildInput],
    controls: dict,
    *,
    mode: str,
    quota_bytes: int,
    reference: list[dict] | None = None,
) -> list[dict]:
    evidence.mkdir()
    suite = ClientSuite(work, evidence, mode=mode)
    observations = []
    seen = set()
    try:
        suite.start_backend(evidence.name, capacity_bytes=quota_bytes)
        root = suite.daemon.root
        before = store_snapshot(root)
        for index, build in enumerate(steps):
            name = f"step-{index:02}-{build.name}"
            select_input(suite, build)
            result = suite.build(name, expected_hits=None)
            require_output(result, controls[build.name])
            stats = result["stats"]["stats"]
            if mode == "trace":
                if stats["cache_write_errors"]:
                    raise RuntimeError("reference trace could not populate cache objects")

                # The proxy records after forwarding the response. Wait for all successful PUTs
                # using the client's settled write count, not the server's own counters.
                for _ in range(100):
                    with suite.proxy.lock:
                        records = [
                            record for record in suite.proxy.records if record["phase"] == name
                        ]
                    workload = observed_workload(records)
                    expected_reads = sum(stats["cache_hits"]["counts"].values()) + sum(
                        stats["cache_misses"]["counts"].values()
                    )
                    if (
                        len(workload["uploads"]) >= stats["cache_writes"]
                        and sum(workload["get_statuses"].values()) >= expected_reads
                    ):
                        break
                    time.sleep(0.01)
                else:
                    raise RuntimeError("reference upload observations did not settle")
            else:
                workload = reference[index]
            for _ in range(100):
                if not any(path.name.startswith(".upload-") for path in root.iterdir()):
                    break
                time.sleep(0.01)
            else:
                raise RuntimeError("private history storage did not settle")
            after = store_snapshot(root)
            if (
                after["metadata_records"] > METADATA_ENTRIES_MAX
                or after["charged_bytes"] > quota_bytes
            ):
                raise RuntimeError("independent history storage bounds failed")
            known_keys = seen | set(workload["offered_keys"])
            if not set(after["objects"]) <= known_keys:
                raise RuntimeError("direct cache keys differ from the matched trace workload")
            result["input"] = {**asdict(build), "rustflags": build.rustflags}
            result["history"] = history_observation(
                before, after, set(workload["offered_keys"]), seen
            )
            result["history"]["cache_hits"] = sum(stats["cache_hits"]["counts"].values())
            result["history"]["cache_misses"] = sum(stats["cache_misses"]["counts"].values())
            result["history"]["cache_write_errors"] = stats["cache_write_errors"]
            observations.append({"result": result, "workload": workload})
            write_json(evidence / f"step-{index:02}-store.json", after)
            write_json(evidence / "history.json", observations)
            seen = known_keys
            before = after
        if mode == "trace" or quota_bytes == QUOTAS_BYTES[0]:
            last = observations[-1]["result"]["history"]
            if last["cache_misses"] or not last["cache_hits"]:
                raise RuntimeError("roomy history did not regain healthy warm hits")
        write_json(
            evidence / "history-completed.json",
            {"completed": True, "mode": mode, "quota_bytes": quota_bytes},
        )
        return observations
    finally:
        suite.close()


def run(evidence: Path, repetitions: int) -> None:
    steps = build_history()
    configuration = {
        "repetitions": repetitions,
        "quotas_bytes": QUOTAS_BYTES,
        "metadata_entries": METADATA_ENTRIES_MAX,
        "inputs": [{**asdict(build), "rustflags": build.rustflags} for build in steps],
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
        suite = ClientSuite(work, control_evidence, mode="direct")
        controls = {}
        try:
            for build in dict.fromkeys(steps):
                select_input(suite, build)
                result = suite.build(build.name, cached=False)
                controls[build.name] = result["binary_sha256"]
        finally:
            suite.close()
        write_json(evidence / "uncached-controls.json", controls)
        reference = measure_history(
            work, evidence / "reference", steps, controls, mode="trace", quota_bytes=QUOTAS_BYTES[0]
        )
        workloads = [step["workload"] for step in reference]
        distinct_keys = set().union(*(set(workload["offered_keys"]) for workload in workloads))
        if len(distinct_keys) <= METADATA_ENTRIES_MAX:
            raise RuntimeError("bounded churn did not exceed the metadata limit")
        for repetition in range(repetitions):
            quotas = QUOTAS_BYTES if repetition % 2 == 0 else tuple(reversed(QUOTAS_BYTES))
            for quota_bytes in quotas:
                measure_history(
                    work,
                    evidence / f"repeat-{repetition}-quota-{quota_bytes}",
                    steps,
                    controls,
                    mode="direct",
                    quota_bytes=quota_bytes,
                    reference=workloads,
                )
    write_json(
        evidence / "history-completed.json",
        {"completed": True, "repetitions": repetitions, "distinct_keys": len(distinct_keys)},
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
