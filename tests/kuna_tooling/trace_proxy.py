"""Loopback-only HTTP trace proxy for a disposable client test.

This is measurement tooling, not a cache server. It buffers bodies and adds latency.
Only selected non-secret headers are recorded. Its maintained faults interrupt
an upload or drop a publication reply without changing the backend's physical outcome.
"""

import hashlib
import http.client
import http.server
import json
import socket
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from typing import TypedDict

from kuna_tooling.resources import retire_thread
from kuna_tooling.server import UnixHTTPConnection

RETIREMENT_SECONDS = 10


class RequestEvent(TypedDict):
    phase: str
    time: float
    method: str
    path: str
    request_bytes: int
    request_sha256: str
    headers: dict[str, str]
    auth_scheme: str


class TraceEvent(RequestEvent, total=False):
    status: int | None
    fault: str
    forwarded_bytes: int
    response_bytes: int
    response_sha256: str
    response_headers: dict[str, str | None]
    response_xml: str
    error: str


class TraceProxy(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        backend_port: int,
        trace_path: Path,
        *,
        unix_socket: Path | None = None,
        backend_socket: Path | None = None,
    ) -> None:
        self.unix_socket = unix_socket
        self.backend_socket = backend_socket
        if unix_socket is not None:
            self.address_family = socket.AF_UNIX
        self._serving_thread: threading.Thread | None = None
        self._handler_lock = threading.Lock()
        self._handler_threads: list[threading.Thread] = []
        super().__init__(("127.0.0.1", 0), TraceHandler)
        self.backend_port = backend_port
        self.trace_path = trace_path

        self.phase = "setup"
        self.should_interrupt_next_put = False
        self.should_drop_next_put_reply = False

        self.lock = threading.Lock()
        self.records: list[TraceEvent] = []

    def start(self) -> None:
        """Start serving after the caller has acquired cleanup ownership."""
        if self._serving_thread is not None:
            raise RuntimeError("trace proxy is already started")
        if self.socket.fileno() < 0:
            raise RuntimeError("trace proxy listener is closed")
        serving_thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._serving_thread = serving_thread
        try:
            serving_thread.start()
        except BaseException:
            self.server_close()
            # An interrupted start can create a thread before its identity is observable.
            # Keep the issued start owned rather than infer absence from a missing identity.
            raise

    def process_request(self, request: object, client_address: object) -> None:
        if not isinstance(request, socket.socket):
            raise TypeError("trace proxy requires a stream socket")

        # An interrupted start may leave a handler running, so register it before issuing start.
        handler_thread = threading.Thread(
            target=self.process_request_thread, args=(request, client_address), daemon=True
        )
        with self._handler_lock:
            self._handler_threads = [
                thread
                for thread in self._handler_threads
                if thread.ident is None or thread.is_alive()
            ]
            self._handler_threads.append(handler_thread)
        try:
            handler_thread.start()
        except BaseException:
            self.shutdown_request(request)
            raise

    def _stop_serving(self) -> None:
        if self._serving_thread is not None:
            if self._serving_thread.ident is None:
                raise RuntimeError("fixture serving thread startup is unresolved")
            self.shutdown()
            retire_thread(self._serving_thread, timeout_seconds=RETIREMENT_SECONDS)
            self._serving_thread = None

    def _retire_handlers(self) -> None:
        with self._handler_lock:
            handler_threads = list(self._handler_threads)
        retirement_deadline = time.monotonic() + RETIREMENT_SECONDS

        def retire_within_budget(thread: threading.Thread) -> None:
            remaining_seconds = max(0, retirement_deadline - time.monotonic())
            retire_thread(thread, timeout_seconds=remaining_seconds)

        with ExitStack() as retirements:
            for thread in handler_threads:
                retirements.callback(retire_within_budget, thread)

        with self._handler_lock:
            self._handler_threads.clear()

    def stop(self) -> None:
        """Stop admission, then drain every owned thread without inventing request settlement.

        A timed-out handler remains owned for a later retry. Closing the listener or joining the
        serving thread cannot establish that upstream work settled or the final trace was written.
        """
        with ExitStack() as cleanup:
            cleanup.callback(self._retire_handlers)
            cleanup.callback(self.server_close)
            cleanup.callback(self._stop_serving)

    def server_bind(self) -> None:
        if self.unix_socket is None:
            super().server_bind()
        else:
            self.socket.bind(str(self.unix_socket))
            self.server_name = "localhost"
            self.server_port = 0

    def record(self, event: TraceEvent) -> None:
        with self.lock:
            self.records.append(event)
            with self.trace_path.open("a") as output:
                output.write(json.dumps(event, sort_keys=True) + "\n")


class TraceHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        pass

    def read_request(self) -> tuple[bytes, TraceEvent] | None:
        """Read a length-framed request and capture only non-secret observations."""
        proxy = self.server
        if not isinstance(proxy, TraceProxy):
            raise RuntimeError("trace handler requires its owning proxy")

        declared_body_bytes = int(self.headers.get("Content-Length", "0"))
        if self.headers.get("Transfer-Encoding"):
            self.send_error(501, "client fixture requires Content-Length")
            return None

        request_body = self.rfile.read(declared_body_bytes)
        event: TraceEvent = {
            "phase": proxy.phase,
            "time": time.time(),
            "method": self.command,
            "path": self.path,
            "request_bytes": len(request_body),
            "request_sha256": hashlib.sha256(request_body).hexdigest(),
            "headers": {
                name.lower(): self.headers[name]
                for name in (
                    "Content-Length",
                    "Content-Type",
                    "Depth",
                    "Range",
                    "If-Match",
                    "If-None-Match",
                    "User-Agent",
                )
                if name in self.headers
            },
            "auth_scheme": self.headers.get("Authorization", "").split(" ")[0],
        }

        return request_body, event

    def handle_request(self) -> None:
        request = self.read_request()
        if request is not None:
            self.forward_request(*request)

    def _disconnect_client(self) -> None:
        self.close_connection = True
        self.connection.shutdown(socket.SHUT_RDWR)

    def forward_request(self, request_body: bytes, event: TraceEvent) -> None:
        """Forward and record one parsed request, including maintained upload interruption."""
        proxy = self.server
        if not isinstance(proxy, TraceProxy):
            raise RuntimeError("trace handler requires its owning proxy")
        backend_connection = (
            UnixHTTPConnection(proxy.backend_socket)
            if proxy.backend_socket is not None
            else http.client.HTTPConnection("127.0.0.1", proxy.backend_port, timeout=20)
        )
        backend_headers = {
            key: value
            for key, value in self.headers.items()
            if key.lower() not in {"host", "connection", "transfer-encoding"}
        }
        backend_headers["Connection"] = "close"

        with proxy.lock:
            should_interrupt_put = (
                proxy.should_interrupt_next_put
                and self.command == "PUT"
                and not self.path.endswith(".sccache_check")
            )
            if should_interrupt_put:
                proxy.should_interrupt_next_put = False

        try:
            if should_interrupt_put:
                backend_connection.putrequest(self.command, self.path)
                for key, value in backend_headers.items():
                    backend_connection.putheader(key, value)
                backend_connection.endheaders()

                partial_request_body = request_body[: max(1, len(request_body) // 2)]
                backend_connection.send(partial_request_body)
                if backend_connection.sock is None:
                    raise RuntimeError("upstream disconnected before upload interruption")
                backend_connection.sock.shutdown(socket.SHUT_RDWR)
                backend_connection.close()

                event.update(
                    status=None,
                    fault="interrupted_upstream_put",
                    forwarded_bytes=len(partial_request_body),
                    response_bytes=0,
                )
                self._disconnect_client()
                return

            backend_connection.request(
                self.command, self.path, body=request_body, headers=backend_headers
            )
            backend_response = backend_connection.getresponse()
            response_body = backend_response.read()

            event.update(
                status=backend_response.status,
                forwarded_bytes=len(request_body),
                response_bytes=len(response_body),
                response_sha256=hashlib.sha256(response_body).hexdigest(),
                response_headers={
                    name: backend_response.getheader(name)
                    for name in ("Content-Type", "Content-Length", "Content-Range", "ETag")
                    if backend_response.getheader(name) is not None
                },
            )

            # Retain collection XML, not binary cache payloads.
            if self.command == "PROPFIND":
                event["response_xml"] = response_body.decode("utf-8", errors="replace")

            with proxy.lock:
                should_drop_reply = proxy.should_drop_next_put_reply and self.command == "PUT"
                if should_drop_reply:
                    proxy.should_drop_next_put_reply = False
            if should_drop_reply:
                # The backend result is already observed. Losing its reply cannot imply failure.
                event["fault"] = "lost_put_reply"
                self._disconnect_client()
                return

            self.send_response(backend_response.status)
            for key, value in backend_response.getheaders():
                if key.lower() not in {"connection", "transfer-encoding", "content-length"}:
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(response_body)))
            self.send_header("Connection", "close")
            self.end_headers()

            if self.command != "HEAD":
                self.wfile.write(response_body)
            self.close_connection = True
        except (OSError, http.client.HTTPException) as error:
            event.update(status=502, error=type(error).__name__, response_bytes=0)
            self.send_response(502)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
        finally:
            backend_connection.close()
            proxy.record(event)

    do_GET = handle_request
    do_PUT = handle_request
    do_PROPFIND = handle_request
    do_MKCOL = handle_request
    do_HEAD = handle_request
    do_OPTIONS = handle_request
    do_DELETE = handle_request
