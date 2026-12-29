"""Build ripgrep uncached, populate a private Kuna store and restore into a clean target."""

import hashlib
import os
import subprocess
from pathlib import Path

from kuna_tooling.client.evidence import verify_plain
from kuna_tooling.client.fixture import ClientFixture
from kuna_tooling.client.ripgrep import BUILD_JOBS, RipgrepWorkload
from kuna_tooling.measurement import StoreSnapshot, measurement_identity, store_snapshot, write_json
from kuna_tooling.resources import FixtureResources
from kuna_tooling.server import Daemon
from kuna_tooling.terminal import CommandParser

BACKEND_CAPACITY_BYTES = 1024 * 1048576


def client_configuration(fixture: ClientFixture) -> dict[str, object]:
    source = fixture.commands.source_root
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()
    subprocess.run(["git", "diff", "--quiet", "HEAD", "--"], cwd=source, check=True)
    lockfile = hashlib.sha256((source / "Cargo.lock").read_bytes()).hexdigest()
    if (
        commit != "e89fff89ac9af12e8d4ce9d5fd07beb408ca730f"
        or lockfile != "7a7d39cda8a03930e578f1dbb724e055771901842eca239e03b01e19da946a64"
    ):
        raise RuntimeError("unexpected ripgrep source or lockfile")
    return {
        "source_root": str(source),
        "source_commit": commit,
        "lockfile_sha256": lockfile,
        "toolchain": fixture.session.environment()["RUSTUP_TOOLCHAIN"],
        "incremental": False,
        "target": str(fixture.work / "target"),
        "sccache_sha256": hashlib.sha256(Path(fixture.session.binary).read_bytes()).hexdigest(),
        "build_jobs": BUILD_JOBS,
        "backend_quota_bytes": BACKEND_CAPACITY_BYTES,
        "key_prefix": "rust-ci/v1",
    }


def populate(writer: ClientFixture, backend: Daemon) -> StoreSnapshot:
    workload = RipgrepWorkload(writer)
    workload.build("uncached-clean", cached=False)

    backend.root.mkdir(mode=0o700)
    backend.start()
    workload.build("populate")
    stored = store_snapshot(backend.root, settle_allocation=True)
    if not stored["objects"]:
        raise RuntimeError("no compiler objects in the writer's store")
    return stored


def run(evidence: Path) -> None:
    with FixtureResources() as resources:
        work = resources.directory(prefix="kuna-client-", parent=Path.cwd().parent)
        runtime = resources.directory(prefix="kuna-socket-", parent=Path("/tmp"))
        backend = Daemon(work / "cache", disk_bytes_max=BACKEND_CAPACITY_BYTES)
        resources.callback(backend.stop)
        writer = ClientFixture(
            work,
            evidence,
            socket_path=runtime / "sccache.sock",
            cache_endpoint=f"http://127.0.0.1:{backend.port}",
        )
        resources.callback(writer.close)
        write_json(
            evidence / "client-identity.json",
            measurement_identity(evidence, client_configuration(writer)),
        )
        populate(writer, backend)
        RipgrepWorkload(writer).build("warm")
        verify_plain(writer.results)

    write_json(evidence / "client-completed.json", {"completed": True})


def main() -> None:
    CommandParser(description=__doc__).parse_args()
    evidence = Path(os.environ["KUNA_ARTIFACT_DIR"]).resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    if any(evidence.iterdir()):
        raise RuntimeError("plain client requires an empty evidence directory")
    run(evidence)
