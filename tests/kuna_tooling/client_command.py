"""Own transient client commands and their process-window observations.

Commands get a new process session. Failure retires that group and reaps the
command, not the separately owned sccache daemon included in its measurements.
Coverage and run-phase commands have different lifetimes and do not use this owner.
"""

import os
import resource
import signal
import subprocess
import time
from pathlib import Path

from kuna_tooling.client_records import CommandResult
from kuna_tooling.measurement import (
    ProcessWindowUsage,
    UnavailableProcessUsage,
    process_tree_memory,
    process_usage,
)

PROCESS_SAMPLE_INTERVAL_SECONDS = 0.05


class ClientCommands:
    def __init__(self, source_root: Path, evidence: Path, *, mode: str) -> None:
        self.source_root = source_root.resolve()
        self.evidence = evidence
        self.mode = mode
        # The fixture owns registrations for external processes. Capture their PIDs
        # once per command so a later retirement cannot change attribution.
        self.observed_pids = {"fixture_proxy": os.getpid()}

    def run(
        self,
        arguments: list[str],
        name: str,
        *,
        environment: dict[str, str],
        sccache_pid: int | None = None,
        expect_success: bool = True,
        timeout_seconds: int = 600,
    ) -> CommandResult:
        observed_pids = self.observed_pids.copy()
        if sccache_pid is not None:
            observed_pids["sccache"] = sccache_pid

        process_usage_before = {label: process_usage(pid) for label, pid in observed_pids.items()}
        children_usage_before = resource.getrusage(resource.RUSAGE_CHILDREN)
        command_started_at_seconds = time.monotonic()
        log_path = self.evidence / f"{name}.log"
        peak_tree_rss_bytes = 0
        peak_process_count = 0
        sample_count = 0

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
                while True:
                    tree_root_pids = [process.pid]
                    if sccache_pid is not None:
                        tree_root_pids.append(sccache_pid)
                    tree_memory = process_tree_memory(tree_root_pids)
                    peak_tree_rss_bytes = max(peak_tree_rss_bytes, tree_memory["rss_bytes"])
                    peak_process_count = max(peak_process_count, tree_memory["process_count"])
                    sample_count += 1

                    if time.monotonic() - command_started_at_seconds >= timeout_seconds:
                        raise subprocess.TimeoutExpired(arguments, timeout_seconds)

                    try:
                        process.wait(timeout=PROCESS_SAMPLE_INTERVAL_SECONDS)
                        break
                    except subprocess.TimeoutExpired:
                        continue
            except BaseException:
                # Stop the transient command's group, not just Cargo or its wrapper.
                # The separately managed sccache daemon remains its session's responsibility.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=10)
                raise

        command_elapsed_seconds = time.monotonic() - command_started_at_seconds
        children_usage_after = resource.getrusage(resource.RUSAGE_CHILDREN)
        process_window_usage: dict[str, ProcessWindowUsage | UnavailableProcessUsage] = {}
        for label, pid in observed_pids.items():
            try:
                process_usage_after = process_usage(pid)
            except (FileNotFoundError, ProcessLookupError):
                process_window_usage[label] = {"unavailable": "process exited before final capture"}
            else:
                process_window_usage[label] = {
                    **process_usage_after,
                    "window_cpu_seconds": process_usage_after["cpu_seconds"]
                    - process_usage_before[label]["cpu_seconds"],
                    "cpu_cores_used": (
                        process_usage_after["cpu_seconds"]
                        - process_usage_before[label]["cpu_seconds"]
                    )
                    / command_elapsed_seconds,
                    "window_reaped_children_cpu_seconds": (
                        process_usage_after["reaped_children_cpu_seconds"]
                        - process_usage_before[label]["reaped_children_cpu_seconds"]
                    ),
                }

        result: CommandResult = {
            "argv": arguments,
            "exit_code": process.returncode,
            "seconds": command_elapsed_seconds,
            "mode": self.mode,
            "processes": process_window_usage,
            "client_tree": {
                "sampled_peak_rss_bytes": peak_tree_rss_bytes,
                "peak_process_count": peak_process_count,
                "samples": sample_count,
                "sample_interval_seconds": PROCESS_SAMPLE_INTERVAL_SECONDS,
                "scope": "command and sccache descendants; shared RSS double-counted, short peaks may be missed",
            },
            "command_children_cpu_seconds": (
                children_usage_after.ru_utime
                + children_usage_after.ru_stime
                - children_usage_before.ru_utime
                - children_usage_before.ru_stime
            ),
            "children_lifetime_maxrss_bytes": children_usage_after.ru_maxrss * 1024,
        }

        if expect_success and process.returncode:
            raise RuntimeError(f"{name} failed: {log_path.read_text(errors='replace')[-4000:]}")
        return result
