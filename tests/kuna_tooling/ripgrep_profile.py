"""Prepare the replaceable ripgrep source/client profile before offline execution.

Preparation owns checkout identity, tool pins and fixture paths. It reports phases
through the run's observer but does not select suites or decide their acceptance.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


class PreparationPhase(Protocol):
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


def prepare(root: Path, artifacts: Path, phase: PreparationPhase) -> PreparedRipgrep:
    source_root = root / ".build/client-fixture"
    if source_root.exists():
        raise RuntimeError("client fixture already exists, use a fresh owned checkout")
    environment = {"RUSTUP_TOOLCHAIN": "1.98.0", "CARGO_BUILD_JOBS": "4"}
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
