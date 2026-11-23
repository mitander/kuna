"""Exercise a real server before termination, without adding runtime profiling controls."""

import json
import signal
import sys

from kuna_tooling.resources import FixtureResources
from kuna_tooling.server import Daemon


def main() -> None:
    termination = sys.argv[1]
    if termination not in ("term", "kill"):
        raise ValueError("expected term or kill")

    with FixtureResources() as resources:
        daemon = Daemon(resources.directory(prefix="kuna-coverage-probe-"))
        resources.callback(daemon.stop)
        daemon.start()
        # Keep the handle for the exit observation: stop reaps it and clears daemon.process.
        process = daemon.process
        if process is None:
            raise RuntimeError("server did not start")

        probe_path = "/rust-ci/v1/.sccache_check"
        body_bytes = b"coverage probe"
        if daemon.request("PUT", probe_path, body_bytes) != (201, b""):
            raise RuntimeError("probe upload failed")
        if daemon.request("GET", probe_path) != (200, body_bytes):
            raise RuntimeError("probe read failed")

        kill_requested = termination == "kill"
        daemon.stop(crash=kill_requested)
        expected_signal = signal.SIGKILL if kill_requested else signal.SIGTERM
        if process.returncode != -expected_signal:
            raise RuntimeError("probe did not exit from the requested signal")

    print(json.dumps({"pid": process.pid, "termination": termination}))


if __name__ == "__main__":
    main()
