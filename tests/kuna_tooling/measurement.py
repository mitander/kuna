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


def store_snapshot(root: Path) -> StoreSnapshot:
    objects: dict[str, StoredObject] = {}
    probe: StoredObject | None = None
    allocated_file_bytes = 0

    for path in sorted(root.iterdir()):
        if path.name == ".kuna":
            continue
        if path.name != "probe" and re.fullmatch(r"[0-9a-f]{64}", path.name) is None:
            raise RuntimeError("store has unsettled or unexpected files")

        with path.open("rb") as source:
            # Decode the literal on-disk format independently of the server's encoder.
            envelope = source.read(48)
            if len(envelope) != 48:
                raise RuntimeError("store has a short envelope")
            envelope_magic = envelope[:8]
            declared_body_bytes = int.from_bytes(envelope[8:16], "little")
            expected_body_digest = envelope[16:]

            body_digest = hashlib.sha256()
            body_bytes = 0
            while chunk := source.read(65536):
                body_bytes += len(chunk)
                body_digest.update(chunk)

        if (
            envelope_magic != b"KUNA0001"
            or declared_body_bytes != body_bytes
            or body_digest.digest() != expected_body_digest
        ):
            raise RuntimeError("store has an invalid envelope or body")

        file_metadata = path.stat()
        allocated_file_bytes += file_metadata.st_blocks * 512
        stored_object: StoredObject = {
            "body_bytes": declared_body_bytes,
            "sha256": body_digest.hexdigest(),
        }
        if path.name == "probe":
            probe = stored_object
        else:
            objects[path.name] = stored_object

    stored_objects = list(objects.values())
    if probe is not None:
        stored_objects.append(probe)

    return {
        "objects": objects,
        "probe": probe,
        "metadata_records": len(stored_objects),
        "body_bytes": sum(stored_object["body_bytes"] for stored_object in stored_objects),
        "charged_bytes": sum(stored_object["body_bytes"] + 48 for stored_object in stored_objects),
        "allocated_file_bytes": allocated_file_bytes,
    }


def process_usage(pid: int) -> ProcessUsage:
    # The parenthesized command name can itself contain spaces and closing parentheses.
    fields_after_command = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    ticks_per_second = os.sysconf("SC_CLK_TCK")
    user_ticks, system_ticks, children_user_ticks, children_system_ticks = map(
        int, fields_after_command[11:15]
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


def measurement_identity(evidence: Path, configuration: object) -> MeasurementIdentity:
    executable_path = binary_path()
    if explicit := os.environ.get("KUNA_SOURCE_MANIFEST"):
        source_manifest_path = Path(explicit)
    else:
        source_manifest_path = evidence / "source-sha256.txt"
        if not source_manifest_path.exists():
            source_manifest_path = evidence.parent / "source-sha256.txt"

    return measurement_identity_for(
        hashlib.sha256(executable_path.read_bytes()).hexdigest(),
        hashlib.sha256(source_manifest_path.read_bytes()).hexdigest(),
        configuration,
    )


def measurement_identity_for(
    binary_sha256: str, source_manifest_sha256: str, configuration: object
) -> MeasurementIdentity:
    """Record host conditions and configuration for an already identified build."""
    return {
        "binary_sha256": binary_sha256,
        "source_manifest_sha256": source_manifest_sha256,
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
