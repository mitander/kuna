"""Own response-free runtime GET faults for client timeout investigations.

The transport and redacted observations come from TraceProxy. This fixture owns
one-shot or repeated arming, release and physical retirement of stalled handlers.
"""

import threading
from pathlib import Path

from kuna_tooling.trace_proxy import TraceHandler, TraceProxy


class LookupProxy(TraceProxy):
    def __init__(self, backend_port: int, trace_path: Path) -> None:
        # TCPServer calls the overridden server_close if binding fails during construction.
        self.stall_release = threading.Event()
        self.stall_thread: threading.Thread | None = None
        self.stall_threads: list[threading.Thread] = []
        super().__init__(backend_port, trace_path)
        self.RequestHandlerClass = LookupHandler
        self.is_stall_armed = False
        self.should_stall_all_gets = False
        self.stall_seen = threading.Event()

    def take_stall(self, method: str, path: str) -> bool:
        with self.lock:
            if (
                not (self.is_stall_armed or self.should_stall_all_gets)
                or method != "GET"
                or path.endswith(".sccache_check")
            ):
                return False
            self.is_stall_armed = False
            self.stall_thread = threading.current_thread()
            self.stall_threads.append(self.stall_thread)
            self.stall_seen.set()
            return True

    def server_close(self) -> None:
        self.stall_release.set()
        super().server_close()
        for thread in self.stall_threads:
            thread.join(timeout=5)
            if thread.is_alive():
                raise RuntimeError("stalled proxy handler did not retire")


class LookupHandler(TraceHandler):
    def do_GET(self) -> None:
        proxy = self.server
        if not isinstance(proxy, LookupProxy):
            raise RuntimeError("lookup handler requires its owning proxy")
        request = self.read_request()
        if request is None:
            return
        body, event = request
        if not proxy.take_stall(self.command, self.path):
            self.forward_request(body, event)
            return

        event["fault"] = "stalled-get"
        try:
            proxy.stall_release.wait()
            event.update(status=None, forwarded_bytes=0, response_bytes=0)
            self.close_connection = True
        finally:
            proxy.record(event)
