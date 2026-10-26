"""Exercise a real server before termination, without adding runtime profiling controls."""

import json
import signal
import sys
import tempfile
from pathlib import Path

from kuna_tooling.server import Daemon


def main() -> None:
    termination = sys.argv[1]
    if termination not in ("term", "kill"):
        raise ValueError("expected term or kill")

    with tempfile.TemporaryDirectory(prefix="kuna-coverage-probe-") as directory:
        daemon = Daemon(Path(directory))
        try:
            daemon.start()
            process = daemon.process
            if process is None:
                raise RuntimeError("server did not start")
            if daemon.request("PUT", "/rust-ci/v1/.sccache_check", b"coverage probe") != (201, b""):
                raise RuntimeError("probe upload failed")
            if daemon.request("GET", "/rust-ci/v1/.sccache_check") != (200, b"coverage probe"):
                raise RuntimeError("probe read failed")
            daemon.stop(crash=termination == "kill")
            expected_signal = signal.SIGKILL if termination == "kill" else signal.SIGTERM
            if process.returncode != -expected_signal:
                raise RuntimeError("probe did not exit from the requested signal")
            print(json.dumps({"pid": process.pid, "termination": termination}))
        finally:
            daemon.stop()


if __name__ == "__main__":
    main()
