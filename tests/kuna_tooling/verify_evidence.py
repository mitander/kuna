#!/usr/bin/env python3
"""Compose saved Linux acceptance checks. Queue success needs separate confirmation."""

import argparse
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Literal, TypedDict

sys.dont_write_bytecode = True
from kuna_tooling.benchmark_evidence import verify_benchmark  # noqa: E402
from kuna_tooling.client_evidence import verify_direct, verify_trace  # noqa: E402
from kuna_tooling.evidence_files import EvidenceFiles  # noqa: E402
from kuna_tooling.evidence_identity import (  # noqa: E402
    CommonReport,
    measurement,
    verify_run_files,
)
from kuna_tooling.evidence_json import array, digest, object_record, require, text  # noqa: E402
from kuna_tooling.history_evidence import verify_history  # noqa: E402
from kuna_tooling.reuse_evidence import verify_reuse  # noqa: E402
from kuna_tooling.source import ROOT  # noqa: E402


class SuiteReport(TypedDict):
    """Independent suite observations; consistency is not proof of queue success."""

    evidence: Literal["consistent"]
    lane: str
    benchmark_windows: int
    history_steps: int
    reuse_workers: int
    queue_outcome: Literal["not_verified"]


class AssembledReport(CommonReport):
    """Ordered selected-suite observations and shared retained identities."""

    evidence: Literal["consistent"]
    suites: dict[str, SuiteReport]
    queue_outcome: Literal["not_verified"]


def verify_suite(
    files: EvidenceFiles, lane: str, binary_sha256: str, source_sha256: str
) -> SuiteReport:
    if lane in ("client", "history"):
        verify_trace(files, binary_sha256, source_sha256)
        if lane == "client":
            verify_direct(files, binary_sha256, source_sha256, repetitions=3)
    benchmark_window_count = 0
    if lane == "bench":
        benchmark_window_count = verify_benchmark(
            files, measurement(files, "benchmark-identity.json", binary_sha256, source_sha256)
        )
    history_step_count = 0
    if lane == "history":
        history_step_count = verify_history(
            files, measurement(files, "history/history-identity.json", binary_sha256, source_sha256)
        )
    reuse_worker_count = 0
    if lane == "reuse":
        reuse_worker_count = verify_reuse(
            files, measurement(files, "reuse/identity.json", binary_sha256, source_sha256)
        )
    return SuiteReport(
        evidence="consistent",
        lane=lane,
        benchmark_windows=benchmark_window_count,
        history_steps=history_step_count,
        reuse_workers=reuse_worker_count,
        queue_outcome="not_verified",
    )


def verify_labels(summary: Mapping[str, object], run_id: str | None, source_id: str | None) -> None:
    if run_id is not None:
        require(summary["run_id"] == run_id, "caller run label differs")
    if source_id is not None:
        require(summary["source_id"] == source_id, "caller source label differs")


def verify_assembled_data(
    artifacts: Path, source_root: Path, summary: Mapping[str, object]
) -> AssembledReport:
    """Check workload observations, also used before the runner marks success.

    This does not establish runner completion. The public verifier additionally
    requires a passed summary and completed verification. Expectations below are
    specified independently of the coordinator's dispatch.
    """
    require(summary.get("schema_version") == 3, "unsupported run schema")
    selected_suites = array(summary["suites"])
    require(len(selected_suites) <= 2, "invalid suite inventory")
    suite_names = [text(suite) for suite in selected_suites]
    require(len(set(suite_names)) == len(suite_names), "duplicate suite selection")
    suite_phases = {
        "client": ["client-trace", "client-direct"],
        "reuse": ["reuse-workers"] + ([] if "client" in suite_names else ["reuse-direct"]),
        "history": ["history-trace", "history-sweep"],
        "bench": ["benchmark"],
    }
    require(all(suite in suite_phases for suite in suite_names), "unknown suite")
    require(
        len(suite_names) <= 1 or set(suite_names) == {"client", "reuse"},
        "unsupported suite combination",
    )
    expected_phases = ["bootstrap", "setup", "ci", "native", "replay", "replay-again", "versions"]
    if any(suite != "bench" for suite in suite_names):
        expected_phases += ["client-clone", "client-identity", "client-prepare"]
    for suite in suite_names:
        expected_phases += suite_phases[suite]
    files = EvidenceFiles(artifacts)
    common_report = verify_run_files(files, source_root, summary, expected_phases)
    suite_observations: dict[str, SuiteReport] = {}
    for suite in suite_names:
        suite_files = EvidenceFiles(artifacts / suite)
        suite_observations[suite] = verify_suite(
            suite_files,
            suite,
            common_report["binary_sha256"],
            digest(summary["source_manifest_sha256"]),
        )
        if suite == "reuse" and "client" not in suite_names:
            verify_direct(
                suite_files,
                common_report["binary_sha256"],
                digest(summary["source_manifest_sha256"]),
                repetitions=1,
            )
    return AssembledReport(
        evidence="consistent",
        suites=suite_observations,
        **common_report,
        queue_outcome="not_verified",
    )


def verify_assembled(
    artifacts: Path,
    source_root: Path,
    expected: list[str],
    run_id: str | None = None,
    source_id: str | None = None,
) -> AssembledReport:
    summary = EvidenceFiles(artifacts).json("summary.json")
    require(
        summary.get("schema_version") == 3,
        "unsupported run schema; verify historical evidence with its matching source revision",
    )
    require(summary["status"] == "passed", "run did not complete")
    require(summary["suites"] == expected, "selected suites differ from expectation")
    require(
        object_record(summary["verification"])["status"] == "passed",
        "verification did not complete",
    )
    verify_labels(summary, run_id, source_id)
    return verify_assembled_data(artifacts, source_root, summary)


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifacts", type=Path)
    parser.add_argument(
        "--expect",
        nargs="*",
        required=True,
        help="exact ordered suite selection (empty for common checks)",
    )
    parser.add_argument("--source-root", type=Path, default=ROOT)
    parser.add_argument("--run-id")
    parser.add_argument("--source-id")
    args = parser.parse_args(arguments)
    try:
        report = verify_assembled(
            args.artifacts, args.source_root, args.expect, args.run_id, args.source_id
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
        print(f"Inconsistent or incomplete evidence: {str(error)!r}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
