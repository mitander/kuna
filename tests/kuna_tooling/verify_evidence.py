"""Check a running qualification's observations independently of its producers.

This is part of execution, not a public saved-report certification interface.
The coordinator owns command outcomes and calls this before reporting success.
"""

from collections.abc import Mapping
from pathlib import Path

from kuna_tooling.evidence_files import EvidenceFiles
from kuna_tooling.evidence_identity import measurement, verify_run_files
from kuna_tooling.evidence_json import count, digest, require


def verify_assembled_data(
    artifacts: Path, source_root: Path, summary: Mapping[str, object]
) -> None:
    """Require independent observations for exactly the selected work before completion.

    Expectations are independent of coordinator dispatch and producer schemas.
    File readers remain bounded because subprocess observations are still inputs.
    """
    suite = summary["suite"]
    expected_phase_names = _expected_phase_names(suite)

    files = EvidenceFiles(artifacts)
    binary_sha256 = verify_run_files(files, source_root, summary, expected_phase_names)
    source_manifest_sha256 = digest(summary["source_manifest_sha256"])

    if suite == "client":
        # The live entry point owns client semantics. Bind identity and post-retirement
        # completion without reinterpreting diagnostic files.
        measurement(files, "client/client-identity.json", binary_sha256, source_manifest_sha256)
        files.completed("client/client-completed.json")
    elif suite == "protected":
        # This entry point calls ClientSuite directly and owns completion after both
        # writer/reader observation and retirement. It does not run the client CLI.
        measurement(files, "protected/client/identity.json", binary_sha256, source_manifest_sha256)
        files.completed("protected/client/completed.json")
    elif suite == "bench":
        configuration = measurement(
            files, "bench/benchmark-identity.json", binary_sha256, source_manifest_sha256
        )
        completion = files.completed("bench/benchmark-completed.json")
        require(
            count(completion["repetitions"]) == count(configuration["repetitions"]),
            "benchmark repetition count differs",
        )


def _expected_phase_names(suite: object) -> list[str]:
    phase_names = ["bootstrap", "setup", "ci", "native", "replay", "replay-again", "versions"]
    if suite in ("client", "protected"):
        phase_names += ["client-clone", "client-identity", "client-prepare"]
        phase_names += (
            ["client-journey"] if suite == "client" else ["protected-transport", "protected-client"]
        )
    elif suite == "bench":
        phase_names.append("benchmark")
    elif suite is not None:
        raise ValueError("unknown suite")
    return phase_names
