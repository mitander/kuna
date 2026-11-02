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
    arguments = parser.parse_args()

    if arguments.mode == "child":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        time.sleep(30)
        return

    pid_record = arguments.pid_record
    if not isinstance(pid_record, Path):
        parser.error("parent mode requires a PID record path")
    # The command owner must retire this entire group. The child deliberately outlives SIGTERM.
    child = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "child"])
    pid_record.write_text(f"{os.getpid()} {child.pid}")
    time.sleep(30)


if __name__ == "__main__":
    main()
