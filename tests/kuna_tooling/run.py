"""Assemble one Linux run. Own preparation, suite isolation and final verification.

Scenarios keep their ordered workloads and process cleanup. Provisioning scripts
only prepare tools. There is no cached pass or implicit suite selection.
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

from kuna_tooling.client.ripgrep_profile import prepare as prepare_ripgrep
from kuna_tooling.evidence_files import RETAINED_BINARY_BYTES_MAX, EvidenceFiles
from kuna_tooling.source import source_manifest
from kuna_tooling.terminal import event

Suite = Literal["client", "transport", "protected", "capacity"]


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
    suite: Suite | None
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
    def __init__(self, root: Path, artifacts: Path, suite: Suite | None) -> None:
        self.root = root
        self.artifacts = artifacts
        self.summary: RunSummary = {
            "schema_version": 5,
            "suite": suite,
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

        started_at_seconds = time.monotonic()
        try:
            yield
            record["status"] = "passed"
        finally:
            if record["status"] == "running":
                record["status"] = "failed"
                self.summary["status"] = "failed"

            record["elapsed_seconds"] = round(time.monotonic() - started_at_seconds, 3)
            self.save()
            event(sys.stdout, record["status"], name, f"{record['elapsed_seconds']:.3f}s")

    def phase(
        self,
        name: str,
        command: list[str],
        *,
        cwd: Path | None = None,
        output: str | None = None,
        evidence: Path | None = None,
        environment: dict[str, str] | None = None,
    ) -> None:
        phase_record: PhaseRecord = {"name": name, "log": f"{name}.log", "status": "running"}
        self.summary["phases"].append(phase_record)
        event(sys.stdout, "running", name, phase_record["log"])

        # Close command output files before recording the phase outcome.
        with self.observe(name, phase_record), ExitStack() as opened_files:
            command_environment = {**self.environment, **(environment or {})}
            if evidence is not None:
                evidence.mkdir(parents=True, exist_ok=True)
                command_environment["KUNA_ARTIFACT_DIR"] = str(evidence)

            log_path = self.artifacts / phase_record["log"]
            phase_log = opened_files.enter_context(log_path.open("wb"))
            stdout_capture = phase_log
            if output is not None:
                phase_record["output"] = output
                stdout_path = self.artifacts / output
                stdout_capture = opened_files.enter_context(stdout_path.open("wb"))

            subprocess.run(
                command,
                cwd=cwd or self.root,
                env=command_environment,
                stdout=stdout_capture,
                stderr=phase_log,
                check=True,
            )

    def identify_source(self) -> None:
        manifest = source_manifest(self.root)
        (self.artifacts / "source-sha256.txt").write_text(manifest)
        self.summary["source_manifest_sha256"] = hashlib.sha256(manifest.encode()).hexdigest()
        self.save()

    def prepare(self) -> None:
        self.identify_source()
        self.phase("setup", ["cargo", "xtask", "setup"])
        self.phase("ci", ["cargo", "xtask", "ci"])
        self.phase("native", ["cargo", "xtask", "native"])

        built_binary_path = Path((self.root / ".build/binary-path").read_text().strip())
        if not built_binary_path.is_absolute():
            built_binary_path = self.root / built_binary_path

        retained_binary_path = self.artifacts / "kuna"
        shutil.copyfile(built_binary_path, retained_binary_path)
        retained_binary_path.chmod(built_binary_path.stat().st_mode & 0o777)

        retained_files = EvidenceFiles(self.artifacts)
        binary_sha256 = retained_files.sha256("kuna", RETAINED_BINARY_BYTES_MAX)
        (self.artifacts / "binary-sha256.txt").write_text(f"{binary_sha256}  kuna\n")
        self.summary["binary_sha256"] = binary_sha256
        self.save()
        self.environment["KUNA_BINARY"] = str(retained_binary_path)

        for phase_name in ("replay", "replay-again"):
            self.phase(
                phase_name,
                [str(retained_binary_path), "explore", "--seed", "7", "--events", "1000"],
                output=f"{phase_name}.json",
            )
        if retained_files.read("replay.json") != retained_files.read("replay-again.json"):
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

    def verify(self) -> None:
        # Import here so the evidence reader never depends on the coordinator.
        from kuna_tooling.verify_evidence import verify_assembled_data

        verification_record: ObservationRecord = {"status": "running"}
        self.summary["verification"] = verification_record

        event(sys.stdout, "running", "verify")
        with self.observe("verify", verification_record):
            verify_assembled_data(self.artifacts, self.root, self.summary)

    def execute(self) -> None:
        self.prepare()

        suite = self.summary["suite"]
        if suite in ("transport", "protected", "capacity"):
            self.phase(
                "protected-transport",
                [sys.executable, str(self.root / "tests/test_protected_access.py"), "-v"],
                environment={"KUNA_ACCESS_RESULTS": str(self.artifacts / "protected/transport")},
            )

        if suite in ("client", "protected"):
            profile = prepare_ripgrep(self.root, self.artifacts, self.phase)
            if suite == "client":
                self.phase(
                    "client-journey",
                    [sys.executable, "-m", "kuna_tooling.client"],
                    cwd=profile.source_root,
                    evidence=self.artifacts / "client",
                    environment=profile.environment,
                )
            else:
                self.phase(
                    "protected-client",
                    [
                        sys.executable,
                        "-m",
                        "kuna_tooling.protected_client",
                        "--output",
                        str(self.artifacts / "protected/client"),
                    ],
                    cwd=profile.source_root,
                    environment=profile.environment,
                )
        elif suite == "capacity":
            self.phase(
                "capacity",
                [sys.executable, "-m", "kuna_tooling.benchmark.capacity"],
                evidence=self.artifacts / "capacity",
            )

        self.verify()
        self.summary["status"] = "passed"
        self.save()
