"""Opt-in Myran CI feasibility pilot on successive matching-path Linux workers.

The caller supplies a pristine source export and an absent, identical runner root
for each worker. Only the settled shared store crosses workers, never targets or
client state. This is loopback research, not protected remote-service qualification.
"""

import argparse
import hashlib
import os
import shutil
import subprocess
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Literal

from kuna_tooling.client_fixture import ClientFixture
from kuna_tooling.client_history import ObservedWorkload, observed_workload
from kuna_tooling.measurement import (
    measurement_identity,
    require_artifacts,
    store_snapshot,
    write_json,
)
from kuna_tooling.source import ROOT, source_paths

VARIANTS = {"base": "", "limited-debug": "-C debuginfo=1"}
COMMANDS = {
    "compile": ["cargo", "test", "--workspace", "--locked", "--offline", "--no-run"],
    "ci": ["cargo", "xtask", "ci"],
}
Mode = Literal["uncached", "local", "shared"]


def source_inventory(root: Path) -> dict[str, str]:
    """Inventory a pristine export, excluding only Git metadata and generated outputs."""
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
        and not {".git", "target", ".tmp", "__pycache__"}.intersection(path.relative_to(root).parts)
    }


def prepare_source(source: Path, runner: Path) -> dict[str, str]:
    """Copy a pristine export into the caller-owned root and create indexless Git metadata.

    Myran's CI discovers maintained Python through git ls-files, including untracked
    sources. No source commit, staging or shared repository configuration is needed.
    """
    inventory = source_inventory(source)
    if not inventory or "Cargo.lock" not in inventory:
        raise ValueError("supply a pristine Myran source export with its lockfile")
    shutil.copytree(
        source,
        runner,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns(".git", "target", ".tmp", "__pycache__"),
    )
    subprocess.run(["git", "init", "--quiet", "--template=", str(runner)], check=True, timeout=20)
    return inventory


def artifacts(target: Path) -> dict[str, str]:
    """Observe cacheable outputs and the worker-local Myran executable, not docs or timestamps."""
    result = {
        str(path.relative_to(target)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted((target / "debug/deps").iterdir())
        if path.suffix in {".rlib", ".rmeta", ".d"}
    }
    binary = target / "debug/myran"
    if not result or not binary.is_file():
        raise RuntimeError("Myran compilation produced no artifact control or executable")
    result["debug/myran"] = hashlib.sha256(binary.read_bytes()).hexdigest()
    output = subprocess.check_output([str(binary), "--help"], timeout=20)
    if b"Usage:" not in output or b"myran" not in output.lower():
        raise RuntimeError("Myran executable did not produce its expected help")
    return result


def settled_workload(
    fixture: ClientFixture, name: str, reads: int, writes: int
) -> ObservedWorkload:
    proxy = fixture.proxy
    if proxy is None:
        raise RuntimeError("shared observations require the trace proxy")
    for _ in range(100):
        with proxy.lock:
            records = [record for record in proxy.records if record["phase"] == name]
        workload = observed_workload(records)
        successful_puts = sum(
            record["method"] == "PUT" and record.get("status") == 201 for record in records
        )
        if sum(workload["get_statuses"].values()) >= reads and successful_puts >= writes:
            return workload
        time.sleep(0.01)
    raise RuntimeError("HTTP observations did not settle after client writes")


def trial(
    fixture: ClientFixture,
    phase: str,
    variant: str,
    mode: Mode,
    reference: dict[str, str] | None,
) -> dict[str, str]:
    target = fixture.source_root / "target"
    if target.exists():
        shutil.rmtree(target)
    name = f"{phase}-{variant}-{mode}"
    settings = {
        "RUSTUP_TOOLCHAIN": "1.96.1",
        "CARGO_TARGET_DIR": str(target),
        "CARGO_INCREMENTAL": "0",
        "CARGO_BUILD_JOBS": "4",
        "CARGO_TERM_COLOR": "never",
        "CARGO_NET_OFFLINE": "true",
        "RUSTFLAGS": VARIANTS[variant],
    }
    environment = fixture.session.environment(settings)
    started = time.monotonic()
    if mode == "shared":
        environment = fixture.start_cache(name, overrides=settings)
    elif mode == "local":
        environment = fixture.session.start(name, None, overrides=settings)
    if mode != "uncached":
        environment["RUSTC_WRAPPER"] = fixture.session.binary

    command = fixture.session.command(
        COMMANDS[phase], name, environment=environment, timeout_seconds=900
    )
    service_finished = time.monotonic()
    result: dict[str, object] = {"command": command, "target_state": "fresh", "settings": settings}
    if mode != "uncached":
        stats = fixture.session.stats(name, environment, successful_compilation=True)
        result["stats"] = stats
        write_json(fixture.evidence / f"{name}-stats.json", stats)
        counters = stats["stats"]
        result["cache"] = {
            "hits": sum(counters["cache_hits"]["counts"].values()),
            "misses": sum(counters["cache_misses"]["counts"].values()),
            "noncacheable_compilations": counters["non_cacheable_compilations"],
            "requests_not_cacheable": counters["requests_not_cacheable"],
            "noncacheable_reasons": counters["not_cached"],
        }
        # Cargo can successfully finish after build-script compiler capability probes fail.
        # Keep those failures visible. Command success and independent outputs own acceptance.
        if counters["cache_write_errors"]:
            raise RuntimeError(f"{name}: client cache writes failed")
        fixture.session.stop(name)
        service_finished = time.monotonic()
        if mode == "shared":
            reads = sum(counters["cache_hits"]["counts"].values()) + sum(
                counters["cache_misses"]["counts"].values()
            )
            result["workload"] = settled_workload(fixture, name, reads, counters["cache_writes"])
            result["store"] = store_snapshot(fixture.work / "store")
    # Store hashing and artifact controls stay outside the measured service window.
    result["service_seconds"] = service_finished - started

    observed = artifacts(target)
    result["artifacts"] = observed
    result["matches_uncached"] = False
    write_json(fixture.evidence / f"{name}.json", result)
    if reference is not None:
        require_artifacts(observed, reference)
        result["matches_uncached"] = True
        write_json(fixture.evidence / f"{name}.json", result)
    return observed


def run(source: Path, runner: Path, evidence: Path, seed: Path | None) -> None:
    source, runner, evidence = source.resolve(), runner.resolve(), evidence.resolve()
    if source == runner or source in runner.parents or runner in source.parents:
        raise ValueError("runner and source must be disjoint")
    if evidence == runner or runner in evidence.parents:
        raise ValueError("evidence must survive runner removal")
    # Exclusive creation is the ownership boundary. Never adopt an existing root.
    # Retain failures for triage, including failed client/backend retirement.
    runner.mkdir()
    run_owned(source, runner, evidence, seed)
    shutil.rmtree(runner)


def cgroup_observation() -> dict[str, object]:
    membership = Path("/proc/self/cgroup").read_text()
    unified = next((line[3:] for line in membership.splitlines() if line.startswith("0::")), None)
    controls: dict[str, dict[str, str]] = {}
    if unified is not None:
        root = Path("/sys/fs/cgroup")
        group = root / unified.lstrip("/")
        # Applied parent limits matter even when the leaf itself says max.
        for directory in (group, *group.parents):
            if not directory.is_relative_to(root):
                break
            controls[str(directory)] = {
                name: (directory / name).read_text().strip()
                for name in ("cpu.max", "memory.high", "memory.max", "memory.swap.max")
                if (directory / name).is_file()
            }
    return {"membership": membership, "controls": controls}


def pilot_filesystem(runner: Path) -> dict[str, object]:
    filesystem = subprocess.check_output(
        ["findmnt", "--noheadings", "--output", "FSTYPE", "--target", str(runner)],
        text=True,
        timeout=20,
    ).strip()
    if filesystem != "ext4":
        raise ValueError("pilot requires owned ext4 scratch, not tmpfs-backed compiler targets")
    space = os.statvfs(runner)
    return {
        "filesystem": filesystem,
        "available_bytes": space.f_bavail * space.f_frsize,
        "free_inodes": space.f_favail,
        "root": str(runner),
        "scope": "initial physical availability, not a hard quota or a 32-GiB capacity qualification",
    }


def run_owned(source: Path, runner: Path, evidence: Path, seed: Path | None) -> None:
    evidence.mkdir(parents=True)
    write_json(evidence / "filesystem.json", pilot_filesystem(runner))
    source_before = prepare_source(source, runner)
    write_json(evidence / "myran-source.json", source_before)
    manifest = evidence / "source-sha256.txt"
    manifest.write_text(
        "".join(
            f"{hashlib.sha256((ROOT / name).read_bytes()).hexdigest()}  {name}\n"
            for name in source_paths(ROOT)
        )
    )
    work = runner / ".tmp/runner-pilot"
    work.mkdir(parents=True)
    with ExitStack() as cleanup:
        preparation = evidence / "preparation"
        preparation.mkdir()
        fixture = ClientFixture(work, preparation, mode="direct", source_root=runner)
        cleanup.callback(fixture.close)
        settings = {
            "RUSTUP_TOOLCHAIN": "1.96.1",
            "CARGO_INCREMENTAL": "0",
            "CARGO_BUILD_JOBS": "4",
            "CARGO_TERM_COLOR": "never",
            "CARGO_TARGET_DIR": str(runner / "target"),
        }
        # This pilot is explicitly tied to Myran's inspected compiler, not Kuna's compiler.
        if 'channel = "1.96.1"' not in (runner / "rust-toolchain.toml").read_text():
            raise ValueError("Myran compiler changed; redeclare the pilot before measuring")
        environment = fixture.session.environment(settings)
        identity = measurement_identity(
            evidence,
            {
                "runner_root": str(runner),
                "worker_id": os.environ.get("INFRA_JOB_ID"),
                "source_id": os.environ.get("INFRA_SOURCE_ID"),
                "commands": COMMANDS,
                "variants": VARIANTS,
                "settings": settings,
                "cargo_home": environment.get("CARGO_HOME", str(Path.home() / ".cargo")),
                "environment": {
                    name: environment.get(name)
                    for name in (
                        "HOME",
                        "PATH",
                        "RUSTC",
                        "RUSTDOC",
                        "RUSTUP_HOME",
                        "CARGO_HOME",
                        "CARGO_BUILD_TARGET",
                        "CARGO_BUILD_RUSTFLAGS",
                        "CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUSTFLAGS",
                    )
                },
                "host": list(os.uname()),
                "cgroup": cgroup_observation(),
                "compiler": subprocess.check_output(["rustc", "-Vv"], env=environment, text=True),
                "client": subprocess.check_output([fixture.session.binary, "--version"], text=True),
                "client_sha256": hashlib.sha256(
                    Path(fixture.session.binary).read_bytes()
                ).hexdigest(),
                "myran_source_sha256": hashlib.sha256(
                    (evidence / "myran-source.json").read_bytes()
                ).hexdigest(),
                "seed": str(seed) if seed else None,
                "normalization": "none",
                "git_metadata": "fresh indexless repository for Myran's source-inventory gate",
                "topology": "successive queue workers, matching paths, loopback backend; settled store copied only",
                "limits": {"entries": 256, "logical_bytes": 1073741824},
                "predeclared_useful_reuse": {
                    "minimum_eligible_hit_fraction": 1.0,
                    "minimum_hits": 1,
                    "maximum_compile_fraction_of_uncached": 0.8,
                    "maximum_ci_fraction_of_uncached": 1.05,
                    "interpretation": "one pair is exploratory, not a statistical performance qualification",
                },
            },
        )
        write_json(evidence / "identity.json", identity)
        for name, command in (
            ("fetch", ["cargo", "fetch", "--locked"]),
            ("setup", ["cargo", "xtask", "setup"]),
        ):
            write_json(
                preparation / f"{name}.json",
                fixture.session.command(
                    command, name, environment=environment, timeout_seconds=900
                ),
            )

    for phase in COMMANDS:
        references: dict[str, dict[str, str]] = {}
        for mode in ("uncached", "local", "shared"):
            trial_work = work / phase / mode
            trial_work.mkdir(parents=True)
            trial_evidence = evidence / phase / mode
            trial_evidence.mkdir(parents=True)
            with ExitStack() as cleanup:
                fixture = ClientFixture(
                    trial_work,
                    trial_evidence,
                    mode="trace" if mode == "shared" else "direct",
                    source_root=runner,
                )
                cleanup.callback(fixture.close)
                if mode == "shared":
                    if seed is not None:
                        shutil.copytree(seed / f"store-{phase}", trial_work / "store")
                    fixture.start_backend("store")
                for variant in VARIANTS:
                    observed = trial(fixture, phase, variant, mode, references.get(variant))
                    if mode == "uncached":
                        references[variant] = observed
                if mode == "shared":
                    fixture.stop_backend()
                    shutil.copytree(trial_work / "store", evidence / f"store-{phase}")
    if source_inventory(source) != source_before or source_inventory(runner) != source_before:
        raise RuntimeError("Myran source changed during the experiment")
    write_json(
        evidence / "completed.json",
        {"completed": True, "worker_id": os.environ.get("INFRA_JOB_ID")},
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--runner-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=Path)
    args = parser.parse_args()
    run(
        args.source.resolve(),
        args.runner_root.absolute(),
        args.output.resolve(),
        args.seed.resolve() if args.seed is not None else None,
    )


if __name__ == "__main__":
    main()
