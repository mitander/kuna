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

from kuna_tooling.client import (
    BUILD_JOBS,
    ClientSuite,
    measurement_identity,
    require_artifacts,
    require_probe_output,
    write_json,
)

BUILD = ["cargo", "build", "--locked", "--offline", "-j", str(BUILD_JOBS), "--bin", "rg"]


def require_output(result: dict, reference: dict) -> None:
    if result["binary_sha256"] != reference["binary_sha256"]:
        raise RuntimeError("executable differs from this worker's uncached reference")
    require_artifacts(result["artifact_manifest"], reference["artifact_manifest"])


def hit_summary(result: dict) -> dict:
    stats = result["stats"]["stats"]
    hits = sum(stats["cache_hits"]["counts"].values())
    misses = sum(stats["cache_misses"]["counts"].values())
    return {
        "hits": hits,
        "misses": misses,
        "hit_fraction": hits / (hits + misses) if hits + misses else None,
        "noncacheable_compilations": stats["non_cacheable_compilations"],
        "requests_not_cacheable": stats["requests_not_cacheable"],
        "noncacheable_reasons": stats["not_cached"],
    }


def prepare_workers(fixture: Path, evidence: Path, cleanup: ExitStack) -> list[ClientSuite]:
    workspace = fixture.parent / "client-workers"
    workspace.mkdir()
    workers = []
    for name in ("a", "b"):
        source = workspace / name / "ripgrep"
        source.parent.mkdir()
        subprocess.run(
            ["git", "clone", "--quiet", "--no-hardlinks", str(fixture), str(source)], check=True
        )
        work = source / ".kuna-client"
        work.mkdir()
        output = evidence / name
        output.mkdir()
        socket_root = cleanup.enter_context(tempfile.TemporaryDirectory(prefix=f"kuna-{name}-"))
        suite = ClientSuite(work, output, source_root=source)
        cleanup.callback(suite.close)
        suite.environment["SCCACHE_SERVER_UDS"] = str(Path(socket_root) / "sccache.sock")
        workers.append(suite)
    return workers


def qualify_probes(suite: ClientSuite) -> None:
    reference = suite.probe_reference()
    for name in ("valid-probe", "warm-probe"):
        result = suite.probe(name)
        require_probe_output(result, reference)
        stats = result["stats"]["stats"]
        expected_hits = 1 if name == "warm-probe" else 0
        expected_writes = 0 if name == "warm-probe" else 1
        if (
            sum(stats["cache_hits"]["counts"].values()) != expected_hits
            or sum(stats["cache_misses"]["counts"].values()) != expected_writes
            or stats["cache_writes"] != expected_writes
            or stats["cache_write_errors"] != 0
        ):
            raise RuntimeError("probe population or warm-hit control failed")
    suite.qualify_invalid_source()


def simultaneous_probes(a: ClientSuite, b: ClientSuite) -> None:
    barrier = threading.Barrier(2)

    def start(suite):
        barrier.wait(timeout=5)
        return suite.start_cache("simultaneous-probe")

    with ThreadPoolExecutor(max_workers=2) as executor:
        calls = [executor.submit(start, suite) for suite in (a, b)]
        for call in calls:
            call.result(timeout=20)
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
        b.proxy.backend_port = a.backend_port
        controls = {
            "a": a.build("uncached-reference", cached=False, collect_artifacts=True),
            "b": b.build("uncached-reference", cached=False, collect_artifacts=True),
        }
        population = a.build("populate", collect_artifacts=True)
        require_output(population, controls["a"])
        warm = a.build("same-root-warm", expected_hits=33, collect_artifacts=True)
        require_output(warm, controls["a"])
        cross_root = b.build("cross-root", expected_hits=None, collect_artifacts=True)
        require_output(cross_root, controls["b"])
        worker_b_warm = b.build("same-root-warm", expected_hits=33, collect_artifacts=True)
        require_output(worker_b_warm, controls["b"])
        write_json(
            evidence / "summary.json",
            {
                "same_root": hit_summary(warm),
                "cross_root": hit_summary(cross_root),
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
