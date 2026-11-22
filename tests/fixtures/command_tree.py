"""Keep a parent and SIGTERM-resistant child alive for command-group retirement tests."""

import argparse
import os
import signal
import subprocess
import sys
import time
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("parent", "child"))
    parser.add_argument("pid_record", type=Path, nargs="?")
    parser.add_argument("--exit-status", type=int)
    arguments = parser.parse_args()

    if arguments.mode == "child":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        if isinstance(arguments.pid_record, Path):
            ready = arguments.pid_record.with_suffix(".ready")
            ready.touch()
            deadline = time.monotonic() + 10
            while not arguments.pid_record.with_suffix(".release").exists():
                if time.monotonic() >= deadline:
                    return
                time.sleep(0.01)
            arguments.pid_record.with_suffix(".witness").touch()
        else:
            time.sleep(30)
        return

    pid_record = arguments.pid_record
    if not isinstance(pid_record, Path):
        parser.error("parent mode requires a PID record path")
    # The command owner must retire this entire group. The child deliberately outlives SIGTERM.
    command = [sys.executable, str(Path(__file__).resolve()), "child"]
    if arguments.exit_status is not None:
        command.append(str(pid_record))
    child = subprocess.Popen(command)
    pid_record.write_text(f"{os.getpid()} {child.pid}")
    if arguments.exit_status is not None:
        deadline = time.monotonic() + 5
        while not pid_record.with_suffix(".ready").exists():
            if time.monotonic() >= deadline:
                raise RuntimeError("child did not reach witness barrier")
            time.sleep(0.01)
        raise SystemExit(arguments.exit_status)
    time.sleep(30)


if __name__ == "__main__":
    main()
