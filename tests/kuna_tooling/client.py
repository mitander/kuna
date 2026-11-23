"""Run one pinned two-worker client journey in a disposable Linux fixture.

The writer recipe is also used through the protected route. Workloads collect
facts, client_evidence owns independent expectations, and this module owns order
and live fault observations. Completion follows retirement of all owned resources.
"""

import argparse
import hashlib
import json
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from kuna_tooling.client_evidence import (
    verify_faults,
    verify_startup,
    verify_worker,
    verify_workers,
    verify_writer,
)
from kuna_tooling.client_fixture import ClientFixture
from kuna_tooling.client_records import BuildResult, ProbeResult
from kuna_tooling.compiler_probe import CompilerProbe
from kuna_tooling.evidence_files import EvidenceFiles
from kuna_tooling.measurement import measurement_identity, write_json
from kuna_tooling.resources import FixtureResources
from kuna_tooling.ripgrep import BUILD_JOBS, RipgrepWorkload
from kuna_tooling.server import Daemon, unused_port

BACKEND_CAPACITY_BYTES = 1024 * 1048576


def _build_reference_populate_and_warm(workload: RipgrepWorkload) -> BuildResult:
    # Each worker needs its own direct build, even when the other root has populated the cache.
    reference = workload.build("uncached-clean", cached=False)
    workload.build("populate")
    workload.build("warm")
    return reference


class ClientSuite:
    def __init__(
        self,
        fixture: ClientFixture,
        *,
        backend: int | Path,
        operator_socket: Path | None = None,
    ) -> None:
        self.backend = backend
        self.operator_socket = operator_socket
        self.daemon: Daemon | None = None
        self.fixture = fixture
        self.workload = RipgrepWorkload(fixture)
        self.probe = CompilerProbe(fixture)

    def start_backend(self, root_name: str) -> None:
        if self.daemon is not None:
            raise RuntimeError("previous backend has not retired")

        cache_root = self.fixture.work / root_name
        cache_root.mkdir(mode=0o700, exist_ok=True)
        self.daemon = Daemon(
            cache_root,
            disk_bytes_max=BACKEND_CAPACITY_BYTES,
            unix_socket=self.backend if isinstance(self.backend, Path) else None,
            operator_socket=self.operator_socket,
        )
        if isinstance(self.backend, int):
            self.daemon.port = self.backend
        self.daemon.start()
        if self.daemon.process is None:
            raise RuntimeError("backend is not running")

    def stop_backend(self) -> None:
        if self.daemon is not None:
            self.daemon.stop(crash=True, remove_socket=isinstance(self.backend, Path))
            self.daemon = None

    def capture(self, name: str) -> None:
        if self.daemon is None:
            raise RuntimeError("diagnostic capture requires a running backend")
        status, body_bytes = self.daemon.request("GET", "/_inspect")
        if status != 200:
            raise RuntimeError("diagnostic capture failed")
        write_json(self.fixture.evidence / f"{name}-capture.json", json.loads(body_bytes))

    def wait_for_interrupted_upload(self) -> None:
        if self.daemon is None:
            raise RuntimeError("interrupted upload cleanup requires a running backend")

        # Client failure does not settle backend work. Observe physical cleanup before
        # the single repair, never retrying a compiler against its previous outputs.
        deadline = time.monotonic() + 2
        while any(self.daemon.root.glob(".upload-*")):
            if time.monotonic() >= deadline:
                raise RuntimeError("interrupted upload did not retire before repair")
            time.sleep(0.01)

    def run(self) -> BuildResult:
        """Run and check the writer recipe, leaving its backend available for readers."""
        fixture = self.fixture
        self.start_backend("cache")
        uncached_reference = _build_reference_populate_and_warm(self.workload)
        self.capture("warm")

        self.stop_backend()
        self.start_backend("cache")
        self.workload.build("crash-restart")

        self.stop_backend()
        self.start_backend("empty-cache")
        self.workload.build("empty-restart")

        verify_writer(fixture.results)
        return uncached_reference

    def faults(self) -> ProbeResult:
        fixture = self.fixture
        uncached_reference = self.probe.reference()

        interrupted_environment = fixture.start_cache(
            "interrupted", overrides=self.probe.compiler_settings()
        )
        if fixture.proxy is None or self.daemon is None:
            raise RuntimeError("client faults require a proxy and Kuna backend")
        fixture.proxy.should_interrupt_next_put = True
        self.probe.run("interrupted", environment=interrupted_environment)

        upload_faults = [record for record in fixture.proxy.records if record.get("fault")]
        if len(upload_faults) != 1:
            raise RuntimeError("expected one interrupted upload")
        status, body_bytes = self.daemon.request("GET", upload_faults[0]["path"])
        if status != 404:
            raise RuntimeError(f"incomplete object was visible: {status}, {len(body_bytes)} bytes")
        self.capture("interrupted")
        self.wait_for_interrupted_upload()

        fixture.proxy.should_interrupt_next_put = False
        self.probe.run("repaired")
        self.probe.run("probe-warm")
        self.probe.invalid_source()

        runtime_environment = fixture.start_cache(
            "unavailable-runtime", overrides=self.probe.compiler_settings()
        )
        self.stop_backend()
        self.probe.run("unavailable-runtime", environment=runtime_environment)

        startup_result = fixture.session.start(
            "unavailable-startup",
            fixture.cache_endpoint,
            overrides=self.probe.compiler_settings(),
            expect_success=False,
        )
        fixture.save_result("unavailable-startup", startup_result)
        return uncached_reference


def _prepare_workers(
    source_root: Path, evidence: Path, cleanup: FixtureResources, backend_port: int
) -> list[ClientFixture]:
    worker_workspace = cleanup.directory(prefix="client-workers-", parent=source_root.parent)
    workers: list[ClientFixture] = []
    for worker_name in ("a", "b"):
        worker_source_root = worker_workspace / worker_name / "ripgrep"
        worker_source_root.parent.mkdir()
        subprocess.run(
            [
                "git",
                "clone",
                "--quiet",
                "--no-hardlinks",
                str(source_root),
                str(worker_source_root),
            ],
            check=True,
        )

        runtime_root = worker_source_root / ".kuna-client"
        runtime_root.mkdir()
        worker_evidence = evidence / worker_name
        worker_evidence.mkdir()
        socket_root = cleanup.directory(prefix=f"kuna-{worker_name}-")
        worker = ClientFixture(
            runtime_root,
            worker_evidence,
            source_root=worker_source_root,
            socket_path=socket_root / "sccache.sock",
        )
        cleanup.callback(worker.close)
        worker.start_trace(backend_port)
        workers.append(worker)
    return workers


def _start_simultaneous_probes(writer_worker: ClientFixture, second_worker: ClientFixture) -> None:
    barrier = threading.Barrier(2)

    def start_session(worker: ClientFixture) -> dict[str, str]:
        barrier.wait(timeout=5)
        return worker.start_cache(
            "simultaneous-probe", overrides=CompilerProbe(worker).compiler_settings()
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        startups = [
            executor.submit(start_session, worker) for worker in (writer_worker, second_worker)
        ]
        for startup in startups:
            startup.result(timeout=20)

    for worker in (writer_worker, second_worker):
        worker.session.stop("simultaneous-probe")


def _exercise_workers(
    writer_suite: ClientSuite, second_worker: ClientFixture, evidence: Path
) -> ProbeResult:
    writer_worker = writer_suite.fixture
    layouts: list[dict[str, object]] = []
    for worker in (writer_worker, second_worker):
        environment = worker.session.environment(RipgrepWorkload(worker).compiler_settings())
        layouts.append(
            {
                "source_root": str(worker.source_root),
                "source_commit": subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=worker.source_root, text=True
                ).strip(),
                "lockfile_sha256": hashlib.sha256(
                    (worker.source_root / "Cargo.lock").read_bytes()
                ).hexdigest(),
                "target": environment["CARGO_TARGET_DIR"],
                "client_socket": environment["SCCACHE_SERVER_UDS"],
                "client_configuration": environment["SCCACHE_CONF"],
                "environment": {
                    name: environment.get(name)
                    for name in (
                        "CARGO_HOME",
                        "CARGO_TARGET_DIR",
                        "CARGO_INCREMENTAL",
                        "RUSTUP_TOOLCHAIN",
                        "RUSTFLAGS",
                        "CARGO_ENCODED_RUSTFLAGS",
                    )
                },
            }
        )
    verify_workers(layouts)
    write_json(
        evidence / "client-identity.json",
        measurement_identity(
            evidence,
            {
                "build_jobs": BUILD_JOBS,
                "incremental": False,
                "backend_quota_bytes": BACKEND_CAPACITY_BYTES,
                "key_prefix": "rust-ci/v1",
                "sccache_sha256": hashlib.sha256(
                    Path(writer_worker.session.binary).read_bytes()
                ).hexdigest(),
                "workers": layouts,
            },
        ),
    )

    writer_suite.run()

    _build_reference_populate_and_warm(RipgrepWorkload(second_worker))
    verify_worker(second_worker.results)

    _start_simultaneous_probes(writer_worker, second_worker)
    return writer_suite.faults()


def run(source_root: Path, evidence: Path) -> None:
    with FixtureResources() as cleanup:
        backend_port = unused_port()
        writer_worker, second_worker = _prepare_workers(
            source_root, evidence, cleanup, backend_port
        )
        writer_suite = ClientSuite(writer_worker, backend=backend_port)
        cleanup.callback(writer_suite.stop_backend)
        uncached_probe_reference = _exercise_workers(writer_suite, second_worker, evidence)

    # The independent final inventory also catches omitted work. No completion can
    # precede client/backend/proxy retirement or bypass these live observations.
    if writer_worker.proxy is None or second_worker.proxy is None:
        raise RuntimeError("client journey requires both observed routes")
    verify_faults(
        writer_worker.results,
        uncached_probe_reference,
        writer_worker.proxy.records,
        EvidenceFiles(writer_worker.evidence).read("invalid-source.log"),
    )
    verify_startup([writer_worker.proxy.records, second_worker.proxy.records])
    write_json(evidence / "client-completed.json", {"completed": True})


def main() -> None:
    argparse.ArgumentParser(description=__doc__).parse_args()
    evidence = Path(os.environ["KUNA_ARTIFACT_DIR"]).resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    run(Path.cwd().resolve(), evidence)


if __name__ == "__main__":
    main()
