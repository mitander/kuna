"""Test aggregate read-timeout feasibility with a small, dependency-ordered Cargo build.

This is a research experiment, not released-client qualification. Four independent
lanes each contain eight cacheable libraries. Even four concurrent one-second
lookups can recur on eight dependency levels. Existing client, transport, output
and process-lifetime owners supply the mechanisms. No build-path companion exists.
"""

import argparse
import hashlib
import os
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from textwrap import dedent
from typing import TypedDict

from kuna_tooling.client_fixture import ClientFixture
from kuna_tooling.compiler_probe import CompilerProbe
from kuna_tooling.lookup_proxy import LookupProxy
from kuna_tooling.measurement import require_artifacts, write_json
from kuna_tooling.ripgrep import artifact_manifest
from kuna_tooling.server import unused_port

LANES = 4
DEPTH = 8
WATCHDOG_SECONDS = 90


class BuildObservation(TypedDict):
    settled_seconds: float
    binary_sha256: str
    artifact_manifest: dict[str, str]
    daemon_pid: int | None


def prepare_workload(root: Path) -> None:
    """Create a network-independent graph with a literal executable result of 32."""
    tips: list[str] = []
    for lane in range(LANES):
        for level in range(DEPTH):
            name = f"lane{lane}_level{level}"
            crate = root / name
            (crate / "src").mkdir(parents=True)
            dependencies = ""
            value = "1"
            if level:
                previous = f"lane{lane}_level{level - 1}"
                dependencies = f'{previous} = {{ path = "../{previous}" }}\n'
                value = f"{previous}::value() + 1"
            manifest = dedent(f"""\
                [package]
                name = "{name}"
                version = "0.1.0"
                edition = "2021"
                [dependencies]
                """)
            (crate / "Cargo.toml").write_text(manifest + dependencies)
            (crate / "src/lib.rs").write_text(f"pub fn value() -> u32 {{ {value} }}\n")
        tips.append(f"lane{lane}_level{DEPTH - 1}")
    (root / "src").mkdir()
    total_value = " + ".join(f"{tip}::value()" for tip in tips)
    (root / "src/main.rs").write_text(f'fn main() {{ println!("{{}}", {total_value}); }}\n')

    manifest = dedent("""\
        [package]
        name = "outage_probe"
        version = "0.1.0"
        edition = "2021"
        [dependencies]
        """)
    dependencies = "".join(f'{tip} = {{ path = "{tip}" }}\n' for tip in tips)
    workspace = dedent("""\
        [workspace]
        members = ["lane*"]
        """)
    (root / "Cargo.toml").write_text(manifest + dependencies + workspace)
    subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=root, check=True, timeout=30)


def build(
    fixture: ClientFixture,
    name: str,
    *,
    cached: bool,
    environment: dict[str, str],
    expected_hits: int = 0,
) -> BuildObservation:
    """Time through client-reported write settlement, retaining independently readable outputs.

    Startup and final daemon retirement are recorded separately. These windows alone
    are lower bounds on whole-build cost, sufficient to disprove but not prove a cap.
    Target cleanup and artifact inspection are outside the measured window.
    """
    target = fixture.work / "target"
    if target.exists():
        shutil.rmtree(target)
    if fixture.proxy is not None:
        fixture.proxy.phase = name
    started = time.monotonic()
    if cached:
        fixture.session.command(
            [fixture.session.binary, "--zero-stats"], name + "-zero", environment=environment
        )
    command = fixture.session.command(
        ["cargo", "build", "--locked", "--offline", "-j", str(LANES)],
        name,
        environment=environment,
    )
    write_json(fixture.evidence / f"{name}-command.json", command)
    if cached:
        statistics = fixture.session.stats(name, environment, successful_compilation=True)
        write_json(fixture.evidence / f"{name}-stats.json", statistics)
        counters = statistics["stats"]
        hits = sum(counters["cache_hits"]["counts"].values())
        if hits != expected_hits or counters["cache_write_errors"]:
            raise RuntimeError(f"{name}: unexpected hits or cache write errors")
    elapsed = time.monotonic() - started

    executable = target / "debug/outage_probe"
    output = subprocess.check_output([str(executable)], timeout=10)
    if output != b"32\n":
        raise RuntimeError(f"{name}: incorrect executable result")
    observation: BuildObservation = {
        "settled_seconds": elapsed,
        "binary_sha256": hashlib.sha256(executable.read_bytes()).hexdigest(),
        "artifact_manifest": artifact_manifest(target),
        "daemon_pid": fixture.session.pid,
    }
    write_json(fixture.evidence / f"{name}.json", observation)
    retained = fixture.evidence / f"{name}-artifacts"
    retained.mkdir()
    shutil.copy2(executable, retained / executable.name)
    for relative in observation["artifact_manifest"]:
        destination = retained / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(target / relative, destination)
    return observation


def require_output(result: BuildObservation, reference: BuildObservation) -> None:
    if result["binary_sha256"] != reference["binary_sha256"]:
        raise RuntimeError("cached executable differs from worker-local uncached control")
    require_artifacts(result["artifact_manifest"], reference["artifact_manifest"])


def run(evidence: Path) -> None:
    with ExitStack() as cleanup:
        # Use the queue workspace filesystem, not /tmp tmpfs, for compiler output.
        root = Path(cleanup.enter_context(tempfile.TemporaryDirectory(prefix="outage-", dir=".")))
        root = root.resolve()
        prepare_workload(root)
        shutil.copytree(root, evidence / "workload-source")
        proxy = LookupProxy(unused_port(), evidence / "http.jsonl")
        cleanup.callback(proxy.server_close)
        fixture = ClientFixture(
            root,
            evidence,
            source_root=root,
            proxy=proxy,
            skip_cache_check=True,
            read_timeout_seconds=1,
        )
        cleanup.callback(fixture.close)
        fixture.start_backend("cache")
        settings = {"CARGO_TARGET_DIR": str(root / "target"), "CARGO_INCREMENTAL": "0"}
        write_json(
            evidence / "identity.json",
            {
                "sccache_sha256": hashlib.sha256(
                    Path(fixture.session.binary).read_bytes()
                ).hexdigest(),
                "rustc": subprocess.check_output(["rustc", "-vV"], text=True, timeout=10),
                "cache_environment": {
                    key: value
                    for key, value in fixture.cache_environment(settings).items()
                    if key.startswith("SCCACHE_")
                },
                "lanes": LANES,
                "depth": DEPTH,
                "watchdog_seconds": WATCHDOG_SECONDS,
                "run_id": os.environ.get("INFRA_JOB_ID"),
                "source_id": os.environ.get("INFRA_SOURCE_ID"),
            },
        )
        reference = build(
            fixture, "uncached", cached=False, environment=fixture.session.environment(settings)
        )
        environment = fixture.start_cache("healthy", overrides=settings)
        environment["RUSTC_WRAPPER"] = fixture.session.binary
        for name, expected_hits in (("populate", 0), ("warm", 32)):
            require_output(
                build(
                    fixture, name, cached=True, environment=environment, expected_hits=expected_hits
                ),
                reference,
            )
        fixture.session.stop("healthy")
        CompilerProbe(fixture).qualify_invalid_source()

        startup_started = time.monotonic()
        environment = fixture.start_cache("outage", overrides=settings)
        startup_seconds = time.monotonic() - startup_started
        environment["RUSTC_WRAPPER"] = fixture.session.binary
        proxy.should_stall_all_gets = True

        def watchdog_release() -> None:
            write_json(evidence / "watchdog-release.json", {"released": True})
            proxy.stall_release.set()

        watchdog = threading.Timer(WATCHDOG_SECONDS, watchdog_release)
        watchdog.start()
        try:
            stalled = build(fixture, "stalled", cached=True, environment=environment)
            require_output(stalled, reference)
            additional = stalled["settled_seconds"] - reference["settled_seconds"]
            write_json(
                evidence / "finding.json",
                {
                    "additional_build_seconds_lower_bound": additional,
                    "startup_seconds": startup_seconds,
                    "five_second_cap_disproved": additional > 5,
                    "whole_build_qualified": False,
                },
            )
            # One repeat diagnoses whether failure state persists in this same daemon.
            # Do not expand to the remaining fault matrix after this bounded pair.
            repeated = build(fixture, "same-daemon-repeat", cached=True, environment=environment)
            require_output(repeated, reference)
            proxy.should_stall_all_gets = False
            require_output(
                build(fixture, "recovered", cached=True, environment=environment, expected_hits=32),
                reference,
            )
            retirement_started = time.monotonic()
            fixture.session.stop("outage")
            write_json(
                evidence / "retirement.json",
                {"seconds": time.monotonic() - retirement_started, "observed_retired": True},
            )
        finally:
            watchdog.cancel()
            watchdog.join()
        if proxy.stall_release.is_set():
            raise RuntimeError("outage experiment required watchdog assistance")

    write_json(
        evidence / "observations-completed.json",
        {"completed": True, "whole_build_qualified": False},
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    evidence = Path(os.environ["KUNA_ARTIFACT_DIR"]).resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    if any(evidence.iterdir()):
        parser.error("artifact directory must be empty")
    run(evidence)


if __name__ == "__main__":
    main()
