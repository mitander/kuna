"""Qualify client reuse across two worker roots using the existing ClientSuite.

Each worker has its own uncached artifact control, target and sccache daemon.
Worker A populates the shared cache before worker B attempts cross-root reuse.
This fixture does not establish a whole-build outage allowance.
"""

import hashlib
import os
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from typing import TypedDict

from kuna_tooling.client import (
    BUILD_JOBS,
    ClientSuite,
    measurement_identity,
    require_artifacts,
    require_probe_output,
    write_json,
)
from kuna_tooling.client_records import BuildArtifacts, CachedBuildResult

BUILD = ["cargo", "build", "--locked", "--offline", "-j", str(BUILD_JOBS), "--bin", "rg"]


def require_output(result: BuildArtifacts, reference: BuildArtifacts) -> None:
    if result["binary_sha256"] != reference["binary_sha256"]:
        raise RuntimeError("executable differs from this worker's uncached reference")

    observed_artifacts = result.get("artifact_manifest")
    expected_artifacts = reference.get("artifact_manifest")
    if observed_artifacts is None or expected_artifacts is None:
        raise KeyError("artifact_manifest")
    require_artifacts(observed_artifacts, expected_artifacts)


class HitSummary(TypedDict):
    hits: int
    misses: int
    hit_fraction: float | None
    noncacheable_compilations: int
    requests_not_cacheable: int
    noncacheable_reasons: dict[str, int]


def hit_summary(result: CachedBuildResult) -> HitSummary:
    cache_counters = result["stats"]["stats"]
    hit_count = sum(cache_counters["cache_hits"]["counts"].values())
    miss_count = sum(cache_counters["cache_misses"]["counts"].values())
    return {
        "hits": hit_count,
        "misses": miss_count,
        "hit_fraction": hit_count / (hit_count + miss_count) if hit_count + miss_count else None,
        "noncacheable_compilations": cache_counters["non_cacheable_compilations"],
        "requests_not_cacheable": cache_counters["requests_not_cacheable"],
        "noncacheable_reasons": cache_counters["not_cached"],
    }


def prepare_workers(fixture: Path, evidence: Path, cleanup: ExitStack) -> list[ClientSuite]:
    worker_workspace = fixture.parent / "client-workers"
    worker_workspace.mkdir()
    workers: list[ClientSuite] = []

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

        socket_root = cleanup.enter_context(
            tempfile.TemporaryDirectory(prefix=f"kuna-{worker_name}-")
        )
        suite = ClientSuite(runtime_root, worker_evidence, source_root=source_root)
        cleanup.callback(suite.close)
        suite.environment["SCCACHE_SERVER_UDS"] = str(Path(socket_root) / "sccache.sock")
        workers.append(suite)

    return workers


def qualify_probes(suite: ClientSuite) -> None:
    reference = suite.probe_reference()
    for name in ("valid-probe", "warm-probe"):
        result = suite.probe(name)
        require_probe_output(result, reference)

        cache_counters = result["stats"]["stats"]
        expected_hit_count = 1 if name == "warm-probe" else 0
        expected_write_count = 0 if name == "warm-probe" else 1
        if (
            sum(cache_counters["cache_hits"]["counts"].values()) != expected_hit_count
            or sum(cache_counters["cache_misses"]["counts"].values()) != expected_write_count
            or cache_counters["cache_writes"] != expected_write_count
            or cache_counters["cache_write_errors"] != 0
        ):
            raise RuntimeError("probe population or warm-hit control failed")

    suite.qualify_invalid_source()


def simultaneous_probes(a: ClientSuite, b: ClientSuite) -> None:
    barrier = threading.Barrier(2)

    def start(suite: ClientSuite) -> dict[str, str]:
        barrier.wait(timeout=5)
        return suite.start_cache("simultaneous-probe")

    with ThreadPoolExecutor(max_workers=2) as executor:
        startup_calls = [executor.submit(start, suite) for suite in (a, b)]
        for startup_call in startup_calls:
            startup_call.result(timeout=20)

    for suite in (a, b):
        suite.stop_cache("simultaneous-probe")


def run(evidence: Path) -> None:
    fixture = Path.cwd().resolve()
    with ExitStack() as cleanup:
        a, b = prepare_workers(fixture, evidence, cleanup)
        identity = measurement_identity(
            evidence,
            {
                "build": BUILD,
                "incremental": False,
                "rustflags": None,
                "cargo_encoded_rustflags": None,
                "normalization": "none",
                "key_prefix": "rust-ci/v1",
                "sccache_sha256": hashlib.sha256(Path(a.sccache).read_bytes()).hexdigest(),
                "workers": [
                    {
                        "source_root": str(suite.source_root),
                        "source_commit": subprocess.check_output(
                            ["git", "rev-parse", "HEAD"], cwd=suite.source_root, text=True
                        ).strip(),
                        "lockfile_sha256": hashlib.sha256(
                            (suite.source_root / "Cargo.lock").read_bytes()
                        ).hexdigest(),
                        "target": suite.environment["CARGO_TARGET_DIR"],
                        "client_socket": suite.environment["SCCACHE_SERVER_UDS"],
                        "client_configuration": suite.environment["SCCACHE_CONF"],
                        "environment": {
                            name: suite.environment.get(name)
                            for name in (
                                "CARGO_HOME",
                                "CARGO_TARGET_DIR",
                                "CARGO_INCREMENTAL",
                                "RUSTUP_TOOLCHAIN",
                                "RUSTFLAGS",
                                "CARGO_ENCODED_RUSTFLAGS",
                                "CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUSTFLAGS",
                            )
                        },
                    }
                    for suite in (a, b)
                ],
            },
        )
        write_json(evidence / "identity.json", identity)

        a.start_backend("shared-cache")
        b.backend_port = a.backend_port
        if b.proxy is None:
            raise RuntimeError("client reuse requires a trace proxy")
        b.proxy.backend_port = a.backend_port

        uncached_controls = {
            "a": a.build("uncached-reference", cached=False, collect_artifacts=True),
            "b": b.build("uncached-reference", cached=False, collect_artifacts=True),
        }

        population_result = a.build("populate", collect_artifacts=True)
        require_output(population_result, uncached_controls["a"])
        worker_a_warm = a.build("same-root-warm", expected_hits=33, collect_artifacts=True)
        require_output(worker_a_warm, uncached_controls["a"])

        cross_root_result = b.build("cross-root", expected_hits=None, collect_artifacts=True)
        require_output(cross_root_result, uncached_controls["b"])
        worker_b_warm = b.build("same-root-warm", expected_hits=33, collect_artifacts=True)
        require_output(worker_b_warm, uncached_controls["b"])

        write_json(
            evidence / "summary.json",
            {
                "same_root": hit_summary(worker_a_warm),
                "cross_root": hit_summary(cross_root_result),
                "worker_b_warm": hit_summary(worker_b_warm),
                "normalization": "none; cross-root byte equality is not required",
                "key_inputs": {
                    "cwd": "sccache 0.18.0 hashes the compilation working directory unconditionally",
                    "cargo_environment": "most CARGO_* values are hashed, including target and manifest paths",
                    "source": "https://github.com/mozilla/sccache/blob/v0.18.0/src/compiler/rust.rs#L1565-L1597",
                    "compiler_flags": "debug, incremental disabled, baseline target CPU, no remapping",
                },
            },
        )

        for suite in (a, b):
            qualify_probes(suite)
        simultaneous_probes(a, b)

    write_json(evidence / "completed.json", {"completed": True, "phase": "reuse", "workers": 2})


def main() -> None:
    evidence = Path(os.environ["KUNA_ARTIFACT_DIR"]).resolve() / "reuse"
    evidence.mkdir()
    run(evidence)


if __name__ == "__main__":
    main()
