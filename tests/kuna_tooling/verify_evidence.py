"""Check a running qualification's observations independently of its producers.

This is part of execution, not a public saved-report certification interface.
The coordinator owns command outcomes and calls this before reporting success.
"""

from collections.abc import Mapping
from pathlib import Path

from kuna_tooling.evidence_files import EvidenceFiles
from kuna_tooling.evidence_identity import measurement, verify_run_files
from kuna_tooling.evidence_json import array, count, digest, require, text


def verify_assembled_data(
    artifacts: Path, source_root: Path, summary: Mapping[str, object]
) -> None:
    """Require independent observations for exactly the selected work before completion.

    Expectations are independent of coordinator dispatch and producer schemas.
    File readers remain bounded because subprocess observations are still inputs.
    """
    selected_suites = array(summary["suites"])
    require(len(selected_suites) <= 1, "invalid suite inventory")
    suite_names = [text(suite) for suite in selected_suites]
    require(len(set(suite_names)) == len(suite_names), "duplicate suite selection")
    suite_phases = {
        "client": ["client-journey"],
        "bench": ["benchmark"],
        "protected": ["protected-transport", "protected-client"],
    }
    require(all(suite in suite_phases for suite in suite_names), "unknown suite")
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
            # Client semantics are checked live, including through protected and prepared
            # entry points. This outer boundary binds identity and post-retirement completion,
            # not a second interpretation of the client's diagnostic result files.
            measurement(files, "client-identity.json", binary_sha256, source_sha256)
            files.completed("client-completed.json")
        elif suite == "protected":
            # This entry point calls ClientSuite directly and owns completion after both
            # writer/reader observation and retirement. It does not run the client CLI.
            client = EvidenceFiles(artifacts / "protected/client")
            measurement(client, "identity.json", binary_sha256, source_sha256)
            client.completed("completed.json")
        elif suite == "bench":
            configuration = measurement(
                files, "benchmark-identity.json", binary_sha256, source_sha256
            )
            completion = files.completed("benchmark-completed.json")
            require(
                count(completion["repetitions"]) == count(configuration["repetitions"]),
                "benchmark repetition count differs",
            )
