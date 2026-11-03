"""Build and independently exercise the concrete ripgrep workload.

Every build has a fresh target directory. Full cacheable artifact inventories are
optional because only worker-root reuse currently compares them.
"""

import hashlib
import shutil
import subprocess
from pathlib import Path
from typing import Literal, overload

from kuna_tooling.client_fixture import ClientFixture
from kuna_tooling.client_records import BuildArtifacts, BuildResult, CachedBuildResult

BUILD_JOBS = 4


def artifact_manifest(target: Path) -> dict[str, str]:
    """Hash the rlib, metadata and dep-info outputs eligible for Rust cache restoration."""
    return {
        str(path.relative_to(target)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted((target / "debug/deps").iterdir())
        if path.suffix in {".rlib", ".rmeta", ".d"}
    }


class RipgrepWorkload:
    def __init__(self, fixture: ClientFixture) -> None:
        self.fixture = fixture

    def compiler_settings(self, rustflags: str | None = None) -> dict[str, str]:
        settings = {"CARGO_TARGET_DIR": str(self.fixture.work / "target"), "CARGO_INCREMENTAL": "0"}
        if rustflags is not None:
            settings["RUSTFLAGS"] = rustflags
        return settings

    def verify_binary(self, name: str) -> str:
        executable = self.fixture.work / "target/debug/rg"
        sample_path = self.fixture.work / "sample.txt"
        sample_path.write_text("alpha\nbeta\nalpha beta\n")
        result = subprocess.run(
            [
                str(executable),
                "--no-config",
                "--fixed-strings",
                "--count",
                "alpha",
                str(sample_path),
            ],
            capture_output=True,
            check=True,
        )
        if result.stdout != b"2\n":
            raise RuntimeError(f"{name}: wrong executable output: {result.stdout!r}")
        return hashlib.sha256(executable.read_bytes()).hexdigest()

    @overload
    def build(
        self,
        name: str,
        *,
        cached: Literal[True] = True,
        expected_hits: int | None = 0,
        collect_artifacts: bool = False,
        rustflags: str | None = None,
    ) -> CachedBuildResult: ...

    @overload
    def build(
        self,
        name: str,
        *,
        cached: Literal[False],
        expected_hits: int | None = 0,
        collect_artifacts: bool = False,
        rustflags: str | None = None,
    ) -> BuildResult: ...

    @overload
    def build(
        self,
        name: str,
        *,
        cached: bool,
        expected_hits: int | None = 0,
        collect_artifacts: bool = False,
        rustflags: str | None = None,
    ) -> BuildResult: ...

    def build(
        self,
        name: str,
        *,
        cached: bool = True,
        expected_hits: int | None = 0,
        collect_artifacts: bool = False,
        rustflags: str | None = None,
    ) -> BuildResult | CachedBuildResult:
        fixture = self.fixture
        target_root = fixture.work / "target"
        if target_root.exists():
            shutil.rmtree(target_root)

        settings = self.compiler_settings(rustflags)
        environment = fixture.session.environment(settings)
        if cached:
            environment = fixture.start_cache(name, overrides=settings)
            environment["RUSTC_WRAPPER"] = fixture.session.binary
        if fixture.proxy:
            fixture.proxy.phase = name
        build_command = fixture.session.command(
            ["cargo", "build", "--locked", "--offline", "-j", str(BUILD_JOBS), "--bin", "rg"],
            name,
            environment=environment,
        )

        build_artifacts: BuildArtifacts = {"binary_sha256": self.verify_binary(name)}
        if collect_artifacts:
            build_artifacts["artifact_manifest"] = artifact_manifest(target_root)
        client_cpu_seconds = build_command["command_children_cpu_seconds"]
        for label in ("sccache", "fixture_proxy"):
            process_window_usage = build_command["processes"].get(label)
            if process_window_usage is not None and "window_cpu_seconds" in process_window_usage:
                client_cpu_seconds += process_window_usage["window_cpu_seconds"]
                if label == "sccache":
                    client_cpu_seconds += process_window_usage["window_reaped_children_cpu_seconds"]
        result: BuildResult = {
            **build_command,
            **build_artifacts,
            "build_jobs": BUILD_JOBS,
            "target_state": "fresh",
            "page_cache": "uncontrolled, not flushed",
            "client_cpu_cores_used": client_cpu_seconds / build_command["seconds"],
        }
        conformance_failed = False
        if cached:
            result["stats"] = fixture.session.stats(name, environment, successful_compilation=True)
            fixture.session.stop(name)
            cache_counters = result["stats"]["stats"]
            cache_hit_count = sum(cache_counters["cache_hits"]["counts"].values())
            conformance_failed = expected_hits is not None and (
                cache_counters["cache_write_errors"] != 0 or cache_hit_count != expected_hits
            )

        # Failed conformance needs its observed counters just as much as a successful build.
        fixture.save_result(name, result)
        if conformance_failed:
            raise RuntimeError(f"{name}: client conformance failed, inspect stats and HTTP trace")
        return result
