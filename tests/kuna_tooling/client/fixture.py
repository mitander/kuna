"""Compose client sessions with loopback resources and saved command observations.

Workloads and scenarios own their ordering and acceptance. This fixture knows no
Cargo build or compiler probe. Close it before removing its work and socket roots.
"""

import sys
from collections.abc import Mapping
from contextlib import ExitStack
from pathlib import Path

from kuna_tooling.client.command import ClientCommands
from kuna_tooling.client.records import CommandResult
from kuna_tooling.client.sccache import SccacheSession
from kuna_tooling.measurement import write_json
from kuna_tooling.terminal import event
from kuna_tooling.trace_proxy import TraceProxy


class ClientFixture:
    def __init__(
        self,
        work: Path,
        evidence: Path,
        *,
        source_root: Path | None = None,
        socket_path: Path | None = None,
        cache_endpoint: str | None = None,
        webdav_credentials: tuple[str, str] | None = None,
        webdav_read_only: bool = False,
        tls_ca: Path | None = None,
    ) -> None:
        self.source_root = (source_root or Path.cwd()).resolve()
        self.work = work
        self.evidence = evidence
        self.commands = ClientCommands(self.source_root, evidence)
        self.session = SccacheSession(
            work,
            self.commands,
            socket_path=socket_path,
            webdav_credentials=webdav_credentials,
            webdav_read_only=webdav_read_only,
            tls_ca=tls_ca,
        )
        self._cache_endpoint = cache_endpoint
        self.proxy: TraceProxy | None = None
        self.results: list[dict[str, object]] = []

    def start_trace(self, backend_port: int) -> None:
        """Start only after the caller owns close, including partial startup."""
        if self._cache_endpoint is not None or self.proxy is not None:
            raise RuntimeError("client route already selected")
        self.proxy = TraceProxy(backend_port, self.evidence / "http.jsonl")
        self.proxy.start()
        self._cache_endpoint = f"http://127.0.0.1:{self.proxy.server_port}"

    @property
    def cache_endpoint(self) -> str:
        if self._cache_endpoint is None:
            raise RuntimeError("no cache endpoint selected")
        return self._cache_endpoint

    def start_cache(
        self, phase: str, *, overrides: Mapping[str, str] | None = None
    ) -> dict[str, str]:
        """Trace startup separately from the cache traffic of the operation it serves."""
        if self.proxy:
            self.proxy.phase = phase + "-startup"
        endpoint = self.cache_endpoint
        self.session.start(phase + "-start", endpoint, overrides=overrides)

        if self.proxy:
            self.proxy.phase = phase
        return self.session.cache_environment(endpoint, overrides)

    def save_result(self, name: str, result: CommandResult) -> None:
        self.results.append({"name": name, **result})
        write_json(self.evidence / "results.json", self.results)
        # Arguments and tool-supplied statistics belong only in the redacted evidence tree.
        event(sys.stdout, "saved", name, f"exit {result['exit_code']}")

    def close(self) -> None:
        """Attempt every owned retirement even if another resource fails to stop."""
        # Session shutdown uses the command owner, which closes last.
        with ExitStack() as cleanup:
            cleanup.callback(self.commands.close)
            if self.proxy:
                cleanup.callback(self.proxy.stop)
            cleanup.callback(self.session.stop, "cleanup")
