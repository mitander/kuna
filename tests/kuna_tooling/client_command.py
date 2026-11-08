"""Own transient client commands, their logs and command-tree retirement.

Each command gets a new process session. Failure kills that group and reaps its
leader, not the separately managed sccache daemon. The session owns that daemon's
explicit shutdown and physical retirement. Client resource sampling is not a gate.
"""

import os
import signal
import subprocess
import time
from pathlib import Path

from kuna_tooling.client_records import CommandResult


class ClientCommands:
    def __init__(self, source_root: Path, evidence: Path) -> None:
        self.source_root = source_root.resolve()
        self.evidence = evidence

    def run(
        self,
        arguments: list[str],
        name: str,
        *,
        environment: dict[str, str],
        expect_success: bool = True,
        timeout_seconds: int = 600,
    ) -> CommandResult:
        started = time.monotonic()
        log_path = self.evidence / f"{name}.log"
        with log_path.open("wb") as log:
            process = subprocess.Popen(
                arguments,
                cwd=self.source_root,
                env=environment,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                process.wait(timeout=timeout_seconds)
            except BaseException:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=10)
                raise

        result: CommandResult = {
            "argv": arguments,
            "exit_code": process.returncode,
            "seconds": time.monotonic() - started,
        }
        if expect_success and process.returncode:
            raise RuntimeError(f"{name} failed: {log_path.read_text(errors='replace')[-4000:]}")
        return result
