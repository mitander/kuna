"""Independent post-stop observations. Real systemd and socket pins need the installed trial."""

import os
import sys
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock

import pytest

from config import check_stopped as check


def _show(*args: str) -> str:
    if args[0] == "/usr/bin/ss":
        return ""
    return f"Id={args[-1]}\nLoadState=loaded\nMainPID=0\nActiveState=inactive\nInvocationID=\nControlGroup=\n"


@pytest.fixture
def stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[check.Session]:
    runtime, private, store, proc, groups = (
        tmp_path / name for name in ("runtime", "private", "store", "proc", "slice")
    )
    for path in (runtime, private, store, proc, groups):
        path.mkdir()
    monkeypatch.setattr(check, "PROC", proc)
    monkeypatch.setattr(check, "SLICE", groups)
    monkeypatch.setattr(check, "PRIVATE", private)
    monkeypatch.setattr(check, "RUNTIME", runtime)
    monkeypatch.setattr(check, "host_view", Mock())
    monkeypatch.setattr(check, "command", _show)
    (groups / "cgroup.controllers").touch()
    (proc / "locks").touch()
    (proc / "net").mkdir()
    (proc / "net/unix").write_text("Num RefCount Protocol Flags Type St Inode Path\n")
    for table in ("tcp", "tcp6"):
        (proc / "net" / table).write_text(
            "sl local_address rem_address st tx_queue rx_queue tr tm->when retrnsmt uid timeout inode\n"
        )
    for pid in (1, 352, os.getpid()):
        task = proc / str(pid) / "task" / str(pid)
        (task / "fd").mkdir(parents=True)
        (task / "maps").touch()
        for name in ("cwd", "root"):
            (task / name).symlink_to(tmp_path)
        (proc / str(pid) / "status").write_text("Uid:\t0 0 0 0\nPPid:\t0\n")
    (store / "probe").write_bytes(b"retained")
    live = {
        name: check.Unit(i, f"{i:032x}", f"/system.slice/{name}")
        for i, name in enumerate(
            ("kuna.service", "kuna-proxy.service", "kuna-verifier.service"), start=21
        )
    }
    with ExitStack() as stack:
        pins: dict[Path, int] = {}
        for path in (
            store,
            runtime / "data.sock",
            runtime / "operator.sock",
            private / "check.sock",
        ):
            if path != store:
                path.touch()
            pins[path] = os.open(path, os.O_RDONLY)
            stack.callback(os.close, pins[path])
        entries = {
            path: path.lstat()
            for parent in (runtime, private)
            for path in (parent, *parent.iterdir())
        }
        yield check.Session(store, live, dict.fromkeys(live, 500), pins, entries)


def test_independent_holder_blocks_after_empty_groups_without_lock(stopped: check.Session) -> None:
    group = check.SLICE / "kuna.service"
    group.mkdir()
    (group / "cgroup.events").write_text("populated 0\nfrozen 0\n")
    holder = check.PROC / "352/task/352/fd/8"
    holder.symlink_to(stopped.store)
    with pytest.raises(check.Blocked, match="PID 352 TID 352 fd/8 holds store"):
        stopped.stopped()
    holder.unlink()
    stopped.stopped()
    for path, meta in stopped.entries.items():
        assert path.lstat() == meta
    assert (stopped.store / "probe").read_bytes() == b"retained"


def test_descendant_and_failed_observations_are_not_absence(stopped: check.Session) -> None:
    group = check.SLICE / "kuna-proxy.service"
    group.mkdir()
    events = group / "cgroup.events"
    with pytest.raises(FileNotFoundError):
        stopped.stopped()
    events.write_text("populated 1\n")
    with pytest.raises(check.Blocked, match="live descendants"):
        stopped.stopped()
    events.write_text("populated 0\n")
    (check.PROC / "352/task/352/fd").rmdir()
    with pytest.raises(FileNotFoundError):
        stopped.stopped()


@pytest.mark.parametrize(
    "status",
    [
        pytest.param("Uid:\nPPid: 0\n", id="empty-uids"),
        pytest.param("Uid: 0\nPPid: 0\n", id="partial-uids"),
        pytest.param("PPid: 0\nUid: 0 0 0 50", id="truncated-service-uid"),
        pytest.param("Uid: 500 500 500 500\nUid: 0 0 0 0\nPPid: 0\n", id="duplicate-uids"),
        pytest.param("Uid: 0 0 0 0\n", id="missing-parent"),
        pytest.param("Uid: 0 0 0 0\nPPid: 21\nPPid: 0\n", id="duplicate-parent"),
    ],
)
def test_ambiguous_process_identity_is_incomplete(stopped: check.Session, status: str) -> None:
    (check.PROC / "352/status").write_text(status)
    with pytest.raises(check.Incomplete, match="352/status"):
        stopped.stopped()


@pytest.mark.parametrize(
    "property", ["MainPID=", "InvocationID=" + "b" * 32, "LoadState=not-found"]
)
def test_unknown_or_stale_unit_refused(
    stopped: check.Session, monkeypatch: pytest.MonkeyPatch, property: str
) -> None:
    key = property.split("=")[0]

    def stale(*args: str) -> str:
        return "\n".join(
            property if row.startswith(key + "=") else row for row in _show(*args).splitlines()
        )

    monkeypatch.setattr(check, "command", stale)
    with pytest.raises(check.Incomplete):
        stopped.stopped()


def test_contradiction_ends_session_before_another_check(
    stopped: check.Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    responses = Mock(side_effect=["check", "check"])
    monkeypatch.setattr("builtins.input", responses)
    monkeypatch.setattr(
        sys, "argv", ["check", "--store", str(stopped.store), "--backend-pid", "21"]
    )
    monkeypatch.setattr(check, "capture", Mock(return_value=stopped))
    info = Mock(
        side_effect=[
            _show("kuna-proxy.service").replace("InvocationID=", "InvocationID=" + "d" * 32)
        ]
    )
    monkeypatch.setattr(check, "command", info)
    assert check.main() == 2
    responses.assert_called_once()


def test_replaced_socket_preserves_every_name(stopped: check.Session) -> None:
    socket = check.PRIVATE / "check.sock"
    socket.unlink()
    socket.write_bytes(b"foreign")
    with pytest.raises(check.Incomplete, match="replaced"):
        stopped.stopped()
    assert socket.read_bytes() == b"foreign"
    assert sorted(os.listdir(check.RUNTIME)) == ["data.sock", "operator.sock"]


def test_locks_and_competing_binds_block(
    stopped: check.Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    meta = stopped.store.stat()
    dev = f"{os.major(meta.st_dev):02x}:{os.minor(meta.st_dev):02x}"
    locks = check.PROC / "locks"
    locks.write_text(f"7: FLOCK ADVISORY WRITE 352 {dev}:{meta.st_ino} 0 EOF\n")
    with pytest.raises(check.Blocked, match=r"lock.*352"):
        stopped.stopped()
    locks.write_text("")
    tcp = check.PROC / "net/tcp"
    header = tcp.read_text()
    tcp.write_text(header + "0: 00000000:480B 00000000:0000 0A 0:0 00:0 0 0 0 71\n")
    with pytest.raises(check.Blocked, match="TCP port 18443"):
        stopped.stopped()
    tcp.write_text(header)

    def bound(*args: str) -> str:
        return "bound" if args[0].endswith("ss") else _show(*args)

    monkeypatch.setattr(check, "command", bound)
    with pytest.raises(check.Blocked, match="bound inactive"):
        stopped.stopped()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux task descriptors")
def test_proc_scan_finds_real_unlocked_directory(tmp_path: Path) -> None:
    pid = os.getpid()
    task = Path(f"/proc/{pid}/task/{pid}")
    meta = tmp_path.stat()
    files = {(meta.st_dev, meta.st_ino)}
    holder = os.open(tmp_path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        with pytest.raises(check.Blocked, match=f"fd/{holder} holds store"):
            check.check_task(task, tmp_path, files, set(), None, {}, set())
    finally:
        os.close(holder)
    check.check_task(task, tmp_path, files, set(), None, {}, set())
