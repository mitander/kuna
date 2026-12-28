"""Check protected fixture refusals, cleanup and redaction without starting nginx."""

import json
import subprocess
import sys
import tempfile
from contextlib import ExitStack, nullcontext
from functools import partial
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import test_access_permissions as access
from kuna_tooling import protected_access
from kuna_tooling.cli import main
from kuna_tooling.protected_access import CONFIG, VERIFIER_CONFIG, ProtectedNginx, render_config
from kuna_tooling.protected_client import reject_retained_credentials
from kuna_tooling.run import QualificationRun
from verification_fixture import DecisionGate

ROOT = Path(__file__).resolve().parents[2]


def test_only_literal_profile_values_are_substituted(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    profile.write_text("$host @@CERTIFICATE@@")
    assert render_config({"CERTIFICATE": "/tls.crt"}, profile) == "$host /tls.crt"
    with pytest.raises(ValueError, match="missing"):
        render_config({}, profile)
    for value in ("", "file name", "x\ninclude evil;", "$request_uri", 'x";', "x\\y", "café"):
        with pytest.raises(ValueError, match="unsafe"):
            render_config({"CERTIFICATE": value}, profile)


def test_guest_profiles_keep_gateway_and_verifier_accounts_separate(tmp_path: Path) -> None:
    paths = {
        "CACHE_ACCOUNTS": tmp_path / "cache",
        "WRITER_ACCOUNTS": tmp_path / "writers",
        "OPERATOR_ACCOUNTS": tmp_path / "operators",
    }
    access.write_account_files(paths, {"reader": "r\n", "writer": "w\n", "operator": "o\n"})
    assert (tmp_path / "cache").read_bytes() == b"r\nw\n"
    assert (tmp_path / "writers").read_bytes() == b"w\n"
    assert (tmp_path / "operators").read_bytes() == b"o\n"

    render = partial(
        access.render_proxy_profile,
        certificate=tmp_path / "cert",
        key=tmp_path / "key",
        endpoint=tmp_path / "data",
        operator_endpoint=tmp_path / "inspect",
        cache_port=18765,
        operator_port=19876,
        account_paths=paths,
    )
    gateway = render(CONFIG)
    verifier = render(VERIFIER_CONFIG)
    # TLS tests observe downstream EOF and decision capacity, not these upstream settings.
    assert "auth_basic" not in CONFIG.read_text()
    assert "proxy_pass" not in VERIFIER_CONFIG.read_text()
    assert "proxy_set_header Connection close;" in gateway
    assert "backlog=5;" in verifier
    assert "listen 127.0.0.1:18765 ssl;" in gateway
    assert "listen 127.0.0.1:19876 ssl;" in gateway

    profile = tmp_path / "transferred.conf"
    profile.write_text(
        "@@CERTIFICATE@@ @@PRIVATE_KEY@@ @@UPSTREAM_SOCKET@@ @@OPERATOR_SOCKET@@ "
        "@@CACHE_ACCOUNTS@@ @@WRITER_ACCOUNTS@@ @@OPERATOR_ACCOUNTS@@ $host $request_uri"
    )
    names = ("cert", "key", "data", "inspect", "cache", "writers", "operators")
    expected_paths = " ".join(str(tmp_path / name) for name in names)
    assert render(profile) == expected_paths + " $host $request_uri"
    profile.write_text("@@UNKNOWN@@")
    with pytest.raises(RuntimeError, match="unresolved"):
        render(profile)


def test_failed_verifier_start_does_not_leave_a_relay_waiting() -> None:
    proxy = Mock(spec=ProtectedNginx)
    proxy.start.side_effect = RuntimeError("verifier not ready")
    with (
        ExitStack() as stack,
        patch("verification_fixture.listener"),
        patch("verification_fixture.ThreadPoolExecutor") as pool,
        pytest.raises(RuntimeError, match="verifier not ready"),
    ):
        DecisionGate(stack, Path("/fixture"), proxy).start()
    pool.return_value.__enter__.return_value.submit.assert_not_called()


def _proxy(workspace: Path | None = None) -> ProtectedNginx:
    with patch.object(protected_access, "unused_port", side_effect=[9443, 9444]):
        return ProtectedNginx(Path("nginx"), Path("/data"), workspace=workspace)


@pytest.mark.parametrize("gateway_started", [False, True])
@pytest.mark.parametrize("leak", [False, True])
def test_shared_log_stays_private_and_caller_files_survive_partial_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gateway_started: bool, leak: bool
) -> None:
    monkeypatch.setenv("KUNA_ACCESS_RESULTS", str(tmp_path))
    proxy = _proxy(tmp_path)
    marker = tmp_path / "ca.pem"
    marker.write_bytes(b"fixture trust root")
    proxy.verifier = Mock(wait=Mock(return_value=0))
    if gateway_started:
        proxy.process = Mock(wait=Mock(return_value=0))
    with tempfile.TemporaryFile() as log:
        proxy.log = log
        log.write(b"private diagnostic\n")
        if leak:
            secret = proxy.passwords["reader"]
            log.write(secret.encode())
            with pytest.raises(RuntimeError, match="leaked") as error:
                proxy.stop()
            assert secret not in str(error.value)
            assert "private diagnostic" not in str(error.value)
        else:
            proxy.stop()
        assert log.closed
    assert list(tmp_path.iterdir()) == [marker]
    with pytest.raises(ValueError, match="workspace must be empty"):
        _proxy(tmp_path)
    assert marker.read_bytes() == b"fixture trust root"


@pytest.mark.parametrize(
    ("stuck", "failure", "other_status"),
    [
        ("process", subprocess.TimeoutExpired("nginx", 5), 0),
        ("process", OSError("wait"), 0),
        ("verifier", OSError("wait"), 0),
        ("verifier", OSError("wait"), 2),
    ],
)
def test_unconfirmed_child_retains_handle_log_and_owned_workspace_until_retry(
    tmp_path: Path, stuck: str, failure: Exception, other_status: int
) -> None:
    proxy = _proxy()
    root = proxy.directory = tmp_path / "proxy"
    root.mkdir()
    gateway = proxy.process = Mock()
    verifier = proxy.verifier = Mock()
    pending, retired = (gateway, verifier) if stuck == "process" else (verifier, gateway)
    retired.wait.return_value = other_status
    pending.wait.side_effect = failure

    with tempfile.TemporaryFile() as log:
        proxy.log = log
        with pytest.raises(type(failure)) as error:
            proxy.stop()
        if other_status:
            assert "gateway exited with status 2" in str(error.value.__cause__)
        assert proxy.process is (gateway if stuck == "process" else None)
        assert proxy.verifier is (verifier if stuck == "verifier" else None)
        assert root.is_dir() and not log.closed

        pending.wait.side_effect = None
        pending.wait.return_value = 0
        proxy.stop()
        retired.wait.assert_called_once()
        assert proxy.process is proxy.verifier is None
        assert log.closed and not root.exists()


def test_nonzero_exits_are_reported_after_both_children_are_reaped() -> None:
    proxy = _proxy()
    proxy.process = Mock(wait=Mock(return_value=2))
    proxy.verifier = Mock(wait=Mock(return_value=3))
    with pytest.raises(RuntimeError, match=r"gateway.*2.*verifier.*3"):
        proxy.stop()
    assert proxy.process is proxy.verifier is None


def test_leaked_credentials_are_rejected_without_destroying_clean_evidence(tmp_path: Path) -> None:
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
        ("unchanged", None),
        ("escaped-value", "protected inspection contained sensitive data"),
        ("escaped-key", "protected inspection contained sensitive data"),
        ("changed-core", "operator changed core"),
        ("changed-upload", "operator changed private uploads"),
    ],
)
def test_saturation_never_copies_raw_inspection_into_results_or_phase_log(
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


def test_failed_command_keeps_credentials_out_of_console_logs_and_evidence(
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
        patch("kuna_tooling.cli.platform.system", return_value="Linux"),
        patch("kuna_tooling.cli.platform.machine", return_value="x86_64"),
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
