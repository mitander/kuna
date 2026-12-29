"""Check socket identity, uncertain daemon lifetimes and asynchronous write settlement."""

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from kuna_tooling.client import sccache
from kuna_tooling.client.command import ClientCommands
from kuna_tooling.client.sccache import SccacheSession, client_processes


def _process(path: Path, ticks: int = 101, uid: int | None = None) -> Path:
    path.mkdir(exist_ok=True)
    uid = os.getuid() if uid is None else uid
    # Field 22 follows comm, state and eighteen numeric fields. comm needn't be UTF-8.
    pid = str(os.getpid()) if path.name == "self" else path.name
    (path / "stat").write_bytes(
        pid.encode() + b" (name) \xc3) S " + b"0 " * 18 + str(ticks).encode()
    )
    (path / "status").write_bytes(b"Name:\t\xc3\n" + f"Uid:\t{uid} {uid} {uid} {uid}\n".encode())
    (path / "environ").write_bytes(b"SCCACHE_SERVER_UDS=/owned.sock\0")
    return path


@pytest.fixture
def proc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _process(tmp_path / "self", ticks=100)
    monkeypatch.setattr(sccache, "Path", Mock(return_value=tmp_path))
    return tmp_path


def test_process_inventory_checks_socket_marker_and_start_time_on_pid_reuse(proc: Path) -> None:
    _process(proc / "1", ticks=99)
    (_process(proc / "2") / "environ").write_bytes(b"SCCACHE_SERVER_UDS=/owned.sock-extra\0")
    (_process(proc / "3") / "environ").write_bytes(b"OTHER=SCCACHE_SERVER_UDS=/owned.sock\0")
    forbidden = _process(proc / "4", uid=os.getuid() + 1) / "environ"
    forbidden.unlink()
    forbidden.mkdir()  # Reading another user's environment would fail.
    assert client_processes("/owned.sock") == []
    _process(proc / "1", ticks=100)
    assert client_processes("/owned.sock") == [1]


@pytest.mark.parametrize("ticks", [100, 101], ids=["same-start-tick", "later-start-tick"])
def test_process_inventory_fails_on_unreadable_candidate_at_deadline(
    proc: Path, ticks: int
) -> None:
    candidate = _process(proc / "1", ticks=99)
    read = Path.read_bytes

    def deny(path: Path) -> bytes:
        if path == candidate / "environ":
            raise PermissionError("unreadable")
        return read(path)

    with patch.object(Path, "read_bytes", deny):
        assert client_processes("/owned.sock") == []
        _process(candidate, ticks=ticks)
        with (
            patch.object(sccache.time, "monotonic", side_effect=[0, 1]),
            pytest.raises(PermissionError),
        ):
            client_processes("/owned.sock")


@pytest.mark.parametrize("outcome", ["matching", "unrelated", "gone", "older", "other-user"])
def test_process_inventory_rescans_all_candidates_after_permission_error(
    proc: Path, outcome: str
) -> None:
    first = _process(proc / "1")
    denied = _process(proc / "2")
    read = Path.read_bytes

    def race(path: Path) -> bytes:
        if path == denied / "environ" and (first / "environ").exists():
            (first / "environ").unlink()
            if outcome == "unrelated":
                path.write_bytes(b"unrelated\0")
            elif outcome == "gone":
                path.unlink()
            elif outcome == "older":
                _process(denied, ticks=99)
            elif outcome == "other-user":
                _process(denied, uid=os.getuid() + 1)
            raise PermissionError("concurrent exec")
        return read(path)

    with (
        patch.object(Path, "iterdir", return_value=[first, denied]),
        patch.object(Path, "read_bytes", race),
    ):
        assert client_processes("/owned.sock") == ([2] if outcome == "matching" else [])
    assert not (first / "environ").exists()


@pytest.mark.parametrize(
    ("name", "content"),
    [
        pytest.param("self/stat", b"malformed", id="malformed-observer-stat"),
        pytest.param("1/stat", b"1 (unterminated", id="unterminated-process-name"),
        pytest.param("1/status", b"Uid:\t0\n", id="incomplete-uid"),
    ],
)
def test_process_inventory_rejects_malformed_identity(
    proc: Path, name: str, content: bytes
) -> None:
    _process(proc / "1")
    (proc / name).write_bytes(content)
    with pytest.raises(RuntimeError, match="process observation"):
        client_processes("/owned.sock")


def test_process_inventory_requires_observer_identity(proc: Path) -> None:
    _process(proc / "self", ticks=-1)
    with pytest.raises(RuntimeError, match="start identity"):
        client_processes("/owned.sock")
    _process(proc / "self", ticks=100)
    (proc / "self/environ").unlink()
    with pytest.raises(FileNotFoundError):
        client_processes("/owned.sock")


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SccacheSession:
    monkeypatch.setenv("SCCACHE_BINARY", str(tmp_path / "sccache"))
    monkeypatch.setenv("SCCACHE_WEBDAV_PASSWORD", "inherited")
    return SccacheSession(tmp_path, ClientCommands(tmp_path, tmp_path))


def test_session_owns_configuration_and_credentials(session: SccacheSession) -> None:
    assert "SCCACHE_WEBDAV_PASSWORD" not in session.environment()
    socket_path = session.work / "reader.sock"
    reader = SccacheSession(
        session.work,
        session.commands,
        socket_path=socket_path,
        webdav_credentials=("reader", "private"),
    )
    environment = reader.environment({"RUSTFLAGS": "--cfg=selected"})
    assert environment["SCCACHE_WEBDAV_PASSWORD"] == "private"
    environment["SCCACHE_SERVER_UDS"] = "changed"
    assert reader.environment()["SCCACHE_SERVER_UDS"] == str(socket_path)
    assert "RUSTFLAGS" not in reader.environment()
    for key in (
        "SCCACHE_SERVER_UDS",
        "SCCACHE_CONF",
        "SCCACHE_WEBDAV_ENDPOINT",
        "SCCACHE_WEBDAV_RW_MODE",
    ):
        with pytest.raises(ValueError, match="session construction"):
            reader.start("invalid", "unused", overrides={key: "wrong"})
    with (
        patch.dict(os.environ, SCCACHE_BINARY="renamed"),
        pytest.raises(ValueError, match="named sccache"),
    ):
        SccacheSession(session.work, session.commands)


@pytest.mark.parametrize(
    "failure",
    [RuntimeError(), subprocess.TimeoutExpired("start", 1), KeyboardInterrupt(), None],
    ids=["command-error", "timeout", "keyboard-interrupt", "daemon-not-found"],
)
def test_session_requires_shutdown_after_uncertain_start(
    session: SccacheSession, failure: BaseException | None
) -> None:
    with (
        patch.object(sccache, "client_processes", return_value=[]),
        patch.object(session.commands, "run") as command,
    ):
        command.side_effect = failure
        with pytest.raises(type(failure) if failure else RuntimeError):
            session.start("start", "unused")
        command.side_effect = RuntimeError("stop failed")
        with pytest.raises(RuntimeError, match="stop failed"):
            session.stop("cleanup")
        command.reset_mock(side_effect=True)
        session.stop("retry")
        assert command.call_args.args[0] == [session.binary, "--stop-server"]


def test_session_requires_observed_daemon_absence_before_release(session: SccacheSession) -> None:
    with patch.object(session.commands, "run") as command:
        with patch.object(sccache, "client_processes", side_effect=PermissionError):
            with pytest.raises(PermissionError):
                session.start("start", "unused")
            command.return_value = {"exit_code": 1}
            with pytest.raises(PermissionError):
                session.stop("unknown")
            assert command.call_args.args[0] == [session.binary, "--stop-server"]

        with (
            patch.object(sccache, "client_processes", return_value=[123]),
            patch.object(sccache.time, "monotonic", side_effect=[0, 61]),
            pytest.raises(RuntimeError, match="did not retire"),
        ):
            session.stop("live")

        with patch.object(sccache, "client_processes", side_effect=[[123], []]) as observed:
            session.stop("retiring")
            assert observed.called
            command.side_effect = AssertionError("already retired")
            session.stop("again")


@pytest.mark.skipif(sys.platform != "linux", reason="physical sccache identity uses /proc")
def test_session_retires_live_daemon_after_startup_timeout(session: SccacheSession) -> None:
    process: subprocess.Popen[bytes] | None = None

    def command(
        arguments: list[str], _name: str, *, environment: dict[str, str], **_options: object
    ) -> None:
        nonlocal process
        if arguments == [session.binary, "--start-server"]:
            process = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                env=environment,
                start_new_session=True,
            )
            raise subprocess.TimeoutExpired("startup reply", 1)
        assert arguments == [session.binary, "--stop-server"] and process is not None
        process.terminate()
        process.wait(timeout=5)

    try:
        with patch.object(session.commands, "run", side_effect=command):
            with pytest.raises(subprocess.TimeoutExpired):
                session.start("start", "unused")
            assert process is not None
            assert process.pid in client_processes(str(session.work / "sccache.sock"))
            session.stop("cleanup")
            with pytest.raises(ChildProcessError):
                os.waitpid(process.pid, os.WNOHANG)
    finally:
        if process is not None:
            process.kill()
            process.wait(timeout=5)


def test_stats_wait_for_writes_and_reject_malformed_counters(session: SccacheSession) -> None:
    pending: dict[str, object] = {
        "cache_hits": {"counts": {}},
        "cache_misses": {"counts": {"Rust": 1}},
        "cache_writes": 0,
        "cache_write_errors": 0,
    }
    settled = {**pending, "cache_writes": 1}
    with patch.object(subprocess, "run") as run:
        run.side_effect = [
            Mock(stdout=json.dumps({"stats": stats})) for stats in (pending, settled)
        ]
        assert session.stats("settlement", {}) == {"stats": settled}
        run.side_effect = None
        malformed: list[object] = [None, [], {"stats": []}, {"stats": {}}]
        malformed.append({"stats": {**settled, "cache_hits": {"counts": {"Rust": "1"}}}})
        for value in (True, -1, "0", None, 0.5, 2**63):
            malformed.append({"stats": {**settled, "cache_writes": value}})
        for invalid in malformed:
            run.return_value.stdout = json.dumps(invalid)
            with pytest.raises(RuntimeError, match="invalid sccache statistics"):
                session.stats("invalid", {})
