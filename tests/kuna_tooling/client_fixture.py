"""Compose client sessions with loopback resources and saved command observations.

Workloads and scenarios own their ordering and acceptance. This fixture knows no
Cargo build or compiler probe. Close it before removing its work and socket roots.
"""

import json
import shutil
import sys
import tempfile
import threading
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from pathlib import Path
from types import TracebackType
from typing import Literal

from kuna_tooling.client_command import ClientCommands
from kuna_tooling.client_records import CommandResult
from kuna_tooling.measurement import write_json
from kuna_tooling.sccache import SccacheSession
from kuna_tooling.server import Daemon, unused_port
from kuna_tooling.trace_proxy import TraceProxy

BACKEND_CAPACITY_BYTES = 1024 * 1048576


class ClientResources:
    """Retire clients before removing their dependent private roots. Single-use context.

    All registered retirements are attempted. If one remains unresolved, every root is retained
    without a garbage-collection finalizer that could silently remove a daemon's shutdown path.
    """

    def __init__(self) -> None:
        self._retirements = ExitStack()
        self._directories = ExitStack()
        self._roots: list[Path] = []
        self._entered = False

    def __enter__(self) -> "ClientResources":
        if self._entered:
            raise RuntimeError("client resource scopes cannot be reused")
        self._entered = True
        return self

    def __exit__(
        self,
        error_type: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> Literal[False]:
        try:
            self._retirements.__exit__(error_type, error, traceback)
        except BaseException:
            print("retained client roots after cleanup failure:", *self._roots, file=sys.stderr)
            raise
        self._directories.__exit__(error_type, error, traceback)
        return False

    def directory(self, *, prefix: str, parent: Path | None = None) -> Path:
        root = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))
        self._roots.append(root)
        self._directories.callback(shutil.rmtree, root)
        return root

    def callback(self, retire: Callable[[], None]) -> None:
        self._retirements.callback(retire)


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
        self.proxy_thread: threading.Thread | None = None
        if mode == "trace":
            self.proxy = TraceProxy(self.backend_port, evidence / "http.jsonl")
            self.proxy_thread = threading.Thread(target=self.proxy.serve_forever, daemon=True)
            try:
                self.proxy_thread.start()
            except BaseException:
                self.proxy.server_close()
                raise
        self.results: list[dict[str, object]] = []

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
        print(name, json.dumps(result), flush=True)

    def _join_proxy(self) -> None:
        if self.proxy_thread is not None:
            self.proxy_thread.join(timeout=10)
            if self.proxy_thread.is_alive():
                raise RuntimeError("fixture proxy thread did not retire")

    def close(self) -> None:
        """Attempt every owned retirement even if another resource fails to stop."""
        with ExitStack() as cleanup:
            if self.proxy:
                cleanup.callback(self._join_proxy)
                cleanup.callback(self.proxy.server_close)
                cleanup.callback(self.proxy.shutdown)
            cleanup.callback(self.stop_backend)
            cleanup.callback(self.session.stop, "cleanup")
