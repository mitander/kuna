"""Retained Caddy 2.11.7 transport experiment, not the selected protected access profile."""

import os
import time
import unittest
from pathlib import Path

import transport_cases
from kuna_tooling.caddy_transport import CONFIG, Caddy
from kuna_tooling.server import Daemon, object_path
from kuna_tooling.trace_proxy import TraceProxy
from transport_backend_fixture import Upstream


@unittest.skipUnless(os.environ.get("CADDY_BINARY"), "explicit CADDY_BINARY required")
class CaddyTransportTests(transport_cases.TransportCases):
    config_path = CONFIG
    proxy_binary_environment = "CADDY_BINARY"

    def proxy(self, upstream: Daemon | Upstream | TraceProxy | int, *, flush: str = "0") -> Caddy:
        if isinstance(upstream, int):
            port = upstream
        elif isinstance(upstream, TraceProxy):
            port = upstream.server_port
        else:
            port = upstream.port
        proxy = Caddy(Path(os.environ["CADDY_BINARY"]), port, flush=flush)
        self.addCleanup(proxy.stop)
        proxy.start()
        return proxy

    def test_downstream_disconnect_closes_upstream(self) -> None:
        for flush in ("0", "-1"):
            upstream = self.upstream("cancel")
            proxy = self.proxy(upstream, flush=flush)
            with proxy.connect() as peer:
                peer.sendall(
                    (
                        f"GET {object_path('d' * 64)} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                        f"Authorization: {proxy.authorization('writer')}\r\n\r\n"
                    ).encode()
                )
                self.assertTrue(upstream.started.wait(3))
                self.assertIn(b"200", peer.recv(4096))
            started = time.monotonic()
            cancelled = upstream.cancelled.wait(1)
            self.observations.append(
                {
                    "flush_interval": flush,
                    "upstream_closed_within_one_second": cancelled,
                    "observation_seconds": time.monotonic() - started,
                }
            )
            if flush == "0":
                self.assertTrue(cancelled, "selected default must propagate downstream closure")
            proxy.stop()
            upstream.close()


if __name__ == "__main__":
    if not os.environ.get("CADDY_BINARY"):
        raise SystemExit("set CADDY_BINARY to a verified Caddy 2.11.7 executable")
    unittest.main()
