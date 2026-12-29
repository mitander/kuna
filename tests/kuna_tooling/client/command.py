"""Own transient client command groups through retirement, not the managed sccache daemon."""

import os
import signal
import subprocess
import threading
import time
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from subprocess import Popen
from types import FrameType
from typing import TypedDict


class CommandResult(TypedDict):
    argv: list[str]
    exit_code: int
    seconds: float


@contextmanager
def _register_before_interrupt() -> Generator[None, None, None]:
    # Python delivers SIGINT on the main thread. Deferring its handler here, rather
    # than masking the signal, leaves the executed command's signal mask unchanged.
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    pending = False

    def defer(_signum: int, _frame: FrameType | None) -> None:
        nonlocal pending
        pending = True

    previous = signal.signal(signal.SIGINT, defer)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)
        if pending:
            signal.raise_signal(signal.SIGINT)


def _await_exit(leader_pid: int, timeout_seconds: float) -> None:
    # Leave the leader waitable. Its PID still pins the group identity during retirement.
    deadline = time.monotonic() + timeout_seconds
    while not os.waitid(os.P_PID, leader_pid, os.WEXITED | os.WNOWAIT | os.WNOHANG):
        if time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired("client command", timeout_seconds)
        time.sleep(0.01)


def _group_retired(leader_pid: int) -> bool:
    rows = subprocess.run(
        ["ps", "-A", "-o", "pid=,pgid=,stat="],
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
    ).stdout
    found_leader = False
    for row in rows.splitlines():
        pid, group_id, state = row.split()
        if int(group_id) == leader_pid:
            found_leader |= int(pid) == leader_pid
            if not state.startswith("Z"):
                return False
    if not found_leader:
        raise RuntimeError("cannot observe owned command group leader")
    return True


class ClientCommands:
    def __init__(self, source_root: Path, evidence: Path) -> None:
        self.source_root = source_root.resolve()
        self.evidence = evidence
        self._owned: set[subprocess.Popen[bytes]] = set()

    def _retire(self, process: subprocess.Popen[bytes]) -> None:
        if process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (PermissionError, ProcessLookupError):
                # Darwin may refuse a signal to a group containing only zombies.
                if not _group_retired(process.pid):
                    raise

            deadline = time.monotonic() + 10
            while not _group_retired(process.pid):
                if time.monotonic() >= deadline:
                    raise RuntimeError("command group did not retire")
                time.sleep(0.01)
            process.wait(timeout=5)

        self._owned.remove(process)

    def close(self) -> None:
        with ExitStack() as cleanup:
            for process in self._owned:
                cleanup.callback(self._retire, process)

    def run(
        self,
        arguments: list[str],
        name: str,
        *,
        environment: dict[str, str],
        expect_success: bool = True,
        timeout_seconds: int = 600,
    ) -> CommandResult:
        started_at_seconds = time.monotonic()
        log_path = self.evidence / f"{name}.log"
        with log_path.open("wb") as log:
            process = None
            try:
                with _register_before_interrupt():
                    process = Popen(
                        arguments,
                        cwd=self.source_root,
                        env=environment,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
                    self._owned.add(process)
                _await_exit(process.pid, timeout_seconds)
            finally:
                if process is not None:
                    self._retire(process)

        if process is None or process.returncode is None:
            raise RuntimeError(f"{name} has no settled command status")
        result: CommandResult = {
            "argv": arguments,
            "exit_code": process.returncode,
            "seconds": time.monotonic() - started_at_seconds,
        }
        if expect_success and process.returncode:
            raise RuntimeError(f"{name} exited with status {process.returncode}. Log: {log_path}")
        return result
