"""Loopback-only HTTP trace proxy for a disposable client test.

This is measurement tooling, not a cache server. It buffers bodies and adds latency.
Only selected non-secret headers are recorded. The optional fault cuts one upstream
PUT halfway through its declared body, then closes both connections.
"""

import hashlib
import http.client
import http.server
import json
import socket
import threading
import time
from pathlib import Path


class TraceProxy(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, backend_port: int, trace_path: Path):
        super().__init__(("127.0.0.1", 0), TraceHandler)
        self.backend_port = backend_port
        self.trace_path = trace_path
        self.phase = "setup"
        self.should_interrupt_next_put = False
        self.fault = None
        self.fault_seen = threading.Event()
        self.lock = threading.Lock()
        self.records: list[dict] = []

    def take_fault(self, method: str, path: str) -> str | None:
        with self.lock:
            fault = self.fault
            is_probe = path.endswith(".sccache_check")
            matches = not is_probe and (
                fault == "interrupted-get"
                and method == "GET"
                or fault in {"interrupted-put", "lost-put-reply"}
                and method == "PUT"
            )
            if not matches:
                return None
            self.fault = None
            self.fault_seen.set()
            return fault

    def record(self, event: dict) -> None:
        with self.lock:
            self.records.append(event)
            with self.trace_path.open("a") as output:
                output.write(json.dumps(event, sort_keys=True) + "\n")


class TraceHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args) -> None:
        pass

    def handle_request(self) -> None:
        proxy = self.server
        declared_body_bytes = int(self.headers.get("Content-Length", "0"))
        if self.headers.get("Transfer-Encoding"):
            self.send_error(501, "client fixture requires Content-Length")
            return

        body = self.rfile.read(declared_body_bytes)
        event = {
            "phase": proxy.phase,
            "time": time.time(),
            "method": self.command,
            "path": self.path,
            "request_bytes": len(body),
            "request_sha256": hashlib.sha256(body).hexdigest(),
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
        headers = {
            key: value
            for key, value in self.headers.items()
            if key.lower() not in {"host", "connection", "transfer-encoding"}
        }
        headers["Connection"] = "close"
        with proxy.lock:
            should_interrupt = (
                proxy.should_interrupt_next_put
                and self.command == "PUT"
                and not self.path.endswith(".sccache_check")
            )
            if should_interrupt:
                proxy.should_interrupt_next_put = False

        fault = proxy.take_fault(self.command, self.path)
        if fault is not None:
            event["fault"] = fault
        try:
            if should_interrupt or fault == "interrupted-put":
                upstream.putrequest(self.command, self.path)
                for key, value in headers.items():
                    upstream.putheader(key, value)
                upstream.endheaders()
                partial_body = body[: max(1, len(body) // 2)]
                upstream.send(partial_body)
                upstream.sock.shutdown(socket.SHUT_RDWR)
                upstream.close()
                event.update(
                    status=None,
                    fault="interrupted_upstream_put",
                    forwarded_bytes=len(partial_body),
                    response_bytes=0,
                )
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return

            upstream.request(self.command, self.path, body=body, headers=headers)
            response = upstream.getresponse()
            response_body = response.read()
            event.update(
                status=response.status,
                forwarded_bytes=len(body),
                response_bytes=len(response_body),
                response_sha256=hashlib.sha256(response_body).hexdigest(),
                response_headers={
                    name: response.getheader(name)
                    for name in ("Content-Type", "Content-Length", "Content-Range", "ETag")
                    if response.getheader(name) is not None
                },
            )

            if fault == "lost-put-reply":
                event.update(downstream_status=None, response_bytes=0)
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return

            # Retain collection XML, not binary cache payloads.
            if self.command == "PROPFIND":
                event["response_xml"] = response_body.decode("utf-8", errors="replace")
            self.send_response(response.status)
            for key, value in response.getheaders():
                if key.lower() not in {"connection", "transfer-encoding", "content-length"}:
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(response_body)))
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                if fault == "interrupted-get":
                    partial = response_body[: max(1, len(response_body) // 2)]
                    self.wfile.write(partial)
                    self.wfile.flush()
                    event["forwarded_response_bytes"] = len(partial)
                    self.connection.shutdown(socket.SHUT_RDWR)
                else:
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
            upstream.close()
            proxy.record(event)

    do_GET = handle_request
    do_PUT = handle_request
    do_PROPFIND = handle_request
    do_MKCOL = handle_request
    do_HEAD = handle_request
    do_OPTIONS = handle_request
    do_DELETE = handle_request
