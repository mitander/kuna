"""Check gateway configuration, startup and cleanup without starting nginx."""

import subprocess
import tempfile
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import test_access_permissions as access
from kuna_tooling import protected_access, transport_peers
from kuna_tooling.protected_access import CONFIG, VERIFIER_CONFIG, ProtectedNginx, render_config


def test_profile_substitutes_only_safe_literals(tmp_path: Path) -> None:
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
    paths_expected = " ".join(str(tmp_path / name) for name in names)
    assert render(profile) == paths_expected + " $host $request_uri"
    profile.write_text("@@UNKNOWN@@")
    with pytest.raises(RuntimeError, match="unresolved"):
        render(profile)


def test_relay_waits_for_verifier_readiness_before_starting() -> None:
    proxy = Mock(spec=ProtectedNginx)
    proxy.start.side_effect = RuntimeError("verifier not ready")
    with (
        ExitStack() as stack,
        patch.object(transport_peers, "listener"),
        patch.object(transport_peers, "ThreadPoolExecutor") as pool,
        pytest.raises(RuntimeError, match="verifier not ready"),
    ):
        transport_peers.DecisionGate(stack, Path("/fixture"), proxy).start()
    pool.return_value.__enter__.return_value.submit.assert_not_called()


def _proxy(workspace: Path | None = None) -> ProtectedNginx:
    with patch.object(protected_access, "unused_port", side_effect=[9443, 9444]):
        return ProtectedNginx(Path("nginx"), Path("/data"), workspace=workspace)


@pytest.mark.parametrize("gateway_started", [False, True], ids=["verifier-only", "both-started"])
@pytest.mark.parametrize("leak", [False, True], ids=["clean-log", "credential-leak"])
def test_gateway_cleanup_keeps_logs_private_and_preserves_caller_files(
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
        pytest.param("process", subprocess.TimeoutExpired("nginx", 5), 0, id="gateway-timeout"),
        pytest.param("process", OSError("wait"), 0, id="gateway-wait-error"),
        pytest.param("verifier", OSError("wait"), 0, id="verifier-wait-error"),
        pytest.param("verifier", OSError("wait"), 2, id="verifier-wait-error-and-gateway-failure"),
    ],
)
def test_gateway_cleanup_retains_live_child_log_and_workspace_for_retry(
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


def test_gateway_cleanup_reaps_both_children_before_reporting_errors() -> None:
    proxy = _proxy()
    proxy.process = Mock(wait=Mock(return_value=2))
    proxy.verifier = Mock(wait=Mock(return_value=3))
    with pytest.raises(RuntimeError, match=r"gateway.*2.*verifier.*3"):
        proxy.stop()
    assert proxy.process is proxy.verifier is None
