"""Run the existing released-client conformance journey through experimental loopback Caddy.

Invoke from the prepared ripgrep fixture with SCCACHE_BINARY and CADDY_BINARY. This does not
qualify aggregate whole-build outage cost, TLS, local permissions or an installed service.
"""

import argparse
import hashlib
import os
import tempfile
from pathlib import Path

from kuna_tooling.caddy_transport import CONFIG, Caddy
from kuna_tooling.client import ClientSuite
from kuna_tooling.client_fixture import ClientFixture
from kuna_tooling.measurement import measurement_identity, write_json
from kuna_tooling.server import unused_port


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    arguments = parser.parse_args()
    evidence = arguments.output.resolve()
    evidence.mkdir(parents=True, exist_ok=False)
    upstream_port = unused_port()
    caddy = Caddy(Path(os.environ["CADDY_BINARY"]), upstream_port)
    write_json(
        evidence / "identity.json",
        measurement_identity(
            evidence,
            {
                "transport": "loopback-caddy-http",
                "caddy_version": "2.11.7",
                "caddy_sha256": hashlib.sha256(caddy.executable.read_bytes()).hexdigest(),
                "config_sha256": hashlib.sha256(CONFIG.read_bytes()).hexdigest(),
                "fixture_bcrypt_cost": 4,
                "sccache_sha256": hashlib.sha256(
                    Path(os.environ["SCCACHE_BINARY"]).read_bytes()
                ).hexdigest(),
            },
        ),
    )
    try:
        caddy.start()
        with tempfile.TemporaryDirectory(prefix="kuna-caddy-client-") as directory:
            fixture = ClientFixture(
                Path(directory),
                evidence,
                mode="direct",
                backend_port=upstream_port,
                cache_endpoint=f"http://127.0.0.1:{caddy.port}",
                webdav_credentials=("writer", caddy.passwords["writer"]),
            )
            try:
                ClientSuite(fixture).run()
            finally:
                fixture.close()
        # Successful conformance already independently compares outputs and real client hits.
        # This completion record is emitted only after client/backend retirement, not on timeout.
        write_json(evidence / "completed.json", {"completed": True, "route": "loopback-caddy-http"})
    finally:
        caddy.stop()


if __name__ == "__main__":
    main()
