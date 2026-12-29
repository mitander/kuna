"""Observe client command-group retirement with real disposable processes."""

import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import pytest
from kuna_tooling.client import command
from kuna_tooling.client.fixture import ClientFixture
from kuna_tooling.resources import FixtureResources

TREE = str(Path(__file__).resolve().parents[1] / "fixtures/command_tree.py")
SLEEP = [sys.executable, "-c", "import time; time.sleep(30)"]


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[ClientFixture, FixtureResources]]:
    with FixtureResources() as cleanup:
        root = cleanup.directory(prefix="kuna-command-")
        monkeypatch.setenv("SCCACHE_BINARY", str(root / "sccache"))
        fixture = ClientFixture(root, root, cache_endpoint="unused")
        cleanup.callback(fixture.close)
        yield fixture, cleanup
    assert not root.exists()


def _retired(pid: int) -> bool:
    observation = subprocess.run(
        ["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True, timeout=5
    )
    if observation.stdout.strip():
        observation.check_returncode()
        return observation.stdout.strip().startswith("Z")
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    pytest.fail(f"ps omitted existing process {pid}: {observation.stderr}")


@pytest.mark.parametrize(
    "interruption",
    [None, RuntimeError("interrupted"), KeyboardInterrupt()],
    ids=["timeout", "wait-error", "keyboard-interrupt"],
)
def test_command_abort_retires_process_tree_but_spares_daemon(
    client: tuple[ClientFixture, FixtureResources], interruption: BaseException | None
) -> None:
    fixture, _ = client
    record = fixture.work / "pids"

    def interrupt_after_launch(_pid: int, _timeout: float) -> None:
        deadline = time.monotonic() + 5
        while not record.exists() or not record.read_text():
            if time.monotonic() >= deadline:
                pytest.fail("command tree did not start")
            time.sleep(0.01)
        assert interruption is not None
        raise interruption

    daemon = subprocess.Popen(SLEEP)
    try:
        with (
            patch.object(command, "_await_exit", interrupt_after_launch)
            if interruption
            else nullcontext(),
            pytest.raises(type(interruption) if interruption else subprocess.TimeoutExpired),
        ):
            fixture.commands.run(
                [sys.executable, TREE, "parent", str(record)],
                "tree",
                environment=dict(os.environ),
                timeout_seconds=1,
            )

        leader, child = map(int, record.read_text().split())
        assert _retired(leader) and _retired(child)
        with pytest.raises(ChildProcessError):
            os.waitpid(leader, os.WNOHANG)
        assert daemon.poll() is None
    finally:
        daemon.kill()
        daemon.wait(timeout=5)


@pytest.mark.parametrize(
    ("status", "expect_success"),
    [
        pytest.param(0, True, id="success"),
        pytest.param(7, True, id="unexpected-failure"),
        pytest.param(7, False, id="allowed-failure"),
    ],
)
def test_command_retires_child_after_leader_exit(
    client: tuple[ClientFixture, FixtureResources], status: int, expect_success: bool
) -> None:
    fixture, _ = client
    record = fixture.work / "pids"
    with (
        pytest.raises(RuntimeError, match="status 7")
        if status and expect_success
        else nullcontext()
    ):
        result = fixture.commands.run(
            [sys.executable, TREE, "parent", str(record), "--exit-status", str(status)],
            "leader",
            environment=dict(os.environ),
            expect_success=expect_success,
        )
        assert result["exit_code"] == status

    child = int(record.read_text().split()[1])
    assert record.with_suffix(".ready").exists()
    record.with_suffix(".release").touch()
    assert _retired(child)
    assert not record.with_suffix(".witness").exists()


def test_command_reaps_leader_on_sigint_before_registration(
    client: tuple[ClientFixture, FixtureResources],
) -> None:
    fixture, _ = client
    process = subprocess.Popen(SLEEP, start_new_session=True)

    def interrupted_launch(*_args: object, **_kwargs: object) -> subprocess.Popen[bytes]:
        signal.raise_signal(signal.SIGINT)
        return process

    try:
        with patch.object(command, "Popen", interrupted_launch), pytest.raises(KeyboardInterrupt):
            fixture.commands.run(SLEEP, "acquire", environment=dict(os.environ))
        with pytest.raises(ChildProcessError):
            os.waitpid(process.pid, os.WNOHANG)
        assert fixture.work.exists()
    finally:
        process.kill()
        process.wait(timeout=5)


def test_command_cleanup_retains_root_and_leaders_on_observation_failure(
    client: tuple[ClientFixture, FixtureResources],
) -> None:
    fixture, cleanup = client
    with patch.object(
        command, "_group_retired", side_effect=RuntimeError("no inventory")
    ) as inventory:
        for name in ("one", "two"):
            with pytest.raises(RuntimeError, match="no inventory"):
                fixture.commands.run(
                    [sys.executable, "-c", "pass"], name, environment=dict(os.environ)
                )
        leaders = {call.args[0] for call in inventory.call_args_list}
        assert len(leaders) == 2
        inventory.reset_mock()
        with pytest.raises(RuntimeError, match="no inventory"):
            cleanup.close()
        assert {call.args[0] for call in inventory.call_args_list} == leaders
    assert fixture.work.exists()
    for pid in leaders:
        assert os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
    cleanup.close()
    assert not fixture.work.exists()
    for pid in leaders:
        with pytest.raises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)
