"""Check what the protected transport and compiler runs leave in logs and saved results."""

import json
import platform
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import pytest
from kuna_tooling.cli import main
from kuna_tooling.protected_client import reject_retained_credentials
from kuna_tooling.run import QualificationRun

ROOT = Path(__file__).resolve().parents[2]


def test_redaction_rejects_leaks_and_preserves_clean_evidence(tmp_path: Path) -> None:
    log = tmp_path / "client.log"
    log.write_bytes(b"ordinary observation")
    reject_retained_credentials(tmp_path, ["synthetic-password"])
    assert log.read_bytes() == b"ordinary observation"

    log.write_bytes(b"before synthetic-password after")
    with pytest.raises(RuntimeError, match="redacted"):
        reject_retained_credentials(tmp_path, ["synthetic-password"])
    assert log.read_bytes() == b"before [REDACTED FIXTURE SECRET] after"


@pytest.mark.parametrize(
    ("control", "failure"),
    [
        pytest.param("unchanged", None, id="clean"),
        pytest.param(
            "escaped-value", "protected inspection contained sensitive data", id="secret-in-value"
        ),
        pytest.param(
            "escaped-key", "protected inspection contained sensitive data", id="secret-in-key"
        ),
        pytest.param("changed-core", "operator changed core", id="core-mutation"),
        pytest.param("changed-upload", "operator changed private uploads", id="upload-mutation"),
    ],
)
def test_saturation_excludes_raw_inspection_from_results_and_logs(
    tmp_path: Path, control: str, failure: str | None
) -> None:
    fixture = str(ROOT / "tests/fixtures/saturated_inspection.py")
    sentinel = "synthetic-inspection-secret"
    output = tmp_path / "transport"
    with pytest.raises(subprocess.CalledProcessError) if failure else nullcontext():
        QualificationRun(ROOT, tmp_path, "protected").phase(
            "protected-transport",
            [sys.executable, fixture],
            environment={
                "INSPECTION_CONTROL": control,
                "SENTINEL": sentinel,
                "KUNA_ACCESS_RESULTS": str(output),
                "KUNA_BINARY": fixture,
                "NGINX_BINARY": fixture,
            },
        )

    (result_path,) = output.glob("*.json")
    result = result_path.read_text()
    phase_log = (tmp_path / "protected-transport.log").read_text()
    assert sentinel not in result and sentinel not in phase_log
    if failure:
        assert failure in phase_log
    else:
        measured = json.loads(result)["measurements"]
        assert measured and "capture" not in measured


def test_command_failure_excludes_credentials_from_console_logs_and_evidence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sentinel = "synthetic-test-password"
    evidence = tmp_path / "protected-client"

    def exercise(qualification: QualificationRun) -> None:
        qualification.phase(
            "protected-client",
            [sys.executable, str(ROOT / "tests/fixtures/protected_command_failure.py")],
            evidence=evidence,
            environment={"SENTINEL": sentinel, "SCCACHE_BINARY": "/fixture/sccache"},
        )

    with (
        patch.object(QualificationRun, "execute", exercise),
        patch.object(platform, "system", return_value="Linux"),
        patch.object(platform, "machine", return_value="x86_64"),
    ):
        assert main(["qualify", "protected", "--output", str(tmp_path)]) == 1
    out, err = capsys.readouterr()
    assert sentinel not in out + err
    assert json.loads((tmp_path / "summary.json").read_text())["status"] == "failed"
    assert "compile exited with status 7" in (tmp_path / "protected-client.log").read_text()
    for name in ("results.json", "compile.log"):
        assert "REDACTED" in (evidence / name).read_text()
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert sentinel.encode() not in path.read_bytes(), path
