"""Compose client sessions with loopback resources and saved command observations.

Workloads and scenarios own their ordering and acceptance. This fixture knows no
Cargo build or compiler probe. Close it before removing its work and socket roots.
"""

import json
import threading
from collections.abc import Mapping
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
        proxy: TraceProxy | None = None,
        backend_port: int | None = None,
        socket_path: Path | None = None,
        skip_cache_check: bool = False,
        read_timeout_seconds: int | None = None,
        cache_endpoint: str | None = None,
        webdav_credentials: tuple[str, str] | None = None,
        webdav_read_only: bool = False,
        tls_ca: Path | None = None,
        backend_socket: Path | None = None,
        backend_operator_socket: Path | None = None,
    ) -> None:
        """Own the supplied proxy after construction succeeds, including its serving thread.

        The caller retains cleanup responsibility for a supplied proxy if construction fails.
        """
        if backend_socket is not None and (
            proxy is not None or mode != "direct" or backend_port is not None
        ):
            raise ValueError("Unix backends require direct mode and no TCP destination")
        self._backend_socket = backend_socket
        self._backend_operator_socket = backend_operator_socket
        if proxy is not None and mode != "trace":
            raise ValueError("a supplied trace proxy requires trace mode")
        if proxy is not None and backend_port is not None and proxy.backend_port != backend_port:
            raise ValueError("supplied proxy and backend destination differ")
        self.source_root = (source_root or Path.cwd()).resolve()
        self.mode = mode
        self.work = work
        self.evidence = evidence
        self.commands = ClientCommands(self.source_root, evidence, mode=mode)
        self.session = SccacheSession(
            work,
            self.commands,
            socket_path=socket_path,
            skip_cache_check=skip_cache_check,
            read_timeout_seconds=read_timeout_seconds,
            webdav_credentials=webdav_credentials,
            webdav_read_only=webdav_read_only,
            tls_ca=tls_ca,
        )
        self._cache_endpoint = cache_endpoint
        if proxy is not None:
            self._backend_port = proxy.backend_port
        elif backend_port is not None:
            self._backend_port = backend_port
        else:
            self._backend_port = unused_port()
        self.daemon: Daemon | None = None
        self.proxy = proxy
        self.proxy_thread: threading.Thread | None = None
        if mode == "trace":
            if self.proxy is None:
                self.proxy = TraceProxy(self.backend_port, evidence / "http.jsonl")
            self.proxy_thread = threading.Thread(target=self.proxy.serve_forever, daemon=True)
            self.proxy_thread.start()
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
        self.commands.observed_pids["server"] = self.daemon.process.pid

    def stop_backend(self) -> None:
        if self.daemon is not None:
            self.daemon.stop(crash=True, remove_socket=self._backend_socket is not None)
            self.daemon = None
            self.commands.observed_pids.pop("server", None)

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
        environment = self.session.start(
            phase,
            self.cache_endpoint(),
            overrides=overrides,
        )
        if self.proxy:
            self.proxy.phase = phase
        return environment

    def save_result(self, name: str, result: CommandResult) -> None:
        if self.proxy:
            phase_records = [record for record in self.proxy.records if record["phase"] == name]
            put_records = [record for record in phase_records if record["method"] == "PUT"]
            put_size_counts: dict[str, int] = {}
            for record in put_records:
                request_bytes_key = str(record["request_bytes"])
                put_size_counts[request_bytes_key] = put_size_counts.get(request_bytes_key, 0) + 1

            cache_paths = {
                record["path"] for record in phase_records if record["method"] in {"GET", "PUT"}
            }
            uploaded_paths = {record["path"] for record in put_records}
            result["trace_workload"] = {
                "unique_keys": len(cache_paths),
                "put_size_distribution": put_size_counts,
                "put_body_bytes": sum(record["request_bytes"] for record in put_records),
                "unique_put_keys": len(uploaded_paths),
                "repeated_puts": len(put_records) - len(uploaded_paths),
                "get_misses": sum(
                    record.get("status") == 404
                    for record in phase_records
                    if record["method"] == "GET"
                ),
                "observer": "proxy records, not candidate counters; includes client probe",
            }

        self.results.append({"name": name, **result})
        write_json(self.evidence / "results.json", self.results)
        print(name, json.dumps(result), flush=True)

    def close(self) -> None:
        try:
            self.session.stop("cleanup")
        finally:
            self.stop_backend()
            if self.proxy:
                self.proxy.shutdown()
                self.proxy.server_close()
                if self.proxy_thread is not None:
                    self.proxy_thread.join(timeout=10)
