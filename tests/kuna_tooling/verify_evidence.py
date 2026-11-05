"""Check a running qualification's observations independently of its producers.

This is part of execution, not a public saved-report certification interface.
The coordinator owns command outcomes and calls this before reporting success.
"""

from collections.abc import Mapping
from pathlib import Path

from kuna_tooling.benchmark_evidence import verify_benchmark
from kuna_tooling.client_evidence import verify_direct, verify_trace
from kuna_tooling.evidence_files import EvidenceFiles
from kuna_tooling.evidence_identity import measurement, verify_run_files
from kuna_tooling.evidence_json import array, digest, require, text
from kuna_tooling.reuse_evidence import verify_reuse


def verify_assembled_data(
    artifacts: Path, source_root: Path, summary: Mapping[str, object]
) -> None:
    """Require independent observations for exactly the selected work before completion.

    Expectations are independent of coordinator dispatch and producer schemas.
    File readers remain bounded because subprocess observations are still inputs.
    """
    selected_suites = array(summary["suites"])
    require(len(selected_suites) <= 2, "invalid suite inventory")
    suite_names = [text(suite) for suite in selected_suites]
    require(len(set(suite_names)) == len(suite_names), "duplicate suite selection")
    suite_phases = {
        "client": ["client-trace", "client-direct"],
        "reuse": ["reuse-workers"] + ([] if "client" in suite_names else ["reuse-direct"]),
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

    binary_sha256 = verify_run_files(
        EvidenceFiles(artifacts), source_root, summary, expected_phases
    )
    source_sha256 = digest(summary["source_manifest_sha256"])
    for suite in suite_names:
        files = EvidenceFiles(artifacts / suite)
        if suite == "client":
            verify_trace(files, binary_sha256, source_sha256)
            verify_direct(files, binary_sha256, source_sha256, repetitions=3)
        elif suite == "reuse":
            verify_reuse(
                files, measurement(files, "reuse/identity.json", binary_sha256, source_sha256)
            )
            if "client" not in suite_names:
                verify_direct(files, binary_sha256, source_sha256, repetitions=1)
        elif suite == "bench":
            verify_benchmark(
                files, measurement(files, "benchmark-identity.json", binary_sha256, source_sha256)
            )
