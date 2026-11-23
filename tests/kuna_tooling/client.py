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
        root = self.fixture.work / root_name
        root.mkdir(mode=0o700, exist_ok=True)
        self.daemon = Daemon(
            root,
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
        status, body = self.daemon.request("GET", "/_inspect")
        if status != 200:
            raise RuntimeError("diagnostic capture failed")
        write_json(self.fixture.evidence / f"{name}-capture.json", json.loads(body))

    def wait_for_interrupted_upload(self) -> None:
        if self.daemon is None:
            raise RuntimeError("interrupted upload cleanup requires a running backend")
        # Client failure does not settle backend work. Observe physical cleanup before
        # the single repair, never retrying a compiler against its previous outputs.
        deadline_seconds = time.monotonic() + 2
        while any(self.daemon.root.glob(".upload-*")):
            if time.monotonic() >= deadline_seconds:
                raise RuntimeError("interrupted upload did not retire before repair")
            time.sleep(0.01)

    def run(self) -> BuildResult:
        """Run and check the writer recipe, leaving its backend available for readers."""
        fixture = self.fixture
        self.start_backend("cache")
        reference = self.workload.build("uncached-clean", cached=False)
        self.workload.build("populate")
        self.workload.build("warm")
        self.capture("warm")
        self.stop_backend()
        self.start_backend("cache")
        self.workload.build("crash-restart")
        self.stop_backend()
        self.start_backend("empty-cache")
        self.workload.build("empty-restart")
        verify_writer(fixture.results)
        return reference

    def faults(self) -> ProbeResult:
        fixture = self.fixture
        reference = self.probe.reference()
        environment = fixture.start_cache("interrupted", overrides=self.probe.compiler_settings())
        if fixture.proxy is None or self.daemon is None:
            raise RuntimeError("client faults require a proxy and Kuna backend")
        fixture.proxy.should_interrupt_next_put = True
        self.probe.run("interrupted", environment=environment)
        upload_faults = [record for record in fixture.proxy.records if record.get("fault")]
        if len(upload_faults) != 1:
            raise RuntimeError("expected one interrupted upload")
        status, body = self.daemon.request("GET", upload_faults[0]["path"])
        if status != 404:
            raise RuntimeError(f"incomplete object was visible: {status}, {len(body)} bytes")
        self.capture("interrupted")
        self.wait_for_interrupted_upload()

        fixture.proxy.should_interrupt_next_put = False
        self.probe.run("repaired")
        self.probe.run("probe-warm")
        self.probe.invalid_source()
        environment = fixture.start_cache(
            "unavailable-runtime", overrides=self.probe.compiler_settings()
        )
        self.stop_backend()
        self.probe.run("unavailable-runtime", environment=environment)
        startup = fixture.session.start(
            "unavailable-startup",
            fixture.cache_endpoint,
            overrides=self.probe.compiler_settings(),
            expect_success=False,
        )
        fixture.save_result("unavailable-startup", startup)
        return reference


def prepare_workers(
    fixture: Path, evidence: Path, cleanup: FixtureResources, backend_port: int
) -> list[ClientFixture]:
    worker_workspace = cleanup.directory(prefix="client-workers-", parent=fixture.parent)
    workers: list[ClientFixture] = []
    for worker_name in ("a", "b"):
        source_root = worker_workspace / worker_name / "ripgrep"
        source_root.parent.mkdir()
        subprocess.run(
            ["git", "clone", "--quiet", "--no-hardlinks", str(fixture), str(source_root)],
            check=True,
        )
        runtime_root = source_root / ".kuna-client"
        runtime_root.mkdir()
        worker_evidence = evidence / worker_name
        worker_evidence.mkdir()
        socket_root = cleanup.directory(prefix=f"kuna-{worker_name}-")
        worker = ClientFixture(
            runtime_root,
            worker_evidence,
            source_root=source_root,
            socket_path=socket_root / "sccache.sock",
        )
        cleanup.callback(worker.close)
        worker.start_trace(backend_port)
        workers.append(worker)
    return workers


def simultaneous_probes(a: ClientFixture, b: ClientFixture) -> None:
    barrier = threading.Barrier(2)

    def start(fixture: ClientFixture) -> dict[str, str]:
        barrier.wait(timeout=5)
        return fixture.start_cache(
            "simultaneous-probe", overrides=CompilerProbe(fixture).compiler_settings()
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        startups = [executor.submit(start, worker) for worker in (a, b)]
        for startup in startups:
            startup.result(timeout=20)
    for worker in (a, b):
        worker.session.stop("simultaneous-probe")


def exercise_workers(suite: ClientSuite, b: ClientFixture, evidence: Path) -> ProbeResult:
    a = suite.fixture
    layouts: list[dict[str, object]] = []
    for worker in (a, b):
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
                "sccache_sha256": hashlib.sha256(Path(a.session.binary).read_bytes()).hexdigest(),
                "workers": layouts,
            },
        ),
    )
    suite.run()
    workload = RipgrepWorkload(b)
    workload.build("uncached-clean", cached=False)
    workload.build("populate")
    workload.build("warm")
    verify_worker(b.results)
    simultaneous_probes(a, b)
    return suite.faults()


def run(source_root: Path, evidence: Path) -> None:
    with FixtureResources() as cleanup:
        backend_port = unused_port()
        a, b = prepare_workers(source_root, evidence, cleanup, backend_port)
        suite = ClientSuite(a, backend=backend_port)
        cleanup.callback(suite.stop_backend)
        reference = exercise_workers(suite, b, evidence)

    # The independent final inventory also catches omitted work. No completion can
    # precede client/backend/proxy retirement or bypass these live observations.
    if a.proxy is None or b.proxy is None:
        raise RuntimeError("client journey requires both observed routes")
    verify_faults(
        a.results, reference, a.proxy.records, EvidenceFiles(a.evidence).read("invalid-source.log")
    )
    verify_startup([a.proxy.records, b.proxy.records])
    write_json(evidence / "client-completed.json", {"completed": True})


def main() -> None:
    argparse.ArgumentParser(description=__doc__).parse_args()
    evidence = Path(os.environ["KUNA_ARTIFACT_DIR"]).resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    run(Path.cwd().resolve(), evidence)


if __name__ == "__main__":
    main()
