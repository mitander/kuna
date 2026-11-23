"""Literal backend bytes for native transport observers, independent of proxy policy."""

import http.server
import threading


class RecordingBackend(http.server.BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_GET(self) -> None:
        server = self.server
        if not isinstance(server, RecordingServer):
            raise RuntimeError("recording handler requires its owning server")
        server.received_get.set()
        response_body = b"independent complete backend value" * 4
        self.send_response(200)
        self.send_header("Content-Length", str(len(response_body)))
        self.end_headers()
        self.wfile.write(response_body)

    def do_PUT(self) -> None:
        declared_body_bytes = int(self.headers["Content-Length"])
        server = self.server
        if not isinstance(server, RecordingServer):
            raise RuntimeError("recording handler requires its owning server")

        server.declared_put_body_bytes = declared_body_bytes
        server.received_put_body = self.rfile.read(declared_body_bytes)
        # A short read also completes the observation, without sending a success response.
        server.put_read_finished.set()
        if len(server.received_put_body) < declared_body_bytes:
            return

        self.send_response(201)
        self.send_header("Content-Length", "0")
        self.end_headers()


class RecordingServer(http.server.ThreadingHTTPServer):
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), RecordingBackend)
        self.put_read_finished = threading.Event()
        self.received_get = threading.Event()
        self.declared_put_body_bytes: int | None = None
        self.received_put_body: bytes | None = None
