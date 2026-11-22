"""Compose client sessions with loopback resources and saved command observations.

Workloads and scenarios own their ordering and acceptance. This fixture knows no
Cargo build or compiler probe. Close it before removing its work and socket roots.
"""

from collections.abc import Mapping
from contextlib import ExitStack
from pathlib import Path

from kuna_tooling.client_command import ClientCommands
from kuna_tooling.client_records import CommandResult
from kuna_tooling.measurement import write_json
from kuna_tooling.sccache import SccacheSession
from kuna_tooling.server import Daemon, unused_port
from kuna_tooling.trace_proxy import TraceProxy

BACKEND_CAPACITY_BYTES = 1024 * 1048576


class ClientFixture:
    def __init__(
        self,
        work: Path,
        evidence: Path,
        *,
        mode: str = "trace",
        source_root: Path | None = None,
        backend_port: int | None = None,
        socket_path: Path | None = None,
        cache_endpoint: str | None = None,
        webdav_credentials: tuple[str, str] | None = None,
        webdav_read_only: bool = False,
        tls_ca: Path | None = None,
        backend_socket: Path | None = None,
        backend_operator_socket: Path | None = None,
    ) -> None:
        if backend_socket is not None and (mode != "direct" or backend_port is not None):
            raise ValueError("Unix backends require direct mode and no TCP destination")
        self._backend_socket = backend_socket
        self._backend_operator_socket = backend_operator_socket
        self.source_root = (source_root or Path.cwd()).resolve()
        self.mode = mode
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
        self._backend_port = backend_port if backend_port is not None else unused_port()
        self.daemon: Daemon | None = None
        self.proxy: TraceProxy | None = None
        self.results: list[dict[str, object]] = []

    def start(self) -> None:
        """Start the observed route only after the caller owns close, including partial startup."""
        if self.mode == "trace":
            if self.proxy is not None:
                raise RuntimeError("client trace route is already acquired")
            self.proxy = TraceProxy(self.backend_port, self.evidence / "http.jsonl")
            self.proxy.start()

    @property
    def backend_port(self) -> int:
        """The destination chosen before either the proxy or backend starts."""
        return self._backend_port

    def start_backend(
        self, root_name: str, *, capacity_bytes: int = BACKEND_CAPACITY_BYTES
    ) -> None:
        cache_root = self.work / root_name
        cache_root.mkdir(mode=0o700, exist_ok=True)
        self.daemon = Daemon(
            cache_root,
            disk_bytes_max=capacity_bytes,
            unix_socket=self._backend_socket,
            operator_socket=self._backend_operator_socket,
        )
        self.daemon.port = self.backend_port
        self.daemon.start()
        if self.daemon.process is None:
            raise RuntimeError("backend is not running")

    def stop_backend(self) -> None:
        if self.daemon is not None:
            self.daemon.stop(crash=True, remove_socket=self._backend_socket is not None)
            self.daemon = None

    def cache_endpoint(self) -> str:
        """Selected gateway, or the existing direct/trace destination. Fixed for this session."""
        if self.mode == "trace" and self.proxy is None:
            raise RuntimeError("start the trace fixture before selecting its endpoint")
        return self._cache_endpoint or (
            f"http://127.0.0.1:{self.proxy.server_port if self.proxy else self.backend_port}"
        )

    def cache_environment(self, overrides: Mapping[str, str] | None = None) -> dict[str, str]:
        return self.session.cache_environment(self.cache_endpoint(), overrides)

    def start_cache(
        self, phase: str, *, overrides: Mapping[str, str] | None = None
    ) -> dict[str, str]:
        if self.proxy:
            self.proxy.phase = phase + "-startup"
        endpoint = self.cache_endpoint()
        self.session.start(phase + "-start", endpoint, overrides=overrides)
        if self.proxy:
            self.proxy.phase = phase
        return self.session.cache_environment(endpoint, overrides)

    def save_result(self, name: str, result: CommandResult) -> None:
        self.results.append({"name": name, **result})
        write_json(self.evidence / "results.json", self.results)
        # Arguments and tool-supplied statistics belong only in the redacted evidence tree.
        print(f"{name}: exit {result['exit_code']}", flush=True)

    def close(self) -> None:
        """Attempt every owned retirement even if another resource fails to stop."""
        with ExitStack() as cleanup:
            cleanup.callback(self.commands.close)
            if self.proxy:
                cleanup.callback(self.proxy.stop)
            cleanup.callback(self.stop_backend)
            cleanup.callback(self.session.stop, "cleanup")
