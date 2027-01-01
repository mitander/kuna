"""Protected requests and owned fixtures for the sustained capacity trial."""

import concurrent.futures
import hashlib
import http.client
import json
import signal
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from types import FrameType
from typing import Protocol

from kuna_tooling.capacity.records import Operation, Value, Work
from kuna_tooling.evidence_json import count, object_record, require
from kuna_tooling.http_wire import ResponseObservation, bounded_connection, request_with_deadline
from kuna_tooling.measurement import store_snapshot
from kuna_tooling.protected_access import ProtectedNginx
from kuna_tooling.resources import FixtureResources
from kuna_tooling.server import Daemon, UnixHTTPConnection, object_path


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


def _protected_inspection(
    route: ProtectedRoute, backend_pid: int, timeout_seconds: float
) -> dict[str, object]:
    with bounded_connection(route.connection(operator=True), timeout_seconds) as conn:
        conn.request("GET", "/_inspect", headers={"Authorization": route.authorization("operator")})
        with conn.getresponse() as response:
            require(response.status == 200, "protected inspection failed")
            response_body_bytes_max = 65536
            body = response.read(response_body_bytes_max + 1)
            require(
                len(body) <= response_body_bytes_max and response.length in (None, 0),
                "incomplete operator response",
            )
            report = object_record(json.loads(body))

    require(
        count(report["process_id"]) == backend_pid
        and count(object_record(report["core"])["disk_bytes_max"]) == 1024**3,
        "wrong protected inspection",
    )
    return report


def restart_seconds(daemon: Daemon, route: ProtectedRoute) -> float:
    """Time startup and protected readiness against one deadline, before any readback."""
    started_at_seconds = time.monotonic()
    deadline_at_seconds = started_at_seconds + 30
    daemon.start()
    if daemon.process is None:
        raise RuntimeError("missing restarted daemon")

    while (remaining_seconds := deadline_at_seconds - time.monotonic()) > 0:
        report = _protected_inspection(route, daemon.process.pid, remaining_seconds)
        core = object_record(report["core"])
        count(core["reserved_bytes"])
        count(core["stored_bytes"])
        ready = report["readiness"] == "ready" and report["data_admission_open"] is True
        observed_at_seconds = time.monotonic()
        if observed_at_seconds > deadline_at_seconds:
            break
        if ready:
            return observed_at_seconds - started_at_seconds
        time.sleep(min(0.05, deadline_at_seconds - observed_at_seconds))
    raise TimeoutError("restart missed the 30-second readiness budget")


def protected_inspection_seconds(
    route: ProtectedRoute, backend_pid: int, scheduled_at_seconds: float
) -> float:
    started_at_seconds = time.monotonic()
    _protected_inspection(route, backend_pid, 2)
    elapsed_seconds = time.monotonic() - started_at_seconds
    require(
        elapsed_seconds <= 2 and time.monotonic() < scheduled_at_seconds + 3,
        "late round/operator observation",
    )
    return elapsed_seconds


@contextmanager
def capacity_interrupt_checkpoints() -> Generator[Callable[[], None], None, None]:
    """Deliver interruptions only at explicit checkpoints or after owned workers retire."""
    pending: list[tuple[int, FrameType | None]] = []
    handlers: dict[int, Callable[[int, FrameType | None], object]] = {}

    def defer(signum: int, frame: FrameType | None) -> None:
        pending.append((signum, frame))

    def check_interrupt() -> None:
        while pending:
            signum, frame = pending.pop(0)
            handlers[signum](signum, frame)

    def restore(signum: int) -> None:
        if signum in handlers:
            signal.signal(signum, handlers[signum])

    # Install before launching any workers. Installing a handler at shutdown would
    # itself leave a window where the original handler could skip the join.
    try:
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGALRM, signal.SIGINT):
                previous = signal.getsignal(signum)
                if callable(previous):
                    handlers[signum] = previous
                    signal.signal(signum, defer)
        yield check_interrupt
    finally:
        try:
            # Keep Ctrl-C deferred until the alarm handler is back. The campaign
            # alarm is one-shot, but may interrupt the remaining restore itself.
            try:
                restore(signal.SIGALRM)
                restore(signal.SIGINT)
            except KeyboardInterrupt:
                restore(signal.SIGALRM)
                restore(signal.SIGINT)
                raise
        finally:
            check_interrupt()


PUT_CREATED = ResponseObservation(201, 0, hashlib.sha256(b"").digest())


def response_outcome(response: ResponseObservation, expected: ResponseObservation) -> str:
    if response == expected:
        return "success"
    status = response.status
    if expected.status == 200 and status == 404:
        return "miss"
    # A later storage failure can also return 507. Only the exact refusal proves rejection.
    if status in {409, 413, 503} or (
        status == 507
        and response.body_bytes == len(b"upload rejected\n")
        and response.body_sha256 == hashlib.sha256(b"upload rejected\n").digest()
    ):
        return "rejection"
    return "error"


def check_split_put(
    response: http.client.HTTPResponse, key: str, record: dict[str, object]
) -> None:
    # Keep the status even if reading the response fails. Never retain the raw error page.
    result: dict[str, object] = {"method": "PUT", "key": key, "status": response.status}
    record["split_put"] = result
    body = response.read(65537)
    require(len(body) <= 65536 and response.length in (None, 0), "invalid split PUT response")
    observed = ResponseObservation(response.status, len(body), hashlib.sha256(body).digest())
    outcome = response_outcome(observed, PUT_CREATED)
    result.update(
        response_bytes=len(body), response_sha256=observed.body_sha256.hex(), outcome=outcome
    )
    require(outcome == "success", "multi-victim PUT failed")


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

    def operation(self, item: Work, *, scheduled_at_seconds: float | None = None) -> Operation:
        row = self._request(item, scheduled_at_seconds=scheduled_at_seconds)
        # The steady scheduler retains its own offers. Direct fault requests have no batch
        # or scheduler to record them, including repeated attempts at the same key.
        if scheduled_at_seconds is None:
            self.observations.append(row)
        return row

    def _request(self, item: Work, *, scheduled_at_seconds: float | None = None) -> Operation:
        worker_started_at_seconds = time.monotonic()
        if worker_started_at_seconds >= self.campaign_deadline_at_seconds:
            raise RuntimeError("capacity trial exhausted its execution budget")

        method, value = item
        payload = value.payload()
        payload_sha256 = hashlib.sha256(payload).digest()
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
            expected = (
                PUT_CREATED
                if method == "PUT"
                else ResponseObservation(200, value.size_bytes, payload_sha256)
            )
            outcome = response_outcome(response, expected)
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
            "request_sha256": payload_sha256.hex() if method == "PUT" else None,
            "response_bytes": response_bytes,
            "response_sha256": response_sha256,
            "outcome": outcome,
            "elapsed_ms": (time.monotonic() - latency_origin_at_seconds) * 1000,
        }

    def batch(self, items: list[Work], concurrency: int) -> None:
        # A submit can fail before it hands back a future. Let each issued request
        # deposit its own observation, leaving requests that never returned unknown.
        rows: list[Operation | None] = [None] * len(items)

        def observe(index: int, item: Work) -> None:
            rows[index] = self._request(item)

        issued: list[concurrent.futures.Future[None]] = []
        try:
            with (
                capacity_interrupt_checkpoints() as check_interrupt,
                concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as workers,
            ):
                for index, item in enumerate(items):
                    check_interrupt()
                    issued.append(workers.submit(observe, index, item))
                for future in issued:
                    check_interrupt()
                    future.result()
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
