"""Build the pinned parallel workload and observe its complete compiler outputs.

Every build has a fresh target directory. `cached` selects sccache, not a cache hit.
The executable's literal search result is checked here. Client evidence compares all output bytes
with uncached references and independently specifies artifact counts, builds and cache outcomes.
"""

import hashlib
import shutil
import subprocess
from pathlib import Path
from typing import Literal, overload

from kuna_tooling.client_fixture import ClientFixture
from kuna_tooling.client_records import BuildResult, CachedBuildResult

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
        self, name: str, *, cached: Literal[True] = True, rustflags: str | None = None
    ) -> CachedBuildResult: ...

    @overload
    def build(
        self, name: str, *, cached: Literal[False], rustflags: str | None = None
    ) -> BuildResult: ...

    def build(
        self, name: str, *, cached: bool = True, rustflags: str | None = None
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

        command_result = fixture.session.command(
            ["cargo", "build", "--locked", "--offline", "-j", str(BUILD_JOBS), "--bin", "rg"],
            name,
            environment=environment,
        )

        result: BuildResult = {
            **command_result,
            "binary_sha256": self.verify_binary(name),
            "artifact_manifest": artifact_manifest(target_root),
            "build_jobs": BUILD_JOBS,
            "target_state": "fresh",
            "page_cache": "uncontrolled, not flushed",
        }
        if cached:
            result["stats"] = fixture.session.stats(name, environment, successful_compilation=True)
            fixture.session.stop(name)

        # Retain failed conformance observations too. The live observer, not this
        # workload, decides whether these statistics and artifacts are acceptable.
        fixture.save_result(name, result)
        return result
