"""Own a concrete fixture-local sccache session, independent of workloads.

The Unix socket identifies this session's processes. Work and socket roots must be created during
the current fixture process's lifetime, never adopted with a pre-existing daemon. Stop waits for physical
retirement before clearing ownership. Statistics wait for asynchronous cache writes,
not merely for compiler output. Socket identity and client options are selected at
construction. Compiler operations receive copies with local overrides, not a mutable
session baseline. Callers must stop the session before removing its roots.
"""

import json
import os
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path

from kuna_tooling.client_command import ClientCommands
from kuna_tooling.client_records import (
    CommandResult,
    StatisticsSnapshot,
    is_statistics_snapshot,
)


def _process_start_ticks(process: Path) -> int:
    """Read boot-relative start ticks without decoding the opaque command name."""
    try:
        # stat field 22 follows the parenthesized comm and nineteen preceding fields.
        fields = (process / "stat").read_bytes().rsplit(b")", 1)[1].split()
        start_ticks = int(fields[19])
        if start_ticks < 0:
            raise ValueError("negative process start")
        return start_ticks
    except (IndexError, ValueError) as error:
        raise RuntimeError("process observation has invalid start identity") from error


def client_processes(socket_path: str) -> list[int]:
    """Observe current-user clients by their socket marker, failing on unavailable observation.

    Fresh fixture roots cannot belong to processes older than this observer. Unreadable
    candidates born during its lifetime are unknown, not absent. Retry permission failures
    for at most one second, then fail closed. Other users' environments are not read.
    """
    deadline_seconds = time.monotonic() + 1
    while True:
        try:
            return _client_process_inventory(socket_path)
        except PermissionError:
            # Concurrent exec/exit can temporarily deny proc access. A retry must collect
            # the whole inventory again, including UID and birth checks, not assume absence
            # or reuse partial results. Persistent uncertainty must still retain ownership.
            if time.monotonic() >= deadline_seconds:
                raise
            time.sleep(0.01)


def _client_process_inventory(socket_path: str) -> list[int]:
    """Collect one complete observation, discarding it if any candidate is unreadable."""
    proc = Path("/proc")
    (proc / "self/environ").read_bytes()
    observer_start_ticks = _process_start_ticks(proc / "self")
    marker = f"SCCACHE_SERVER_UDS={socket_path}".encode()
    observed_pids: list[int] = []
    for process in proc.iterdir():
        if not process.name.isdecimal():
            continue
        try:
            # Keep same-tick births in scope: the kernel's clock ticks are coarse.
            # Earlier protected host services cannot own this process's fresh socket roots.
            if _process_start_ticks(process) < observer_start_ticks:
                continue
            # Nondumpable processes can have root-owned proc entries. The status record's
            # real UID, not directory ownership, identifies this user's possible daemons.
            # Only the ASCII UID record is interpreted. Names can contain non-UTF-8 bytes.
            uid_fields = next(
                (
                    line.split()[1:]
                    for line in (process / "status").read_bytes().splitlines()
                    if line.startswith(b"Uid:")
                ),
                None,
            )
            if uid_fields is None or len(uid_fields) != 4:
                raise RuntimeError("process observation is missing its UID inventory")
            if int(uid_fields[0]) != os.getuid():
                continue
            if marker in (process / "environ").read_bytes().split(b"\0"):
                observed_pids.append(int(process.name))
        except (FileNotFoundError, ProcessLookupError):
            continue
    return sorted(observed_pids)


class SccacheSession:
    def __init__(
        self,
        work: Path,
        commands: ClientCommands,
        *,
        socket_path: Path | None = None,
        webdav_credentials: tuple[str, str] | None = None,
        webdav_read_only: bool = False,
        tls_ca: Path | None = None,
    ) -> None:
        self.commands = commands
        self._needs_stop = False
        self.binary = os.environ["SCCACHE_BINARY"]
        if Path(self.binary).stem.lower() != "sccache":
            raise ValueError(
                "SCCACHE_BINARY must be named sccache; renaming activates compiler-wrapper mode"
            )

        self._socket_path = str(socket_path if socket_path is not None else work / "sccache.sock")
        self._environment = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("SCCACHE_")
            and key
            not in {
                "RUSTC_WRAPPER",
                "RUSTC_WORKSPACE_WRAPPER",
                "RUSTFLAGS",
                "CARGO_ENCODED_RUSTFLAGS",
            }
        }
        self._environment.update(
            SCCACHE_SERVER_UDS=self._socket_path,
            SCCACHE_CONF=str(work / "sccache.toml"),
            SCCACHE_CACHED_CONF=str(work / "cached-config"),
            SCCACHE_DIR=str(work / "disk-cache"),
            SCCACHE_CACHE_SIZE="1G",
            SCCACHE_IDLE_TIMEOUT="0",
        )
        if webdav_credentials is not None:
            username, password = webdav_credentials
            self._environment.update(
                SCCACHE_WEBDAV_USERNAME=username,
                SCCACHE_WEBDAV_PASSWORD=password,
            )
        if webdav_read_only:
            self._environment["SCCACHE_WEBDAV_RW_MODE"] = "READ_ONLY"
        if tls_ca is not None:
            self._environment["SSL_CERT_FILE"] = str(tls_ca.resolve())
        (work / "sccache.toml").write_text("")

    def environment(self, overrides: Mapping[str, str] | None = None) -> dict[str, str]:
        """Copy the baseline with operation-local compiler settings, never session configuration."""
        if overrides and any(name.startswith("SCCACHE_") for name in overrides):
            raise ValueError("sccache configuration belongs to session construction")
        return {**self._environment, **(overrides or {})}

    def command(
        self,
        arguments: list[str],
        name: str,
        *,
        environment: dict[str, str] | None = None,
        expect_success: bool = True,
        timeout_seconds: int = 600,
    ) -> CommandResult:
        """Run a transient command without transferring ownership of the managed daemon."""
        return self.commands.run(
            arguments,
            name,
            environment=environment or self.environment(),
            expect_success=expect_success,
            timeout_seconds=timeout_seconds,
        )

    def cache_environment(
        self, endpoint: str, overrides: Mapping[str, str] | None = None
    ) -> dict[str, str]:
        environment = self.environment(overrides)
        environment.update(
            SCCACHE_WEBDAV_ENDPOINT=endpoint,
            SCCACHE_WEBDAV_KEY_PREFIX="rust-ci/v1",
        )
        return environment

    def start(
        self,
        name: str,
        endpoint: str,
        *,
        overrides: Mapping[str, str] | None = None,
        expect_success: bool = True,
    ) -> CommandResult:
        """Own cleanup before issuing startup, including failed or interrupted commands.

        A command failure does not prove that its separately managed daemon failed to start.
        The caller must stop this session before removing its roots, even when startup raises.
        """
        environment = self.cache_environment(endpoint, overrides)
        self._needs_stop = True
        result = self.command(
            [self.binary, "--start-server"],
            name,
            environment=environment,
            expect_success=expect_success,
        )
        if result["exit_code"] == 0 and not client_processes(self._socket_path):
            raise RuntimeError("cannot observe this fixture's sccache process")
        return result

    def stop(self, phase: str) -> None:
        """Prove physical absence before clearing ownership, retaining it after failures."""
        if self._needs_stop:
            # Attempt shutdown even when startup could not be observed. A nonzero command
            # can mean no server, but only the independent inventory can settle ownership.
            self.command(
                [self.binary, "--stop-server"],
                phase + "-stop",
                timeout_seconds=60,
                expect_success=False,
            )
            retirement_deadline_seconds = time.monotonic() + 60
            while client_processes(self._socket_path):
                if time.monotonic() >= retirement_deadline_seconds:
                    raise RuntimeError(f"{phase}: fixture-owned client processes did not retire")
                time.sleep(0.01)
            self._needs_stop = False

    def stats(
        self, name: str, environment: dict[str, str], *, successful_compilation: bool = False
    ) -> StatisticsSnapshot:
        # Cache writes finish asynchronously after compiler output reaches the client.
        for _ in range(100):
            stats_command = subprocess.run(
                [self.binary, "--show-stats", "--stats-format", "json"],
                env=environment,
                capture_output=True,
                check=True,
                timeout=20,
            )

            snapshot: object = json.loads(stats_command.stdout)
            if not is_statistics_snapshot(snapshot):
                raise RuntimeError(f"{name}: invalid sccache statistics")

            cache_counters = snapshot["stats"]
            cache_miss_count = sum(cache_counters["cache_misses"]["counts"].values())
            settled_miss_count = (
                cache_counters["cache_writes"] + cache_counters["cache_write_errors"]
            )
            if not successful_compilation:
                settled_miss_count += cache_counters["compile_fails"]
            if settled_miss_count >= cache_miss_count:
                return snapshot
            time.sleep(0.1)
        raise RuntimeError(f"{name}: cache writes did not settle")
