"""Own a concrete fixture-local sccache session, independent of workloads.

The Unix socket identifies this session's processes. Stop waits for physical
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


def client_processes(socket_path: str) -> list[int]:
    """Observe live client processes by their fixture-owned Unix-socket environment."""
    marker = f"SCCACHE_SERVER_UDS={socket_path}".encode()
    observed_pids: list[int] = []
    for path in Path("/proc").glob("[0-9]*/environ"):
        try:
            if marker in path.read_bytes().split(b"\0"):
                observed_pids.append(int(path.parent.name))
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
    return sorted(observed_pids)


class SccacheSession:
    def __init__(
        self,
        work: Path,
        commands: ClientCommands,
        *,
        socket_path: Path | None = None,
        skip_cache_check: bool = False,
        read_timeout_seconds: int | None = None,
        webdav_credentials: tuple[str, str] | None = None,
        webdav_read_only: bool = False,
        tls_ca: Path | None = None,
    ) -> None:
        if read_timeout_seconds is not None and (
            type(read_timeout_seconds) is not int or read_timeout_seconds <= 0
        ):
            raise ValueError("cache read timeout must be a positive integer")
        self.commands = commands
        self.pid: int | None = None
        self.is_active = False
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
        if skip_cache_check:
            self._environment["SCCACHE_SKIP_CACHE_CHECK"] = "1"
        if read_timeout_seconds is not None:
            self._environment["SCCACHE_CACHE_READ_TIMEOUT_SECS"] = str(read_timeout_seconds)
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
        """Attribute this window to the currently owned daemon as well as the command."""
        return self.commands.run(
            arguments,
            name,
            environment=environment or self.environment(),
            sccache_pid=self.pid,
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
        self, phase: str, endpoint: str | None, *, overrides: Mapping[str, str] | None = None
    ) -> dict[str, str]:
        """Start WebDAV at endpoint, or the fixture-local disk cache when endpoint is None."""
        environment = (
            self.cache_environment(endpoint, overrides)
            if endpoint is not None
            else self.environment(overrides)
        )
        self.command([self.binary, "--start-server"], phase + "-start", environment=environment)
        self.is_active = True
        observed_pids = client_processes(self._socket_path)
        self.pid = observed_pids[0] if observed_pids else None
        if self.pid is None:
            raise RuntimeError("cannot observe this fixture's sccache process")
        return environment

    def stop(self, phase: str) -> None:
        if self.is_active:
            self.command([self.binary, "--stop-server"], phase + "-stop", timeout_seconds=60)
            retirement_deadline_seconds = time.monotonic() + 60
            while client_processes(self._socket_path):
                if time.monotonic() >= retirement_deadline_seconds:
                    raise RuntimeError(f"{phase}: fixture-owned client processes did not retire")
                time.sleep(0.01)
            self.is_active = False
            self.pid = None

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
