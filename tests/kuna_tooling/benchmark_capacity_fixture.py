"""Protected requests and owned fixtures for the sustained capacity trial."""

import concurrent.futures
import hashlib
import http.client
import json
import signal
import threading
import time
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from types import FrameType
from typing import Protocol, TypedDict

from kuna_tooling.benchmark_workload import (
    ExpectedValue,
    response_outcome,
)
from kuna_tooling.evidence_json import object_record
from kuna_tooling.http_wire import request_with_deadline
from kuna_tooling.measurement import store_snapshot
from kuna_tooling.protected_access import ProtectedNginx
from kuna_tooling.resources import FixtureResources
from kuna_tooling.server import Daemon, UnixHTTPConnection, object_path


@dataclass(frozen=True)
class Value:
    index: int
    size_bytes: int
    version: int = 0

    @property
    def key(self) -> str:
        return hashlib.sha256(f"standalone-v1/{self.index}".encode()).hexdigest()

    def payload(self) -> bytes:
        return hashlib.shake_256(f"standalone-v1/{self.index}/{self.version}".encode()).digest(
            self.size_bytes
        )


class Operation(TypedDict):
    phase: str
    method: str
    key: str
    version: int
    body_bytes: int
    status: int | None
    request_sha256: str | None
    response_bytes: int | None
    response_sha256: str | None
    outcome: str
    elapsed_ms: float


def inspection(daemon: Daemon, slot: int = 0) -> dict[str, object]:
    if daemon.operator_socket is None:
        raise RuntimeError("capacity trial requires the separate operator socket")
    connection = UnixHTTPConnection(daemon.operator_socket)
    try:
        connection.request("GET", f"/_inspect?slot={slot}")
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError("capacity inspection failed")
        record = object_record(json.loads(response.read(65537)))
        if daemon.process is None or record["process_id"] != daemon.process.pid:
            raise RuntimeError("inspection did not identify the owned daemon")
        return record
    finally:
        connection.close()


def require_store(root: Path, expected: dict[str, Value]) -> dict[str, object]:
    snapshot = store_snapshot(root)
    for key, stored in snapshot["objects"].items():
        value = expected.get(key)
        if value is None or stored != {
            "body_bytes": value.size_bytes,
            "sha256": hashlib.sha256(value.payload()).hexdigest(),
        }:
            raise RuntimeError("capacity physical store differs from independently expected bytes")
    return dict(snapshot)


class ProtectedRoute(Protocol):
    def authorization(self, role: str) -> str: ...

    def connection(self, *, operator: bool = False) -> http.client.HTTPConnection: ...


@contextmanager
def _register_before_interrupt() -> Generator[None, None, None]:
    # ThreadPoolExecutor starts a thread before registering it for shutdown. Don't
    # let the campaign alarm or Ctrl-C unwind that interval on the Python main thread.
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    pending: list[int] = []

    def defer(signum: int, _frame: FrameType | None) -> None:
        pending.append(signum)

    try:
        with ExitStack() as restore:
            for signum in (signal.SIGALRM, signal.SIGINT):
                previous = signal.getsignal(signum)
                if callable(previous):
                    restore.callback(signal.signal, signum, previous)
                    signal.signal(signum, defer)
            yield
    finally:
        for signum in pending:
            signal.raise_signal(signum)


class Window:
    def __init__(
        self,
        proxy: ProtectedRoute,
        phase: str,
        campaign_deadline_at_seconds: float,
        observations: list[Operation],
    ) -> None:
        self.proxy = proxy
        self.phase = phase
        self.campaign_deadline_at_seconds = campaign_deadline_at_seconds
        self.observations = observations

    def operation(
        self, item: tuple[str, Value], *, scheduled_at_seconds: float | None = None
    ) -> Operation:
        worker_started_at_seconds = time.monotonic()
        if worker_started_at_seconds >= self.campaign_deadline_at_seconds:
            raise RuntimeError("capacity trial exhausted its execution budget")

        method, value = item
        payload = value.payload()
        expected = ExpectedValue(value.size_bytes, hashlib.sha256(payload).digest())
        # Time scheduled work from its slot, including pre-start delay and payload preparation.
        # Auxiliary requests time only the request path.
        latency_origin_at_seconds = (
            time.monotonic() if scheduled_at_seconds is None else scheduled_at_seconds
        )

        status = response_bytes = response_sha256 = None
        try:
            request_deadline_at_seconds = min(
                latency_origin_at_seconds + 5, self.campaign_deadline_at_seconds
            )
            remaining_seconds = request_deadline_at_seconds - time.monotonic()
            if remaining_seconds <= 0:
                raise TimeoutError("missed request deadline")
            response = request_with_deadline(
                self.proxy.connection(),
                method,
                object_path(value.key),
                payload if method == "PUT" else None,
                {
                    "Authorization": self.proxy.authorization(
                        "writer" if method == "PUT" else "reader"
                    )
                },
                timeout_seconds=remaining_seconds,
            )
            status = response.status
            response_bytes = response.body_bytes
            response_sha256 = response.body_sha256.hex()
            outcome = response_outcome(method, response, expected)
            if method == "PUT" and outcome == "success" and response.body_bytes:
                outcome = "error"
        except TimeoutError:
            outcome = "timeout"
        except (OSError, http.client.HTTPException, RuntimeError):
            outcome = "error"

        return {
            "phase": self.phase,
            "method": method,
            "key": value.key,
            "version": value.version,
            "body_bytes": value.size_bytes,
            "status": status,
            "request_sha256": expected.body_sha256.hex() if method == "PUT" else None,
            "response_bytes": response_bytes,
            "response_sha256": response_sha256,
            "outcome": outcome,
            "elapsed_ms": (time.monotonic() - latency_origin_at_seconds) * 1000,
        }

    def batch(self, items: list[tuple[str, Value]], concurrency: int) -> None:
        # A submit can fail before it hands back a future. Let each issued request
        # deposit its own observation, leaving requests that never returned unknown.
        rows: list[Operation | None] = [None] * len(items)

        def observe(index: int, item: tuple[str, Value]) -> None:
            rows[index] = self.operation(item)

        issued: list[concurrent.futures.Future[None]] = []
        workers = concurrent.futures.ThreadPoolExecutor(max_workers=concurrency)
        try:
            with workers:
                for index, item in enumerate(items):
                    with _register_before_interrupt():
                        issued.append(workers.submit(observe, index, item))
                for future in issued:
                    future.result()
        except BaseException:
            # The campaign alarm can interrupt shutdown itself. Wait for the requests,
            # not just the thread joins, before the caller can retire their route.
            concurrent.futures.wait(issued)
            workers.shutdown(wait=True)
            raise
        finally:
            self.observations.extend(row for row in rows if row is not None)

        if any(
            row is None or row["outcome"] != "success" or row["elapsed_ms"] > 5000 for row in rows
        ):
            raise RuntimeError("capacity trial lacks required successful work or exact bytes")


@contextmanager
def profile(executable: Path) -> Generator[tuple[Daemon, ProtectedNginx], None, None]:
    with FixtureResources() as resources:
        store = resources.directory(prefix="kuna-profile-", parent=Path(".build").resolve())
        sockets = resources.directory(prefix="kuna-profile-sockets-")
        workspace = resources.directory(prefix="kuna-profile-nginx-")

        daemon = Daemon(
            store,
            entries_max=256,
            startup_attempts=3000,
            unix_socket=sockets / "data",
            operator_socket=sockets / "operator",
        )
        resources.callback(partial(daemon.stop, remove_socket=True))
        daemon.start()

        proxy = ProtectedNginx(
            executable, sockets / "data", operator_socket=sockets / "operator", workspace=workspace
        )
        resources.callback(proxy.stop)
        proxy.start()
        yield daemon, proxy
