"""Compare startup and cache miss costs for two Linux builds over private Unix sockets."""

import hashlib
import json
import math
import os
import platform
import re
import signal
import subprocess
import time
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from types import FrameType

from kuna_tooling.benchmark.recovery_evidence import (
    Sample,
    check_hit,
    check_inspection,
    check_miss,
    check_store,
    compare,
)
from kuna_tooling.evidence_files import RETAINED_BINARY_BYTES_MAX, EvidenceFiles
from kuna_tooling.evidence_json import require
from kuna_tooling.measurement import (
    MeasurementIdentity,
    StoredObject,
    measurement_identity_for,
    process_usage,
    store_snapshot,
    write_json,
)
from kuna_tooling.resources import FixtureResources
from kuna_tooling.server import Daemon, object_path
from kuna_tooling.terminal import CommandParser

CASES = ((256, 256), (256, 4096), (1024, 4096), (4096, 4096))
BODY_BYTES = 16 * 1024**2
WARMUP_MISSES = 8192


def _build_identity(binary: Path, manifest: Path, config: object) -> MeasurementIdentity:
    # Walk from the filesystem root so even the input directories get O_NOFOLLOW checks.
    files = EvidenceFiles(Path("/"))
    binary_sha256 = files.sha256(str(binary.relative_to("/")), RETAINED_BINARY_BYTES_MAX)
    source = files.read(str(manifest.relative_to("/")))
    require(bool(source), "empty source manifest")
    return measurement_identity_for(binary_sha256, hashlib.sha256(source).hexdigest(), config)


def _populate(root: Path, files: int) -> dict[str, StoredObject]:
    root.mkdir(mode=0o700)
    (root / ".kuna").touch()
    expected: dict[str, StoredObject] = {}
    size, remainder = divmod(BODY_BYTES - 4096, files - 1)
    for index in range(files):
        key = f"{index:064x}"
        length = 4096 if not index else size + int(index <= remainder)
        body = hashlib.shake_256(key.encode()).digest(length)
        digest = hashlib.sha256(body).digest()
        expected[key] = {"body_bytes": length, "sha256": digest.hex()}
        (root / key).write_bytes(b"KUNA0001" + length.to_bytes(8, "little") + digest + body)
    return expected


class _Interrupts:
    """Interrupt blocking measurements, but never half-register or half-retire a child."""

    pending: int | None = None
    interruptible = False

    def handle(self, signum: int, _frame: FrameType | None) -> None:
        if self.pending is None:
            self.pending = signum
            if self.interruptible:
                self.check()

    def check(self) -> None:
        if self.pending is not None:
            raise SystemExit(128 + self.pending)


def _expired(_signal: int, _frame: FrameType | None) -> None:
    raise TimeoutError("recovery measurement deadline expired")


def _measure(
    resources: FixtureResources,
    interrupts: _Interrupts,
    root: Path,
    expected: dict[str, StoredObject],
    executable: Path,
    sample: Sample,
    miss_count: int,
    ticks_per_second: int,
) -> None:
    files, slots = sample["files"], sample["entries_max"]
    endpoint = root.parent / f"{root.name}-{sample['block']}-{sample['arm']}.sock"
    daemon = Daemon(root, unix_socket=endpoint)
    resources.callback(partial(daemon.stop, crash=True))
    command = [
        str(executable),
        str(root),
        "--unix-socket",
        str(endpoint),
        "--entries-max",
        str(slots),
    ]
    listening = re.compile(
        rf"listening unix entries_max={slots} disk_bytes_max=1073741824 "
        r"core_pool_bytes=([1-9][0-9]*) core_pool_bytes_max=67108864\n"
    )
    first_key = "0" * 64
    miss_path = object_path("f" * 64)
    check_store(store_snapshot(root), expected, files)

    # Daemon.start polls inspection. Here the child's own listening line triggers the first GET.
    interrupts.check()
    start = time.monotonic()
    daemon.process = process = subprocess.Popen(command, stderr=subprocess.PIPE)
    sample["pid"] = process.pid
    if process.stderr is None:
        raise RuntimeError("missing startup pipe")
    with process.stderr:
        previous = signal.signal(signal.SIGALRM, _expired)
        try:
            interrupts.interruptible = True
            interrupts.check()
            signal.alarm(15)
            line = process.stderr.readline(512).decode()
            match = listening.fullmatch(line)
            if match is None:
                raise RuntimeError(f"unexpected startup: {line!r}")
            sample["core_pool_bytes"] = int(match[1])
            check_hit(daemon.request("GET", object_path(first_key)), expected[first_key])
            sample["startup_seconds"] = time.monotonic() - start
            require(sample["startup_seconds"] <= 15, "late startup or first GET")
            sample["startup_cpu_ticks"] = round(
                process_usage(process.pid)["cpu_seconds"] * ticks_per_second
            )
            sample["verified_hits"] = 1

            signal.alarm(120)
            sample["stored_bytes"], sample["reserved_bytes"] = check_inspection(
                json.loads(daemon.settled_inspection()), process.pid, files
            )
            before = process_usage(process.pid)["cpu_seconds"]
            start = time.monotonic()
            for _ in range(miss_count):
                check_miss(daemon.request("GET", miss_path))
                sample["misses"] += 1
            sample["miss_seconds"] = time.monotonic() - start
            after = process_usage(process.pid)["cpu_seconds"]
            sample["miss_cpu_ticks"] = round((after - before) * ticks_per_second)
            check_inspection(json.loads(daemon.settled_inspection()), process.pid, files)

            for key, value in expected.items():
                if key != first_key:
                    check_hit(daemon.request("GET", object_path(key)), value)
                    sample["verified_hits"] += 1
            check_inspection(json.loads(daemon.settled_inspection()), process.pid, files)
        finally:
            interrupts.interruptible = False
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)

        daemon.stop()
        require(process.returncode == -signal.SIGTERM, "unexpected server exit")
        sample["retired"] = True
    check_store(store_snapshot(root), expected, files)


def _run(builds: dict[str, tuple[Path, Path]], output: Path) -> None:
    ticks = os.sysconf("SC_CLK_TCK")
    resolution = time.get_clock_info("monotonic").resolution
    config = {
        "cases_files_slots": CASES,
        "measured_blocks": 7,
        "warmup_misses": WARMUP_MISSES,
        "body_bytes": BODY_BYTES,
        "first_get_bytes": 4096,
        "disk_bytes_max": 1073741824,
        "route": "direct HTTP over private Unix socket, one connection per GET",
        "cache": "read and hash every file before each spawn, no page eviction",
        "cpu_ticks_per_second": ticks,
        "monotonic_resolution_seconds": resolution,
    }
    identities = {
        arm: _build_identity(binary, manifest, config) for arm, (binary, manifest) in builds.items()
    }
    write_json(output / "identity.json", {"host": platform.uname()._asdict(), "builds": identities})

    samples: list[Sample] = []
    interrupts = _Interrupts()
    with ExitStack() as stack:
        # Restore handlers only after FixtureResources reaps all children and removes its roots.
        for signum in (signal.SIGTERM, signal.SIGINT):
            previous = signal.signal(signum, interrupts.handle)
            stack.callback(signal.signal, signum, previous)
        resources = stack.enter_context(FixtureResources())
        work = resources.directory(prefix="kuna-recovery-", parent=Path("/tmp"))
        stores: dict[tuple[int, int], tuple[Path, dict[str, StoredObject]]] = {}
        for files, slots in CASES:
            root = work / f"{files}-{slots}"
            stores[files, slots] = root, _populate(root, files)

        misses = WARMUP_MISSES
        for block in range(8):
            order = ("reference", "candidate")
            if block % 2 == 0:
                order = order[::-1]
            for files, slots in CASES:
                root, expected = stores[files, slots]
                for arm in order:
                    sample: Sample = {
                        "files": files,
                        "entries_max": slots,
                        "block": block,
                        "arm": arm,
                        "pid": 0,
                        "core_pool_bytes": 0,
                        "startup_seconds": 0,
                        "startup_cpu_ticks": 0,
                        "misses": 0,
                        "miss_seconds": 0,
                        "miss_cpu_ticks": 0,
                        "verified_hits": 0,
                        "stored_bytes": 0,
                        "reserved_bytes": 0,
                        "retired": False,
                    }
                    samples.append(sample)
                    try:
                        _measure(
                            resources,
                            interrupts,
                            root,
                            expected,
                            builds[arm][0],
                            sample,
                            misses,
                            ticks,
                        )
                    except BaseException as error:
                        write_json(output / "failure.json", {"sample": sample, "error": str(error)})
                        raise
                    finally:
                        write_json(output / "samples.json", samples)

            if block == 0:
                # Target 80 ticks on the fastest warmup, with headroom over the 50-tick floor.
                fastest = min(s["miss_cpu_ticks"] for s in samples)
                misses = min(262144, math.ceil(80 * WARMUP_MISSES / max(1, fastest)))

    interrupts.check()
    for arm, (binary, manifest) in builds.items():
        current = _build_identity(binary, manifest, config)
        for key in ("binary_sha256", "source_manifest_sha256"):
            require(current[key] == identities[arm][key], "build inputs changed during measurement")
    write_json(output / "comparison.json", compare(samples, ticks, resolution))


def main() -> None:
    parser = CommandParser(description=__doc__)
    for arm in ("reference", "candidate"):
        parser.add_argument(
            f"--{arm}", type=Path, nargs=2, metavar=("BINARY", "MANIFEST"), required=True
        )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    require(platform.system() == "Linux", "recovery measurements require Linux /proc")
    output = Path(args.output)
    output.mkdir(parents=True)
    builds: dict[str, tuple[Path, Path]] = {}
    for arm, paths in (("reference", args.reference), ("candidate", args.candidate)):
        binary, manifest = (Path.cwd() / path for path in paths)
        builds[arm] = binary, manifest
    _run(builds, output)


if __name__ == "__main__":
    main()
