"""Test evidence verification with independent saved files, without Linux lanes or clients."""

import hashlib
import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path

from kuna_tooling.evidence_json import (
    object_record,
)
from kuna_tooling.evidence_json import (
    records as object_records,
)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class EvidenceFixture(unittest.TestCase):
    def setUp(self) -> None:
        cleanup = ExitStack()
        self.addCleanup(cleanup.close)
        self.directory = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        self.source = self.directory / "source"
        self.run_root = self.directory / "artifacts"
        self.run_root.mkdir()
        self.artifacts = self.run_root

        self.inputs = {
            path: (path + " contents\n").encode()
            for path in [
                "Cargo.toml",
                "Cargo.lock",
                "rust-toolchain.toml",
                "rustfmt.toml",
                "rustfmt-nightly.toml",
                "dprint.json",
                "ruff.toml",
                ".cargo/config.toml",
                ".cargo/mutants.toml",
                ".coveragerc",
                "xtask/Cargo.toml",
                "xtask/dprint-exec.json",
                "crates/kuna-server/Cargo.toml",
                "crates/kuna-server/src/main.rs",
                "crates/kuna-server/src/main/extra.rs",
                "tests/fixture.py",
            ]
        }
        self.inputs["pyrightconfig.json"] = b'{"typeCheckingMode":"strict"}\n'

        for relative_path, source_bytes in self.inputs.items():
            path = self.source / relative_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(source_bytes)

        manifest_bytes = "".join(
            f"{sha256(source_bytes)}  {relative_path}\n"
            for relative_path, source_bytes in sorted(self.inputs.items())
        ).encode()
        self.source_sha256 = sha256(manifest_bytes)
        replay_hasher = hashlib.sha256()

        # Use the bookmark's path order, including a file and directory with the same name prefix.
        for relative_path in [
            ".cargo/config.toml",
            "Cargo.lock",
            "Cargo.toml",
            "crates/kuna-server/Cargo.toml",
            "crates/kuna-server/src/main/extra.rs",
            "crates/kuna-server/src/main.rs",
            "dprint.json",
            "ruff.toml",
            "rust-toolchain.toml",
            "rustfmt-nightly.toml",
            "rustfmt.toml",
        ]:
            replay_hasher.update(
                relative_path.encode() + b"\0" + self.inputs[relative_path] + b"\0"
            )

        self.binary_sha256 = sha256(b"retained executable")
        self.write("source-sha256.txt", manifest_bytes)
        self.write("kuna", b"retained executable")
        self.write("binary-sha256.txt", f"{self.binary_sha256}  kuna\n".encode())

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

    def write(self, name: str, data: bytes) -> None:
        path = self.artifacts / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def json(self, name: str, value: object) -> None:
        self.write(name, json.dumps(value).encode())

    def write_replays(self, capture: object) -> None:
        for name in ("replay.json", "replay-again.json"):
            self.json(name, capture)

    def read_json(self, name: str) -> object:
        return json.loads((self.artifacts / name).read_bytes())

    def read_record(self, name: str) -> dict[str, object]:
        return object_record(self.read_json(name))

    def read_records(self, name: str) -> list[dict[str, object]]:
        return object_records(self.read_json(name))

    def identity(self, name: str, configuration: dict[str, object]) -> None:
        self.json(
            name,
            {
                "binary_sha256": self.binary_sha256,
                "source_manifest_sha256": self.source_sha256,
                "configuration": configuration,
                "configuration_sha256": sha256(json.dumps(configuration, sort_keys=True).encode()),
            },
        )
