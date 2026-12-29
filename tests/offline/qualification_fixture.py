"""Independent inputs for the runner and retained-file checker. No Linux tools required."""

import hashlib
import json
from pathlib import Path

from kuna_tooling.run import Suite

COMMON = ("setup", "ci", "native", "replay", "replay-again", "versions")
_PREPARE = ("client-clone", "client-identity", "client-prepare")
PHASES: dict[Suite | None, tuple[str, ...]] = {
    None: COMMON,
    "client": (*COMMON, *_PREPARE, "client-journey"),
    "transport": (*COMMON, "protected-transport"),
    "protected": (*COMMON, "protected-transport", *_PREPARE, "protected-client"),
    "capacity": (*COMMON, "protected-transport", "capacity"),
}
WORKLOAD_FILES: dict[Suite, tuple[str, str, str]] = {
    "client": (
        "client/client-identity.json",
        "client/client-completed.json",
        "client/results.json",
    ),
    "protected": (
        "protected/client/identity.json",
        "protected/client/completed.json",
        "protected/client/results.json",
    ),
    "capacity": (
        "capacity/capacity-identity.json",
        "capacity/capacity-completed.json",
        "capacity/capacity-0-byte.json",
    ),
}

# Bookmark order compares components (main/extra.rs before main.rs), not whole paths.
_REPLAY = (
    ".cargo/config.toml",
    "Cargo.lock",
    "Cargo.toml",
    "clippy.toml",
    "crates/kuna-server/Cargo.toml",
    "crates/kuna-server/src/main/extra.rs",
    "crates/kuna-server/src/main.rs",
    "dprint.json",
    "ruff.toml",
    "rust-toolchain.toml",
    "rustfmt.toml",
)
_INPUTS = (
    *_REPLAY,
    "pytest.ini",
    ".cargo/mutants.toml",
    ".coveragerc",
    "pyrightconfig.json",
    "config/kuna.service",
    "config/protected.nginx.conf",
    "config/verifier.conf",
    "xtask/Cargo.toml",
    "xtask/src/main.rs",
    "xtask/src/package/README.md.in",
    "README.md",
    "STYLE.md",
    "docs/configuration.md",
    "docs/testing/evidence.md",
    "tests/fixture.py",
    "tests/kuna_tooling/client/journey.py",
    "tests/kuna_tooling/capacity/trial.py",
    "tests/kuna_tooling/verify_evidence.py",
    "tests/offline/test_qualification_evidence.py",
    ".github/workflows/check.yml",
    ".github/actions/replay/action.yml",
)
BINARY = b"tested executable"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def contents(name: str) -> bytes:
    return f"fixture: {name}\n".encode()


def make_source(root: Path) -> bytes:
    for name in _INPUTS:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents(name))
    return manifest(root)


def manifest(root: Path) -> bytes:
    return "".join(f"{sha256((root / p).read_bytes())}  {p}\n" for p in sorted(_INPUTS)).encode()


def replay() -> dict[str, object]:
    inputs = b"".join(name.encode() + b"\0" + contents(name) + b"\0" for name in _REPLAY)
    return {
        "status": "passed",
        "bookmark": {
            "schema_version": 2,
            "source_sha256": sha256(inputs),
            "compiler_version": "rustc 1.98.0",
            "target": "x86_64-unknown-linux-gnu",
            "seed": 7,
            "event_prefix": 1000,
            "debug_stage": "complete",
        },
    }


def identity(source_digest: str, profile: dict[str, object]) -> dict[str, object]:
    return {
        "binary_sha256": sha256(BINARY),
        "source_manifest_sha256": source_digest,
        "configuration": profile,
        "configuration_sha256": sha256(json.dumps(profile, sort_keys=True).encode()),
    }
