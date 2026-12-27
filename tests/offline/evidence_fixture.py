"""Test evidence verification with independent saved files, without Linux lanes or clients."""

import hashlib
import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path

from kuna_tooling.evidence_json import object_record
from kuna_tooling.run import Suite

# Test both dispatch and acceptance against the same independently specified phases.
COMMON_PHASES = ("setup", "ci", "native", "replay", "replay-again", "versions")
_PREPARE = ("client-clone", "client-identity", "client-prepare")
SUITE_PHASES: dict[Suite | None, tuple[str, ...]] = {
    None: (),
    "client": (*_PREPARE, "client-journey"),
    "capacity": ("protected-transport", "capacity"),
    "transport": ("protected-transport",),
    "protected": ("protected-transport", *_PREPARE, "protected-client"),
}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class EvidenceFixture(unittest.TestCase):
    def setUp(self) -> None:
        cleanup = ExitStack()
        self.addCleanup(cleanup.close)
        self.directory = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        self.source_root = self.directory / "source"
        self.artifacts = self.directory / "artifacts"
        self.artifacts.mkdir()

        self.inputs = {
            path: (path + " contents\n").encode()
            for path in [
                "Cargo.toml",
                "Cargo.lock",
                "rust-toolchain.toml",
                "rustfmt.toml",
                "clippy.toml",
                "dprint.json",
                "ruff.toml",
                "pytest.ini",
                ".cargo/config.toml",
                ".cargo/mutants.toml",
                ".coveragerc",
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
                "crates/kuna-server/Cargo.toml",
                "crates/kuna-server/src/main.rs",
                "crates/kuna-server/src/main/extra.rs",
                "tests/fixture.py",
                ".github/workflows/check.yml",
            ]
        }
        self.inputs["pyrightconfig.json"] = b'{"typeCheckingMode":"strict"}\n'

        for relative_path, source_bytes in self.inputs.items():
            path = self.source_root / relative_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(source_bytes)

        manifest_bytes = "".join(
            f"{sha256(source_bytes)}  {relative_path}\n"
            for relative_path, source_bytes in sorted(self.inputs.items())
        ).encode()
        self.source_manifest_sha256 = sha256(manifest_bytes)

        # List the bookmark order independently: a file and directory share a name prefix.
        replay_hasher = hashlib.sha256()
        for relative_path in [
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
        ]:
            replay_hasher.update(
                relative_path.encode() + b"\0" + self.inputs[relative_path] + b"\0"
            )

        self.binary_sha256 = sha256(b"retained executable")
        self.write_bytes("source-sha256.txt", manifest_bytes)
        self.write_bytes("kuna", b"retained executable")
        self.write_bytes("binary-sha256.txt", f"{self.binary_sha256}  kuna\n".encode())

        self.replay: dict[str, object] = {
            "status": "passed",
            "bookmark": {
                "schema_version": 2,
                "source_sha256": replay_hasher.hexdigest(),
                "compiler_version": "rustc 1.98.0 (88d9e12ae 2026-08-18)",
                "target": "x86_64-unknown-linux-gnu",
                "seed": 7,
                "event_prefix": 1000,
                "debug_stage": "complete",
            },
        }
        self.write_replays(self.replay)

    def write_bytes(self, relative_path: str, data: bytes) -> None:
        path = self.artifacts / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def write_json(self, relative_path: str, value: object) -> None:
        self.write_bytes(relative_path, json.dumps(value).encode())

    def write_replays(self, capture: object) -> None:
        for relative_path in ("replay.json", "replay-again.json"):
            self.write_json(relative_path, capture)

    def read_json(self, relative_path: str) -> object:
        return json.loads((self.artifacts / relative_path).read_bytes())

    def read_record(self, relative_path: str) -> dict[str, object]:
        return object_record(self.read_json(relative_path))

    def write_identity(self, relative_path: str, configuration: dict[str, object]) -> None:
        self.write_json(
            relative_path,
            {
                "binary_sha256": self.binary_sha256,
                "source_manifest_sha256": self.source_manifest_sha256,
                "configuration": configuration,
                "configuration_sha256": sha256(json.dumps(configuration, sort_keys=True).encode()),
            },
        )
