"""Capture an owned native fixture through the actual protected operator route.

The Rust worker fixture owns fault schedules and pumps the production owner. This helper only owns
nginx/TLS/authentication and one bounded observation. It supplies no fault or metadata API.
"""

import argparse
import json
import os
import time
from pathlib import Path

from kuna_tooling.protected_access import ProtectedNginx


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args()
    proxy = ProtectedNginx(
        Path(os.environ["NGINX_BINARY"]),
        arguments.socket.with_name("unused-data.sock"),
        operator_socket=arguments.socket,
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
            body = response.read()
            elapsed = time.monotonic() - started
            if response.status != 200 or elapsed >= 2:
                raise RuntimeError("protected native capture failed its status/time bound")
        finally:
            connection.close()
        if any(secret.encode() in body for secret in proxy.sensitive_values()):
            raise RuntimeError("protected native capture exposed a fixture secret")
        capture: object = json.loads(body)
        if not isinstance(capture, dict):
            raise RuntimeError("protected capture must be an object")
    finally:
        proxy.stop()
    # Write only after the proxy is reaped and its captured diagnostics pass redaction checks.
    arguments.output.write_text(
        json.dumps({"seconds": elapsed, "capture": capture}, indent=2) + "\n"
    )


if __name__ == "__main__":
    main()
