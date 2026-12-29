"""Match a run's results to the selected phases, source, executable and configuration.

The coordinator checks command outcomes and calls this module before reporting success. These
checks specify the required phases independently of the runner. They can't certify a saved report
on its own.
"""

from collections.abc import Mapping
from pathlib import Path

from kuna_tooling.evidence_files import EvidenceFiles
from kuna_tooling.evidence_identity import measurement, verify_run_files
from kuna_tooling.evidence_json import digest, require

# The live runner checks successful cases against this inventory, never against discovery.
TRANSPORT_CASES = (
    "test_gateway_enforces_roles_and_preserves_complete_replacements",
    "test_upload_completes_while_another_decision_is_held",
    "test_auth_keeps_cache_slots_on_disconnect_and_reserves_operator_slot",
    "test_verifier_loss_fails_closed_before_backend_access",
    "test_proxy_limits_upload_bytes_reaching_upstream",
    "test_proxy_strips_credentials_and_never_retries_a_lost_reply",
    "test_proxy_distinguishes_unavailable_stalled_and_truncated_upstreams",
    "test_partial_downstream_upload_streams_and_cleans_up_without_traffic",
    "test_proxy_closes_responses_and_cancels_stalled_bodies",
    "test_downstream_disconnect_closes_upstream",
    "test_put_survives_reply_loss_but_not_upload_interruption",
    "test_gateway_requires_tls_and_restricts_inspection_to_operators",
    "test_operator_access_remains_authenticated_during_data_saturation",
    "test_listeners_close_connections_after_each_response",
    "test_stalled_upstream_writes_close_without_consuming_the_full_body",
    "test_rotation_rejects_previous_credentials_at_the_same_endpoints",
)


def verify_assembled_data(
    artifacts: Path, source_root: Path, summary: Mapping[str, object]
) -> None:
    """Require independent observations for exactly the selected work before completion.

    Expectations are independent of coordinator dispatch and producer schemas.
    File readers remain bounded because subprocess observations are still inputs.
    """
    suite = summary["suite"]
    phase_names_expected = _expected_phase_names(suite)

    files = EvidenceFiles(artifacts)
    binary_sha256 = verify_run_files(files, source_root, summary, phase_names_expected)
    source_manifest_sha256 = digest(summary["source_manifest_sha256"])

    if suite == "client":
        # The live entry point owns client semantics. Bind identity and post-retirement
        # completion without reinterpreting diagnostic files.
        measurement(files, "client/client-identity.json", binary_sha256, source_manifest_sha256)
        files.completed("client/client-completed.json")
    elif suite in ("transport", "protected", "capacity"):
        profile = _verify_transport(files, EvidenceFiles(source_root), binary_sha256)
        if suite == "transport":
            return
        if suite == "protected":
            identity = "protected/client/identity.json"
            completion = "protected/client/completed.json"
        else:
            identity = "capacity/capacity-identity.json"
            completion = "capacity/capacity-completed.json"
        configuration = measurement(files, identity, binary_sha256, source_manifest_sha256)
        require(
            all(configuration.get(field) == value for field, value in profile.items()),
            f"{suite} differs from transport profile",
        )
        files.completed(completion)


def _verify_transport(
    files: EvidenceFiles, source: EvidenceFiles, binary_sha256: str
) -> dict[str, str]:
    # Cases save diagnostics even on failure. Only the successful live phase establishes that
    # all cleanups finished. Here bind each required observation to the executable and profiles.
    gateway = source.sha256("config/protected.nginx.conf")
    verifier = source.sha256("config/verifier.conf")
    proxies: set[str] = set()
    for case in TRANSPORT_CASES:
        name = f"ProtectedAccessTests.{case}"
        record = files.json(f"protected/transport/{name}.json")
        require(
            record["test"] == f"__main__.{name}"
            and record["kuna_sha256"] == binary_sha256
            and record["config_sha256"] == gateway
            and record["verifier_config_sha256"] == verifier,
            f"transport identity differs: {name}",
        )
        proxies.add(digest(record["proxy_sha256"]))
    require(len(proxies) == 1, "transport cases used different nginx executables")
    return {
        "transport": "nginx-tls-unix",
        "nginx_sha256": proxies.pop(),
        "config_sha256": gateway,
        "verifier_config_sha256": verifier,
    }


def _expected_phase_names(suite: object) -> list[str]:
    common = ["setup", "ci", "native", "replay", "replay-again", "versions"]
    prepare = ["client-clone", "client-identity", "client-prepare"]
    if suite is None:
        return common
    if suite == "transport":
        return [*common, "protected-transport"]
    if suite == "protected":
        return [*common, "protected-transport", *prepare, "protected-client"]
    if suite == "client":
        return [*common, *prepare, "client-journey"]
    if suite == "capacity":
        return [*common, "protected-transport", "capacity"]
    raise ValueError("unknown suite")
