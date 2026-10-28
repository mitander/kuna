"""Shared resource, file-store and output observations, independent of workload scenarios."""

import hashlib
import json
import os
import re
from pathlib import Path
from typing import TypedDict

from kuna_tooling.server import binary_path


class ProcessCpuUsage(TypedDict):
    cpu_seconds: float
    reaped_children_cpu_seconds: float


class ProcessUsage(ProcessCpuUsage, total=False):
    VmRSS_bytes: int
    VmHWM_bytes: int
    RssAnon_bytes: int
    RssFile_bytes: int


class ProcessWindowUsage(ProcessUsage):
    window_cpu_seconds: float
    cpu_cores_used: float
    window_reaped_children_cpu_seconds: float


class UnavailableProcessUsage(TypedDict):
    unavailable: str


class ProcessTreeMemory(TypedDict):
    rss_bytes: int
    process_count: int


class BinaryOutput(TypedDict):
    binary_sha256: str


class StoredObject(TypedDict):
    body_bytes: int
    sha256: str


class StoreSnapshot(TypedDict):
    objects: dict[str, StoredObject]
    probe: StoredObject | None
    metadata_records: int
    body_bytes: int
    charged_bytes: int
    allocated_file_bytes: int


class MeasurementIdentity(TypedDict):
    binary_sha256: str
    source_manifest_sha256: str
    configuration: object
    configuration_sha256: str
    cpu_affinity: list[int]
    cpu_policy: dict[str, str]
    mounts: str
    page_cache: str


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def require_output(result: BinaryOutput, expected_sha256: str) -> None:
    if result["binary_sha256"] != expected_sha256:
        raise RuntimeError("compiler output differs from its uncached control")


def require_artifacts(observed: dict[str, str], expected: dict[str, str]) -> None:
    different = [
        name
        for name in sorted(observed.keys() | expected.keys())
        if observed.get(name) != expected.get(name)
    ]
    if different:
        raise RuntimeError(
            f"cached artifacts differ from this worker's uncached control: {different}"
        )


def store_snapshot(root: Path) -> StoreSnapshot:
    objects: dict[str, StoredObject] = {}
    probe: StoredObject | None = None
    file_allocated_bytes = 0

    for path in sorted(root.iterdir()):
        if path.name == ".kuna":
            continue
        if path.name != "probe" and re.fullmatch(r"[0-9a-f]{64}", path.name) is None:
            raise RuntimeError("store has unsettled or unexpected files")

        with path.open("rb") as source:
            envelope_header = source.read(48)
            if len(envelope_header) != 48:
                raise RuntimeError("store has a short envelope")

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
            raise RuntimeError("store has an invalid envelope or body")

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


def process_usage(pid: int) -> ProcessUsage:
    stat_fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    ticks_per_second = os.sysconf("SC_CLK_TCK")
    user_ticks, system_ticks, children_user_ticks, children_system_ticks = map(
        int, stat_fields[11:15]
    )
    usage: ProcessUsage = {
        "cpu_seconds": (user_ticks + system_ticks) / ticks_per_second,
        "reaped_children_cpu_seconds": (children_user_ticks + children_system_ticks)
        / ticks_per_second,
    }
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        field_name, _, field_value = line.partition(":")
        if field_name == "VmRSS":
            usage["VmRSS_bytes"] = int(field_value.split()[0]) * 1024
        elif field_name == "VmHWM":
            usage["VmHWM_bytes"] = int(field_value.split()[0]) * 1024
        elif field_name == "RssAnon":
            usage["RssAnon_bytes"] = int(field_value.split()[0]) * 1024
        elif field_name == "RssFile":
            usage["RssFile_bytes"] = int(field_value.split()[0]) * 1024
    return usage


def process_tree_memory(root_pids: list[int]) -> ProcessTreeMemory:
    pending_pids = list(root_pids)
    observed_pids: set[int] = set()
    rss_bytes = 0
    while pending_pids:
        pid = pending_pids.pop()
        if pid in observed_pids:
            continue
        observed_pids.add(pid)
        try:
            rss_bytes += process_usage(pid).get("VmRSS_bytes", 0)
            for task in Path(f"/proc/{pid}/task").iterdir():
                pending_pids.extend(int(child) for child in (task / "children").read_text().split())
        except (FileNotFoundError, ProcessLookupError):
            continue
    return {"rss_bytes": rss_bytes, "process_count": len(observed_pids)}


def measurement_identity(evidence: Path, configuration: object) -> MeasurementIdentity:
    binary = binary_path()
    if explicit := os.environ.get("KUNA_SOURCE_MANIFEST"):
        manifest = Path(explicit)
    else:
        manifest = evidence / "source-sha256.txt"
        if not manifest.exists():
            manifest = evidence.parent / "source-sha256.txt"
    return {
        "binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
        "source_manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
        "configuration": configuration,
        "configuration_sha256": hashlib.sha256(
            json.dumps(configuration, sort_keys=True).encode()
        ).hexdigest(),
        "cpu_affinity": sorted(os.sched_getaffinity(0)),
        "cpu_policy": {
            str(path): path.read_text().strip()
            for path in Path("/sys/devices/system/cpu").glob("cpu*/cpufreq/scaling_governor")
        },
        "mounts": Path("/proc/mounts").read_text(),
        "page_cache": "uncontrolled, not flushed; restart is not cold pages",
    }
