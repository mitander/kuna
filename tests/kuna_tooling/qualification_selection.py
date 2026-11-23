"""Route finite qualification owners and enforce hosted job outcomes.

TESTING's change-to-check table owns policy. This module maps current consumers, not a
semantic dependency graph. GitHub's event payload supplies identities, never shell source.
"""

import argparse
import json
import os
import re
import subprocess
from collections.abc import Iterable, Mapping
from fnmatch import fnmatchcase
from pathlib import Path

from kuna_tooling.evidence_json import object_record as record

LANES = ("client", "bench", "protected")

# Shared owners conservatively include every maintained unprivileged consumer.
SHARED = (
    "tests/tooling.py",
    "tests/kuna_tooling/__init__.py",
    "tests/kuna_tooling/measurement.py",
    "tests/kuna_tooling/resources.py",
    "tests/kuna_tooling/server.py",
    "tests/kuna_tooling/trace_proxy.py",
    "tests/kuna_tooling/source.py",
    "tests/kuna_tooling/evidence*.py",
    "tests/kuna_tooling/verify_evidence.py",
    "tests/kuna_tooling/cli.py",
    "tests/kuna_tooling/run.py",
    "tests/kuna_tooling/qualification_selection.py",
    "tests/offline/evidence_fixture.py",
    "tests/offline/test_evidence.py",
    "tests/offline/test_files_evidence.py",
    "tests/offline/test_linux.py",
    "tests/offline/test_measurement.py",
    "tests/offline/test_resources.py",
    "tests/offline/test_server_fixture.py",
    "tests/offline/test_qualification_selection.py",
    "tests/test_server.py",
    "tests/test_trace_proxy.py",
    "xtask/*",
    ".github/workflows/check.yml",
    "Cargo.toml",
    "Cargo.lock",
    "rust-toolchain.toml",
    "rustfmt.toml",
    "clippy.toml",
    ".cargo/config.toml",
    "dprint.json",
    "ruff.toml",
    "pyrightconfig.json",
)
CLIENT = (
    "tests/fixtures/command_tree.py",
    "tests/kuna_tooling/client*.py",
    "tests/kuna_tooling/compiler_probe.py",
    "tests/kuna_tooling/ripgrep*.py",
    "tests/kuna_tooling/sccache*.py",
    "tests/setup-client.sh",
    "tests/offline/test_client*.py",
    "tests/offline/test_sccache.py",
)
BENCHMARK = (
    "tests/kuna_tooling/http_wire.py",
    "tests/kuna_tooling/benchmark*.py",
    "tests/offline/test_benchmark*.py",
)
PROTECTED = (
    "tests/kuna_tooling/http_wire.py",
    "tests/fixtures/protected_command_failure.py",
    "config/protected.nginx.conf",
    "tests/kuna_tooling/protected*.py",
    "tests/setup-protected.sh",
    "tests/test_protected_access.py",
    "tests/transport_backend_fixture.py",
    "tests/test_access_permissions.py",
    "tests/offline/test_access_config.py",
    "tests/offline/test_protected_entrypoint.py",
)


def lanes_for_paths(paths: Iterable[str]) -> set[str]:
    selected: set[str] = set()
    for path in paths:
        if any(fnmatchcase(path, pattern) for pattern in SHARED):
            selected.update(LANES)
        if any(fnmatchcase(path, pattern) for pattern in CLIENT):
            # The protected journey consumes the same client and independent observer.
            selected.update(("client", "protected"))
        if any(fnmatchcase(path, pattern) for pattern in BENCHMARK):
            selected.add("bench")
        if any(fnmatchcase(path, pattern) for pattern in PROTECTED):
            selected.add("protected")
    return selected


def commit_id(value: object) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{40}", value) is None:
        raise ValueError("expected a complete Git commit identity")
    return value


def git(root: Path, *arguments: str, input_bytes: bytes | None = None) -> bytes:
    return subprocess.run(
        ["git", "-C", str(root), *arguments], input=input_bytes, capture_output=True, check=True
    ).stdout


def checked_lanes(root: Path, event_name: str, event: Mapping[str, object], sha: str) -> set[str]:
    """Compare exact event identities with the normal checkout, without network fallback.

    New refs, tags and manual dispatch have no useful incremental base and select all lanes.
    A force-push with a missing old tip also selects all lanes. Other identity errors fail.
    """
    checked = git(root, "rev-parse", "HEAD").decode().strip()
    expected = git(root, "rev-parse", commit_id(sha) + "^{commit}").decode().strip()
    if checked != expected:
        raise ValueError("checkout differs from the event's checked source")

    if event_name == "workflow_dispatch":
        return set(LANES)
    if event_name == "pull_request":
        pull = record(event["pull_request"])
        base = commit_id(record(pull["base"])["sha"])
        subject_commit = commit_id(record(pull["head"])["sha"])
        parents = git(root, "show", "-s", "--format=%P", checked).decode().strip().split()
        if parents != [base, subject_commit]:
            raise ValueError("PR checkout is not the event's base/head merge")
    elif event_name == "push":
        if event.get("deleted") is not False:
            raise ValueError("deleted or ambiguous push cannot establish a comparison")
        after = git(root, "rev-parse", commit_id(event["after"]) + "^{commit}").decode().strip()
        if after != checked:
            raise ValueError("push tip differs from checked source")
        ref = event.get("ref")
        if not isinstance(ref, str) or not ref.startswith(("refs/heads/", "refs/tags/")):
            raise ValueError("unsupported push ref")
        base = commit_id(event["before"])
        if ref.startswith("refs/tags/") or base == "0" * 40:
            return set(LANES)
        if event.get("forced") is True:
            # Batch mode reports a missing object without treating it as a Git failure.
            base_type = git(
                root, "cat-file", "--batch-check=%(objecttype)", input_bytes=f"{base}\n".encode()
            ).strip()
            if base_type == f"{base} missing".encode():
                return set(LANES)
            if base_type != b"commit":
                raise ValueError("push base is not a commit")
        subject_commit = checked
    else:
        raise ValueError("unsupported qualification event")

    # Disable rename detection so both old and new ownership participate. NUL separation
    # preserves whitespace/newlines and deletions without using the webhook's bounded file list.
    changed = git(root, "diff", "--name-only", "--no-renames", "-z", base, checked, "--")
    selected = lanes_for_paths(os.fsdecode(path) for path in changed.split(b"\0") if path)
    subject = git(root, "show", "-s", "--format=%s", subject_commit).decode().rstrip("\n")
    if subject.startswith("qualify:"):
        selected.update(("client", "bench"))
    return selected


def require_success(needs: Mapping[str, object]) -> None:
    """Reject missing, failed, cancelled and unexpectedly skipped hosted jobs."""
    if record(needs["check"])["result"] != "success":
        raise ValueError("ordinary checks did not succeed")
    selection = record(needs["selection"])
    if selection["result"] != "success":
        raise ValueError("qualification selection did not succeed")
    outputs = record(selection["outputs"])
    for lane in LANES:
        requested = outputs[lane]
        if requested not in ("true", "false"):
            raise ValueError("missing or invalid qualification selection")
        expected = "success" if requested == "true" else "skipped"
        if record(needs[lane])["result"] != expected:
            raise ValueError(f"{lane} must be {expected}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("select", "require"))
    arguments = parser.parse_args()
    if arguments.operation == "require":
        require_success(record(json.loads(os.environ["NEEDS_JSON"])))
        return
    selected = checked_lanes(
        Path.cwd(),
        os.environ["GITHUB_EVENT_NAME"],
        record(json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())),
        os.environ["GITHUB_SHA"],
    )
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        for lane in LANES:
            output.write(f"{lane}={str(lane in selected).lower()}\n")
    print("Selected qualification: " + (", ".join(sorted(selected)) or "ordinary only"))


if __name__ == "__main__":
    main()
