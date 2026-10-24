"""Loopback-only HTTP trace proxy for a disposable client test.

This is measurement tooling, not a cache server. It buffers bodies and adds latency.
Only selected non-secret headers are recorded. Faults interrupt transfers, lose a
PUT reply or hold one runtime lookup without responding until fixture cleanup.
"""

import hashlib
import http.client
import http.server
import json
import socket
import threading
import time
from pathlib import Path
from typing import TypedDict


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
    downstream_status: int | None
    response_xml: str
    forwarded_response_bytes: int
    error: str


class TraceProxy(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, backend_port: int, trace_path: Path) -> None:
        # TCPServer calls server_close if binding fails during construction.
        self.stall_release = threading.Event()
        self.stall_thread: threading.Thread | None = None
        super().__init__(("127.0.0.1", 0), TraceHandler)
        self.backend_port = backend_port
        self.trace_path = trace_path

        self.phase = "setup"
        self.should_interrupt_next_put = False
        self.fault: str | None = None
        self.fault_seen = threading.Event()

        self.lock = threading.Lock()
        self.records: list[TraceEvent] = []

    def take_fault(self, method: str, path: str) -> str | None:
        with self.lock:
            fault = self.fault
            is_probe = path.endswith(".sccache_check")
            is_fault_match = not is_probe and (
                (fault in {"interrupted-get", "stalled-get"} and method == "GET")
                or (fault in {"interrupted-put", "lost-put-reply"} and method == "PUT")
            )
            if not is_fault_match:
                return None

            self.fault = None
            if fault == "stalled-get":
                self.stall_thread = threading.current_thread()
            self.fault_seen.set()
            return fault

    def server_close(self) -> None:
        self.stall_release.set()
        super().server_close()
        if self.stall_thread is not None:
            self.stall_thread.join(timeout=5)
            if self.stall_thread.is_alive():
                raise RuntimeError("stalled proxy handler did not retire")

    def record(self, event: TraceEvent) -> None:
        with self.lock:
            self.records.append(event)
            with self.trace_path.open("a") as output:
                output.write(json.dumps(event, sort_keys=True) + "\n")


class TraceHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        pass

    def handle_request(self) -> None:
        proxy = self.server
        if not isinstance(proxy, TraceProxy):
            raise RuntimeError("trace handler requires its owning proxy")

        declared_body_bytes = int(self.headers.get("Content-Length", "0"))
        if self.headers.get("Transfer-Encoding"):
            self.send_error(501, "client fixture requires Content-Length")
            return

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

        upstream = http.client.HTTPConnection("127.0.0.1", proxy.backend_port, timeout=20)
        upstream_headers = {
            key: value
            for key, value in self.headers.items()
            if key.lower() not in {"host", "connection", "transfer-encoding"}
        }
        upstream_headers["Connection"] = "close"

        with proxy.lock:
            should_interrupt_put = (
                proxy.should_interrupt_next_put
                and self.command == "PUT"
                and not self.path.endswith(".sccache_check")
            )
            if should_interrupt_put:
                proxy.should_interrupt_next_put = False

        fault = proxy.take_fault(self.command, self.path)
        if fault is not None:
            event["fault"] = fault

        try:
            if fault == "stalled-get":
                proxy.stall_release.wait()
                event.update(status=None, forwarded_bytes=0, response_bytes=0)
                self.close_connection = True
                return

            if should_interrupt_put or fault == "interrupted-put":
                upstream.putrequest(self.command, self.path)
                for key, value in upstream_headers.items():
                    upstream.putheader(key, value)
                upstream.endheaders()

                partial_request_body = request_body[: max(1, len(request_body) // 2)]
                upstream.send(partial_request_body)
                if upstream.sock is None:
                    raise RuntimeError("upstream disconnected before upload interruption")
                upstream.sock.shutdown(socket.SHUT_RDWR)
                upstream.close()

                event.update(
                    status=None,
                    fault="interrupted_upstream_put",
                    forwarded_bytes=len(partial_request_body),
                    response_bytes=0,
                )
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return

            upstream.request(self.command, self.path, body=request_body, headers=upstream_headers)
            upstream_response = upstream.getresponse()
            upstream_body = upstream_response.read()

            event.update(
                status=upstream_response.status,
                forwarded_bytes=len(request_body),
                response_bytes=len(upstream_body),
                response_sha256=hashlib.sha256(upstream_body).hexdigest(),
                response_headers={
                    name: upstream_response.getheader(name)
                    for name in ("Content-Type", "Content-Length", "Content-Range", "ETag")
                    if upstream_response.getheader(name) is not None
                },
            )

            if fault == "lost-put-reply":
                event.update(downstream_status=None, response_bytes=0)
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return

            # Retain collection XML, not binary cache payloads.
            if self.command == "PROPFIND":
                event["response_xml"] = upstream_body.decode("utf-8", errors="replace")

            self.send_response(upstream_response.status)
            for key, value in upstream_response.getheaders():
                if key.lower() not in {"connection", "transfer-encoding", "content-length"}:
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(upstream_body)))
            self.send_header("Connection", "close")
            self.end_headers()

            if self.command != "HEAD":
                if fault == "interrupted-get":
                    partial_downstream_body = upstream_body[: max(1, len(upstream_body) // 2)]
                    self.wfile.write(partial_downstream_body)
                    self.wfile.flush()
                    event["forwarded_response_bytes"] = len(partial_downstream_body)
                    self.connection.shutdown(socket.SHUT_RDWR)
                else:
                    self.wfile.write(upstream_body)
            self.close_connection = True
        except (OSError, http.client.HTTPException) as error:
            event.update(status=502, error=type(error).__name__, response_bytes=0)
            self.send_response(502)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
        finally:
            upstream.close()
            proxy.record(event)

    do_GET = handle_request
    do_PUT = handle_request
    do_PROPFIND = handle_request
    do_MKCOL = handle_request
    do_HEAD = handle_request
    do_OPTIONS = handle_request
    do_DELETE = handle_request
