"""Observe retirement and dependent directories through real child exit and retry."""

import io
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

import pytest
from kuna_tooling.resources import FixtureResources
from kuna_tooling.server import Daemon, start_daemon


@pytest.fixture
def child() -> Iterator[subprocess.Popen[bytes]]:
    with subprocess.Popen([sys.executable, "-IS", "-c", "import time; time.sleep(30)"]) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)


@pytest.mark.parametrize("fail_scenario", [False, True])
def test_every_owner_retires_before_any_directory_is_removed(
    tmp_path: Path, child: subprocess.Popen[bytes], fail_scenario: bool
) -> None:
    resources = FixtureResources()
    roots = [resources.directory(prefix=name, parent=tmp_path) for name in ("work-", "socket-")]
    events: list[str] = []

    def retire() -> None:
        assert all(root.is_dir() for root in roots)
        child.terminate()
        child.wait(timeout=5)
        events.append("reaped")

    def scenario() -> None:
        with resources:
            resources.callback(retire)
            resources.callback(lambda: events.append("stop"))
            if fail_scenario:
                raise ValueError("scenario failed")

    if fail_scenario:
        with pytest.raises(ValueError, match="scenario failed"):
            scenario()
    else:
        scenario()
    assert events == ["stop", "reaped"]
    assert not any(root.exists() for root in roots)


def test_failed_start_reaps_the_peer_and_repeats_redaction_until_the_child_retires(
    tmp_path: Path, child: subprocess.Popen[bytes], capsys: pytest.CaptureFixture[str]
) -> None:
    resources = FixtureResources()
    root = resources.directory(prefix="store-", parent=tmp_path)
    endpoint = root / "shutdown-path"
    endpoint.write_bytes(b"owned endpoint")
    redactions: list[int | None] = []

    def redact() -> None:
        assert endpoint.read_bytes() == b"owned endpoint"
        redactions.append(child.returncode)

    with subprocess.Popen([sys.executable, "-IS", "-c", "import time; time.sleep(30)"]) as peer:
        try:
            with (
                patch("kuna_tooling.server.unused_port", return_value=12345),
                patch("kuna_tooling.server.binary_path", return_value=Path("unused")),
                patch("kuna_tooling.server.subprocess.Popen", return_value=child),
                patch.object(Daemon, "request", return_value=(503, b"unavailable")),
            ):
                other = Daemon(root)
                other.process = peer
                resources.callback(redact)
                resources.callback(other.stop)
                with pytest.raises(RuntimeError, match="inspection returned 503"):
                    start_daemon(resources, root)

            with (
                patch.object(child, "terminate"),
                patch.object(child, "wait", side_effect=subprocess.TimeoutExpired("kuna", 10)),
                pytest.raises(subprocess.TimeoutExpired),
                resources,
            ):
                pass
            assert peer.returncode is not None
            assert str(root) in capsys.readouterr().err
            assert redactions == [None] and child.poll() is None
            with pytest.raises(RuntimeError, match="cannot be reused"), resources:
                pytest.fail("reentered an unresolved scope")
            assert endpoint.read_bytes() == b"owned endpoint"
            resources.close()
            assert child.returncode is not None
            assert redactions == [None, child.returncode]
            assert not root.exists()
        finally:
            if peer.poll() is None:
                peer.kill()
            resources.close()


@pytest.mark.parametrize("closed_stderr", [False, True])
def test_failed_removal_retains_only_the_unresolved_root(
    tmp_path: Path, closed_stderr: bool
) -> None:
    resources = FixtureResources()
    independent, failed = [resources.directory(prefix="owned-", parent=tmp_path) for _ in range(2)]
    remove = shutil.rmtree

    def remove_one(root: Path) -> None:
        if root == failed:
            raise PermissionError("denied")
        remove(root)

    errors = io.StringIO()
    if closed_stderr:
        errors.close()
    with (
        redirect_stderr(errors),
        patch("kuna_tooling.resources.shutil.rmtree", remove_one),
        pytest.raises(PermissionError, match="denied"),
    ):
        resources.close()
    assert failed.is_dir() and not independent.exists()
    if not closed_stderr:
        assert f"retained root: {failed}" in errors.getvalue()
        assert errors.getvalue().count("retained root:") == 1
    resources.close()
    assert not failed.exists()
