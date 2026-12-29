"""Check real command failures, dispatch, completion and hosted verdicts without Linux tools."""

import errno
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import BinaryIO
from unittest.mock import patch

import pytest
from kuna_tooling import cli
from kuna_tooling.evidence_json import array, object_record, records, text
from kuna_tooling.run import QualificationRun, Suite

from offline.qualification_fixture import (
    BINARY,
    PHASES,
    WORKLOAD_FILES,
    identity,
    make_source,
    manifest,
    replay,
    sha256,
)

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "source"
    make_source(root)
    build = root / ".build"
    build.mkdir()
    (build / "kuna").write_bytes(BINARY)
    (build / "binary-path").write_text(".build/kuna")
    monkeypatch.setattr(cli, "ROOT", root)
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.platform, "machine", lambda: "x86_64")
    return root


@pytest.mark.parametrize("suite", PHASES, ids=[suite or "common-only" for suite in PHASES])
def test_run_selects_suite_phases_and_replays_retained_binary(
    source: Path, tmp_path: Path, suite: Suite | None
) -> None:
    run = QualificationRun(source, tmp_path, suite)
    with (
        patch.object(subprocess, "run") as command,
        patch("kuna_tooling.verify_evidence.verify_assembled_data") as verify,
    ):
        run.execute()
    verify.assert_called_once()
    summary = object_record(json.loads((tmp_path / "summary.json").read_bytes()))
    assert summary["status"] == "passed"
    assert tuple(p["name"] for p in records(summary["phases"])) == PHASES[suite]
    assert (tmp_path / "source-sha256.txt").read_bytes() == manifest(source)
    assert (tmp_path / "kuna").read_bytes() == BINARY
    commands = {
        p["name"]: call.args[0]
        for p, call in zip(run.summary["phases"], command.call_args_list, strict=True)
    }
    for gate in ("ci", "native"):
        assert commands[gate] == ["cargo", "xtask", gate]
    if suite == "capacity":
        assert commands["capacity"] == [sys.executable, "-m", "kuna_tooling.capacity"]
    for name in ("replay", "replay-again"):
        assert commands[name] == [
            str(tmp_path / "kuna"),
            "explore",
            "--seed",
            "7",
            "--events",
            "1000",
        ]


@pytest.mark.parametrize("completed", [True, False], ids=["complete", "missing-completion"])
def test_client_requires_completion_even_after_zero_exit(
    source: Path, tmp_path: Path, completed: bool
) -> None:
    artifacts = tmp_path / "artifacts"
    identity_path, completion_path, _ = WORKLOAD_FILES["client"]
    expected = identity(sha256(manifest(source)), {"profile": "pinned client"})
    outputs = {Path(identity_path).name: expected}
    if completed:
        outputs[Path(completion_path).name] = {"completed": True}
    child = """
import json, sys
from pathlib import Path

for name, record in json.loads(sys.argv[1]).items():
    Path(name).write_text(json.dumps(record))
"""
    run_child = subprocess.run
    exits: list[int] = []

    def command(
        args: list[str],
        *,
        env: dict[str, str],
        stdout: BinaryIO,
        stderr: BinaryIO,
        check: bool,
        **_options: object,
    ) -> subprocess.CompletedProcess[bytes]:
        if args[1:] == ["-m", "kuna_tooling.client"]:
            directory = Path(env["KUNA_ARTIFACT_DIR"])
            assert directory == (artifacts / identity_path).parent.resolve()
            result = run_child(
                [sys.executable, "-ISB", "-c", child, json.dumps(outputs)],
                cwd=directory,
                stdout=stdout,
                stderr=stderr,
                check=check,
                timeout=10,
            )
            exits.append(result.returncode)
            return result
        if args[1:2] == ["explore"]:
            stdout.write(json.dumps(replay()).encode())
        return subprocess.CompletedProcess(args, 0)

    with patch.object(subprocess, "run", command):
        status = cli.main(["qualify", "client", "--output", str(artifacts)])
    assert exits == [0]
    assert json.loads((artifacts / identity_path).read_bytes()) == expected
    assert (artifacts / completion_path).exists() == completed
    summary = object_record(json.loads((artifacts / "summary.json").read_bytes()))
    phases = records(summary["phases"])
    assert tuple(phase["name"] for phase in phases) == PHASES["client"]
    assert all(phase["status"] == "passed" for phase in phases)
    verdict = "passed" if completed else "failed"
    assert object_record(summary["verification"])["status"] == summary["status"] == verdict
    assert status == (0 if completed else 1)
    if not completed:
        error = text(summary["error"])
        assert f"[Errno {errno.ENOENT}]" in error and Path(completion_path).name in error


@pytest.mark.parametrize(
    "suite, failure",
    [
        ("client", "ci"),
        ("client", "client-identity"),
        ("client", "client-prepare"),
        ("client", "client-journey"),
        ("transport", "protected-transport"),
        ("capacity", "capacity"),
        ("protected", "client-clone"),
        ("protected", "protected-client"),
    ],
)
def test_phase_failure_preserves_log_and_prevents_verification(
    source: Path, tmp_path: Path, suite: Suite, failure: str
) -> None:
    artifacts = tmp_path / "artifacts"
    run_child = subprocess.run

    def command(
        args: list[str],
        *,
        stdout: BinaryIO,
        stderr: BinaryIO,
        check: bool = False,
        **_options: object,
    ) -> subprocess.CompletedProcess[bytes]:
        if Path(stderr.name).name == f"{failure}.log":
            child = [
                sys.executable,
                "-IS",
                "-c",
                "import sys; print('failed', file=sys.stderr); sys.exit(17)",
            ]
            return run_child(child, stdout=stdout, stderr=stderr, check=check, timeout=10)
        return subprocess.CompletedProcess(args, 0)

    with (
        patch.object(subprocess, "run", command),
        patch("kuna_tooling.verify_evidence.verify_assembled_data") as verify,
    ):
        assert cli.main(["qualify", suite, "--output", str(artifacts)]) == 1
    verify.assert_not_called()
    summary = object_record(json.loads((artifacts / "summary.json").read_bytes()))
    last = records(summary["phases"])[-1]
    assert last["name"] == failure
    assert last["status"] == summary["status"] == "failed"
    assert (artifacts / f"{failure}.log").read_bytes() == b"failed\n"


@pytest.mark.parametrize("error", [KeyboardInterrupt, ValueError])
def test_verification_failure_marks_run_failed(
    source: Path, tmp_path: Path, error: type[BaseException]
) -> None:
    artifacts = tmp_path / "artifacts"
    with (
        patch.object(subprocess, "run"),
        patch("kuna_tooling.verify_evidence.verify_assembled_data", side_effect=error) as verify,
    ):
        assert cli.main(["qualify", "client", "--output", str(artifacts)]) == 1
    verify.assert_called_once()
    summary = object_record(json.loads((artifacts / "summary.json").read_bytes()))
    assert object_record(summary["verification"])["status"] == summary["status"] == "failed"


def test_replay_mismatch_stops_before_suites(source: Path, tmp_path: Path) -> None:
    run = QualificationRun(source, tmp_path, None)
    captures = iter([b"one", b"two"])

    def command(args: list[str], *, stdout: BinaryIO, **_options: object) -> None:
        if "explore" in args:
            stdout.write(next(captures))

    with (
        patch.object(subprocess, "run", command),
        pytest.raises(RuntimeError, match="replay differs"),
    ):
        run.execute()
    assert "versions" not in [phase["name"] for phase in run.summary["phases"]]


def test_run_preserves_existing_evidence_and_fixtures(source: Path, tmp_path: Path) -> None:
    marker = tmp_path / "summary.json"
    marker.write_text("retained evidence")
    with pytest.raises(SystemExit):
        cli.main(["qualify", "--output", str(tmp_path)])
    assert marker.read_text() == "retained evidence"
    fixture = source / ".build/client-fixture"
    fixture.mkdir()
    (fixture / "marker").write_text("owned elsewhere")
    (tmp_path / "artifacts").mkdir()
    with (
        patch.object(subprocess, "run"),
        pytest.raises(RuntimeError, match="fixture already exists"),
    ):
        QualificationRun(source, tmp_path / "artifacts", "client").execute()
    assert (fixture / "marker").read_text() == "owned elsewhere"


def workflow_job(workflow: str, job: str) -> dict[str, object]:
    # Use the hosted runner's Ruby standard library rather than assuming YAML line or key order.
    if shutil.which("ruby") is None and not os.getenv("GITHUB_ACTIONS"):
        pytest.skip("hosted workflow wiring checks require Ruby for YAML")
    raw = subprocess.check_output(
        [
            "ruby",
            "-ryaml",
            "-rjson",
            "-e",
            'puts JSON.generate(YAML.safe_load(File.read(ARGV[0])).fetch("jobs").fetch(ARGV[1]))',
            ROOT / ".github/workflows" / workflow,
            job,
        ]
    )
    return object_record(json.loads(raw))


def test_required_jobs_select_both_compiler_journeys() -> None:
    for suite in ("client", "protected"):
        job = workflow_job("check.yml", suite)
        assert job["uses"] == "./.github/workflows/qualify.yml"
        assert object_record(job["with"])["suite"] == suite


def test_hosted_suite_requires_its_report_before_upload(tmp_path: Path) -> None:
    steps = records(workflow_job("qualify.yml", "qualify")["steps"])
    guard = next(step for step in steps if step.get("id") == "require-report")
    upload = next(step for step in steps if step.get("id") == "evidence")
    assert steps.index(guard) < steps.index(upload) and "if" not in guard
    tools = tmp_path / "protected-tools"
    tools.mkdir()
    (tools / "tools-sha256.txt").write_text("unrelated evidence")
    report = tmp_path / "qualification/summary.json"
    report.parent.mkdir()
    for content, expected in ((None, 1), ("", 1), ('{"status":"passed"}', 0)):
        if content is not None:
            report.write_text(content)
        result = subprocess.run(
            ["bash", "-ec", text(guard["run"])], env={"RUNNER_TEMP": str(tmp_path)}
        )
        assert result.returncode == expected


def test_required_verdict_rejects_any_missing_or_unsuccessful_job(tmp_path: Path) -> None:
    if not os.getenv("GITHUB_ACTIONS") and not shutil.which("jq"):
        pytest.skip("the hosted verdict runs with jq")
    job = workflow_job("check.yml", "required")
    assert job["if"] == "always()"
    assert sorted(text(name) for name in array(job["needs"])) == ["client", "macos", "protected"]
    verdict = next(step for step in records(job["steps"]) if step.get("id") == "verdict")
    assert "if" not in verdict
    assert object_record(verdict["env"])["NEEDS_JSON"] == "${{ toJSON(needs) }}"
    healthy = {job: {"result": "success"} for job in ("macos", "client", "protected")}

    def check(results: dict[str, dict[str, str]], exit_code_expected: int) -> None:
        result = subprocess.run(
            ["bash", "-ec", text(verdict["run"])],
            cwd=ROOT,
            env={
                **os.environ,
                "NEEDS_JSON": json.dumps(results),
                "GITHUB_STEP_SUMMARY": str(tmp_path / "step-summary"),
            },
            text=True,
            capture_output=True,
        )
        assert result.returncode == exit_code_expected, result.stderr

    check(healthy, 0)
    for name in healthy:
        for status in ("failure", "cancelled", "skipped", None):
            results = healthy.copy()
            if status is None:
                del results[name]
            else:
                results[name] = {"result": status}
            check(results, 1)
