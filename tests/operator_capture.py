"""Fetch one authenticated /_inspect response through nginx and save it as JSON.

The Rust test injects the fault and runs the server's poll loop. This helper starts a temporary
TLS gateway and checks that the operator request succeeds in under two seconds.
"""

import json
import os
import time
from pathlib import Path

from kuna_tooling.protected_access import ProtectedNginx
from kuna_tooling.terminal import CommandParser


def main() -> None:
    parser = CommandParser(description=__doc__)
    parser.add_argument("--socket", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args()

    operator_socket = arguments.socket
    proxy = ProtectedNginx(
        Path(os.environ["NGINX_BINARY"]),
        operator_socket.with_name("unused-data.sock"),
        operator_socket=operator_socket,
    )
    try:
        proxy.start()
        connection = proxy.connection(operator=True)
        started = time.monotonic()
        try:
            connection.request(
                "GET", "/_inspect", headers={"Authorization": proxy.authorization("operator")}
            )
            response = connection.getresponse()
            capture_bytes = response.read()
            elapsed_seconds = time.monotonic() - started
            if response.status != 200 or elapsed_seconds >= 2:
                raise RuntimeError("protected native capture failed its status/time bound")
        finally:
            connection.close()

        if any(secret.encode() in capture_bytes for secret in proxy.sensitive_values()):
            raise RuntimeError("protected native capture exposed a fixture secret")
        capture: object = json.loads(capture_bytes)
        if not isinstance(capture, dict):
            raise RuntimeError("protected capture must be an object")
    finally:
        proxy.stop()

    # Write only after the proxy is reaped and its captured diagnostics pass redaction checks.
    arguments.output.write_text(
        json.dumps({"seconds": elapsed_seconds, "capture": capture}, indent=2) + "\n"
    )


if __name__ == "__main__":
    main()
