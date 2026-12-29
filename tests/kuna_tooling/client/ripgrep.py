"""Prepare the pinned ripgrep checkout, then build offline in a fresh target per build.

Preparation reports phases to the runner. `cached` selects sccache, not a cache hit.
The executable's literal search result is checked here. Client evidence compares all output bytes
with uncached references and independently specifies artifact counts, builds and cache outcomes.
"""

import hashlib
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from kuna_tooling.client.command import CommandResult
from kuna_tooling.client.fixture import ClientFixture

BUILD_JOBS = 4


class _PreparationPhase(Protocol):
    def __call__(
        self,
        name: str,
        command: list[str],
        *,
        cwd: Path | None = None,
        evidence: Path | None = None,
        environment: dict[str, str] | None = None,
    ) -> None: ...


@dataclass(frozen=True)
class PreparedRipgrep:
    source_root: Path
    environment: dict[str, str]


def prepare_ripgrep(root: Path, artifacts: Path, phase: _PreparationPhase) -> PreparedRipgrep:
    source_root = root / ".build/client-fixture"
    if source_root.exists():
        raise RuntimeError("client fixture already exists, use a fresh owned checkout")
    environment = {"RUSTUP_TOOLCHAIN": "1.98.0", "CARGO_BUILD_JOBS": str(BUILD_JOBS)}
    phase(
        "client-clone",
        [
            "git",
            "clone",
            "--quiet",
            "--depth",
            "1",
            "--branch",
            "15.2.0",
            "https://github.com/BurntSushi/ripgrep.git",
            str(source_root),
        ],
    )
    phase(
        "client-identity",
        [
            "sh",
            "-ec",
            'test "$(git rev-parse HEAD)" = e89fff89ac9af12e8d4ce9d5fd07beb408ca730f; '
            'printf "%s  Cargo.lock\\n" '
            "7a7d39cda8a03930e578f1dbb724e055771901842eca239e03b01e19da946a64 | sha256sum --check",
        ],
        cwd=source_root,
    )
    phase(
        "client-prepare",
        ["bash", str(root / "tests/setup-client.sh")],
        cwd=source_root,
        evidence=artifacts,
        environment=environment,
    )
    return PreparedRipgrep(
        source_root,
        {
            **environment,
            "SCCACHE_BINARY": str(
                source_root
                / ".cache-client-tools/sccache-v0.18.0-x86_64-unknown-linux-musl/sccache"
            ),
        },
    )


class _BuildResult(CommandResult, total=False):
    binary_sha256: str
    artifact_manifest: dict[str, str]
    wrapper: str
    username: str | None
    read_only: bool
    rustflags: str | None
    stats: dict[str, object]


def artifact_manifest(target: Path) -> dict[str, str]:
    """Hash the rlib, metadata and dep-info outputs eligible for Rust cache restoration."""
    artifacts: dict[str, str] = {}
    for path in (target / "debug/deps").iterdir():
        if path.suffix in {".rlib", ".rmeta", ".d"}:
            data = path.read_bytes()
            if not data:
                raise RuntimeError(f"empty compiler output: {path.name}")
            artifacts[str(path.relative_to(target))] = hashlib.sha256(data).hexdigest()
    return artifacts


class RipgrepWorkload:
    def __init__(self, fixture: ClientFixture) -> None:
        self.fixture = fixture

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

    def build(self, name: str, *, cached: bool = True, rustflags: str | None = None) -> None:
        fixture = self.fixture
        target_root = fixture.work / "target"
        if target_root.exists():
            shutil.rmtree(target_root)

        settings = {
            "CARGO_TARGET_DIR": str(target_root),
            "CARGO_BUILD_BUILD_DIR": str(target_root),
            "CARGO_INCREMENTAL": "0",
        }
        if rustflags is not None:
            settings["RUSTFLAGS"] = rustflags
        if cached:
            environment = fixture.session.start(name, fixture.cache_endpoint, overrides=settings)
            environment["RUSTC_WRAPPER"] = fixture.session.binary
        else:
            environment = fixture.session.environment(settings)
        if (
            environment.get("RUSTUP_TOOLCHAIN") != "1.98.0"
            or environment.get("CARGO_INCREMENTAL") != "0"
            or environment.get("RUSTC_WORKSPACE_WRAPPER")
            or "CARGO_ENCODED_RUSTFLAGS" in environment
        ):
            raise RuntimeError("unexpected compiler environment")

        command_result = fixture.commands.run(
            ["cargo", "build", "--locked", "--offline", "-j", str(BUILD_JOBS), "--bin", "rg"],
            name,
            environment=environment,
        )

        result: _BuildResult = {
            **command_result,
            "binary_sha256": self.verify_binary(name),
            "artifact_manifest": artifact_manifest(target_root),
            "wrapper": environment["RUSTC_WRAPPER"],
            "username": environment.get("SCCACHE_WEBDAV_USERNAME"),
            "read_only": environment.get("SCCACHE_WEBDAV_RW_MODE") == "READ_ONLY",
            "rustflags": environment.get("RUSTFLAGS"),
        }
        if cached:
            result["stats"] = fixture.session.stats(name, environment)
            fixture.session.stop(name)

        # Retain failed conformance observations too. The live observer, not this
        # workload, decides whether these statistics and artifacts are acceptable.
        fixture.save_result(name, result)
