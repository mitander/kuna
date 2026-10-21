"""Assemble one Linux run. Own preparation, suite isolation and final verification.

Scenarios keep their ordered workloads and process cleanup. Provisioning scripts
only prepare tools. There is no cached pass or implicit experiment selection.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Literal, TypedDict

from kuna_tooling.source import source_paths


class ObservationStatus(TypedDict):
    status: Literal["running", "passed", "failed"]


class ObservationRecord(ObservationStatus, total=False):
    elapsed_seconds: float


class PhaseIdentity(ObservationRecord):
    name: str
    log: str


class PhaseRecord(PhaseIdentity, total=False):
    output: str


class RunIdentity(TypedDict):
    schema_version: int
    suites: list[str]
    status: Literal["running", "passed", "failed"]
    run_id: str | None
    source_id: str | None
    phases: list[PhaseRecord]


class RunSummary(RunIdentity, total=False):
    source_manifest_sha256: str
    binary_sha256: str
    verification: ObservationRecord
    error: str
    elapsed_seconds: float


class QualificationRun:
    def __init__(self, root: Path, artifacts: Path, suites: list[str]) -> None:
        self.root = root
        self.artifacts = artifacts
        self.summary: RunSummary = {
            "schema_version": 2,
            "suites": suites,
            "status": "running",
            "run_id": os.environ.get("KUNA_RUN_ID"),
            "source_id": os.environ.get("KUNA_SOURCE_ID"),
            "phases": [],
        }

        self.environment = dict(os.environ)
        self.environment.update(
            PYTHONDONTWRITEBYTECODE="1",
            CARGO_TERM_COLOR="never",
            KUNA_SOURCE_MANIFEST=str(artifacts / "source-sha256.txt"),
            PYTHONPATH=str(root / "tests"),
        )

    def save(self) -> None:
        pending_summary_path = self.artifacts / "summary.pending"
        pending_summary_path.write_text(json.dumps(self.summary, indent=2) + "\n")
        pending_summary_path.replace(self.artifacts / "summary.json")

    @contextmanager
    def observe(self, name: str, record: ObservationRecord) -> Generator[None, None, None]:
        record["status"] = "running"
        self.save()

        phase_started_at_seconds = time.monotonic()
        try:
            yield
            record["status"] = "passed"
        finally:
            if record["status"] == "running":
                record["status"] = "failed"
                self.summary["status"] = "failed"

            record["elapsed_seconds"] = round(time.monotonic() - phase_started_at_seconds, 3)
            self.save()
            print(f"{name}: {record['status']} ({record['elapsed_seconds']}s)", flush=True)

    def phase(
        self,
        name: str,
        command: list[str],
        *,
        cwd: Path | None = None,
        output: str | None = None,
        evidence: Path | None = None,
        client: bool = False,
    ) -> None:
        phase_record: PhaseRecord = {"name": name, "log": f"{name}.log", "status": "running"}
        self.summary["phases"].append(phase_record)
        print(f"+ {name}: {' '.join(command)}. Log: {phase_record['log']}", flush=True)

        with self.observe(name, phase_record), ExitStack() as opened_files:
            environment = dict(self.environment)
            if evidence is not None:
                evidence.mkdir(parents=True, exist_ok=True)
                environment["KUNA_ARTIFACT_DIR"] = str(evidence)
            if client:
                environment.update(RUSTUP_TOOLCHAIN="1.98.0", CARGO_BUILD_JOBS="4")

            phase_log = opened_files.enter_context(
                (self.artifacts / phase_record["log"]).open("wb")
            )
            stdout_capture = phase_log
            if output is not None:
                phase_record["output"] = output
                stdout_capture = opened_files.enter_context((self.artifacts / output).open("wb"))

            subprocess.run(
                command,
                cwd=cwd or self.root,
                env=environment,
                stdout=stdout_capture,
                stderr=phase_log,
                check=True,
            )

    def identify_source(self) -> None:
        manifest = "".join(
            f"{hashlib.sha256((self.root / path).read_bytes()).hexdigest()}  {path}\n"
            for path in source_paths(self.root)
        )
        (self.artifacts / "source-sha256.txt").write_text(manifest)
        self.summary["source_manifest_sha256"] = hashlib.sha256(manifest.encode()).hexdigest()
        self.save()

    def prepare(self) -> Path:
        self.identify_source()
        self.phase("bootstrap", ["cargo", "fetch", "--locked"])
        self.phase("setup", ["cargo", "xtask", "setup"])
        self.phase("ci", ["cargo", "xtask", "ci"])
        self.phase("native", ["cargo", "xtask", "native"])

        built_binary_path = Path((self.root / ".build/binary-path").read_text().strip())
        if not built_binary_path.is_absolute():
            built_binary_path = self.root / built_binary_path

        retained_binary_path = self.artifacts / "kuna"
        shutil.copyfile(built_binary_path, retained_binary_path)
        retained_binary_path.chmod(built_binary_path.stat().st_mode & 0o777)

        binary_sha256 = hashlib.sha256(retained_binary_path.read_bytes()).hexdigest()
        (self.artifacts / "binary-sha256.txt").write_text(f"{binary_sha256}  kuna\n")
        self.summary["binary_sha256"] = binary_sha256
        self.save()
        self.environment["KUNA_BINARY"] = str(retained_binary_path)

        self.phase(
            "replay",
            [str(retained_binary_path), "explore", "--seed", "7", "--events", "1000"],
            output="replay.json",
        )
        self.phase(
            "replay-again",
            [str(retained_binary_path), "explore", "--seed", "7", "--events", "1000"],
            output="replay-again.json",
        )
        if (self.artifacts / "replay.json").read_bytes() != (
            self.artifacts / "replay-again.json"
        ).read_bytes():
            raise RuntimeError("exact-binary replay differs")

        self.phase(
            "versions",
            [
                "sh",
                "-ec",
                "rustc -vV; cargo -vV; python3 --version; uname -srvmo; getconf _NPROCESSORS_ONLN",
            ],
        )
        shutil.copyfile(self.artifacts / "versions.log", self.artifacts / "versions.txt")

        client_fixture_root = self.root / ".build/client-fixture"
        if any(suite != "bench" for suite in self.summary["suites"]):
            if client_fixture_root.exists():
                raise RuntimeError("client fixture already exists, use a fresh owned checkout")
            self.phase(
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
                    str(client_fixture_root),
                ],
            )
            self.phase(
                "client-identity",
                [
                    "sh",
                    "-ec",
                    'test "$(git rev-parse HEAD)" = e89fff89ac9af12e8d4ce9d5fd07beb408ca730f; printf "%s  Cargo.lock\\n" 7a7d39cda8a03930e578f1dbb724e055771901842eca239e03b01e19da946a64 | sha256sum --check',
                ],
                cwd=client_fixture_root,
            )
            self.phase(
                "client-prepare",
                ["bash", str(self.root / "tests/setup-client.sh")],
                cwd=client_fixture_root,
                evidence=self.artifacts,
                client=True,
            )
            self.environment["SCCACHE_BINARY"] = str(
                client_fixture_root
                / ".cache-client-tools/sccache-v0.18.0-x86_64-unknown-linux-musl/sccache"
            )
        return client_fixture_root

    def suite(self, name: str, fixture: Path) -> None:
        suite_evidence_root = self.artifacts / name
        fixture_scripts_root = self.root / "tests"

        if name in ("client", "history"):
            self.phase(
                f"{name}-trace",
                [sys.executable, "-m", "kuna_tooling.client", "--mode", "trace"],
                cwd=fixture,
                evidence=suite_evidence_root,
                client=True,
            )

        if name in ("client", "reuse"):
            if name == "reuse":
                self.phase(
                    "reuse-workers",
                    [sys.executable, "-m", "kuna_tooling.client_reuse"],
                    cwd=fixture,
                    evidence=suite_evidence_root,
                    client=True,
                )
            self.phase(
                f"{name}-direct",
                [
                    sys.executable,
                    "-m",
                    "kuna_tooling.client",
                    "--mode",
                    "direct",
                    "--repetitions",
                    "3" if name == "client" else "1",
                ],
                cwd=fixture,
                evidence=suite_evidence_root / "direct",
                client=True,
            )
        elif name == "history":
            self.phase(
                "history-sweep",
                [sys.executable, "-m", "kuna_tooling.client_history", "--repetitions", "2"],
                cwd=fixture,
                evidence=suite_evidence_root / "history",
                client=True,
            )
        elif name == "bench":
            self.phase(
                "benchmark",
                [sys.executable, "-m", "kuna_tooling.benchmark"],
                evidence=suite_evidence_root,
            )
        elif name in ("comparison-baseline", "comparison-all"):
            self.phase(
                "comparison-prepare",
                ["bash", str(fixture_scripts_root / "setup-comparison.sh")],
                cwd=fixture,
                evidence=suite_evidence_root,
                client=True,
            )
            client_tools_root = fixture / ".cache-client-tools"
            self.environment.update(
                DUFS_BINARY=str(client_tools_root / "dufs"),
                REDIS_BINARY=str(client_tools_root / "redis-8.10.2/src/redis-server"),
                REDIS_CLI_BINARY=str(client_tools_root / "redis-8.10.2/src/redis-cli"),
            )

            self.phase(
                "comparison",
                [
                    sys.executable,
                    "-m",
                    "kuna_tooling.comparison",
                    "--phase",
                    name.removeprefix("comparison-"),
                ],
                cwd=fixture,
                evidence=suite_evidence_root / "comparison",
                client=True,
            )

    def verify(self) -> None:
        # Import here so the evidence reader never depends on the coordinator.
        from kuna_tooling.verify_evidence import verify_assembled_data

        record: ObservationRecord = {"status": "running"}
        self.summary["verification"] = record

        with self.observe("verify", record):
            result = verify_assembled_data(self.artifacts, self.root, self.summary)
            (self.artifacts / "verification.json").write_text(json.dumps(result, indent=2) + "\n")

    def execute(self) -> None:
        client_fixture_root = self.prepare()

        for suite_name in self.summary["suites"]:
            self.suite(suite_name, client_fixture_root)

        self.verify()
        self.summary["status"] = "passed"
        self.save()
