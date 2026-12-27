"""Test sccache writes, read-only hits and misses through the nginx TLS gateway.

Run from the prepared ripgrep checkout with NGINX_BINARY, HTPASSWD_BINARY and SCCACHE_BINARY
pointing to the installed tools. The gateway uses private Unix sockets, fresh credentials and a
private CA. The test doesn't install a service, change system trust or measure whole-build delays
during an outage.
"""

import hashlib
import json
import os
import time
from pathlib import Path

from kuna_tooling.client.evidence import verify_protected
from kuna_tooling.client.fixture import ClientFixture
from kuna_tooling.client.journey import BACKEND_CAPACITY_BYTES, client_configuration, populate
from kuna_tooling.client.ripgrep import RipgrepWorkload
from kuna_tooling.measurement import StoreSnapshot, measurement_identity, store_snapshot, write_json
from kuna_tooling.protected_access import BCRYPT_COST, CONFIG, VERIFIER_CONFIG, ProtectedNginx
from kuna_tooling.resources import FixtureResources
from kuna_tooling.server import Daemon
from kuna_tooling.terminal import CommandParser


def reject_retained_credentials(evidence: Path, values: list[str]) -> None:
    """Reject and redact leaked fixture secrets without printing or retaining the secret bytes."""
    leaked = False
    for path in evidence.rglob("*"):
        if not path.is_file():
            continue
        content = path.read_bytes()
        redacted = content
        for value in values:
            redacted = redacted.replace(value.encode(), b"[REDACTED FIXTURE SECRET]")
        if redacted != content:
            path.write_bytes(redacted)
            leaked = True
    if leaked:
        raise RuntimeError("retained client evidence contained a fixture secret and was redacted")


def retire_reader(reader: ClientFixture, store: Path, before: StoreSnapshot) -> None:
    reader.close()
    if store_snapshot(store) != before:
        raise RuntimeError("read-only client changed independently observed stored values")


def run(evidence: Path) -> None:
    with FixtureResources() as resources:
        # Cargo targets and Kuna stores need the job's scratch space. Only the Unix sockets
        # and nginx files need short paths independent of TMPDIR.
        work = resources.directory(prefix="kuna-access-client-")
        runtime = resources.directory(prefix="kuna-access-", parent=Path("/tmp"))
        client_socket = runtime / "sccache.sock"
        proxy = ProtectedNginx(
            Path(os.environ["NGINX_BINARY"]),
            runtime / "http.sock",
            operator_socket=runtime / "operator.sock",
            workspace=runtime,
        )
        # Redaction follows every retirement, including cleanup logs written after a failure.
        resources.callback(lambda: reject_retained_credentials(evidence, proxy.sensitive_values()))
        resources.callback(proxy.stop)
        proxy.start()
        if proxy.ca_certificate is None:
            raise RuntimeError("protected client requires its fixture trust root")

        endpoint = f"https://127.0.0.1:{proxy.port}"
        backend = Daemon(
            work / "cache",
            disk_bytes_max=BACKEND_CAPACITY_BYTES,
            unix_socket=proxy.upstream_socket,
            operator_socket=proxy.operator_socket,
        )
        resources.callback(backend.stop)
        writer = ClientFixture(
            work,
            evidence,
            socket_path=client_socket,
            cache_endpoint=endpoint,
            webdav_credentials=("writer", proxy.passwords["writer"]),
            tls_ca=proxy.ca_certificate,
        )
        resources.callback(writer.close)
        write_json(
            evidence / "identity.json",
            measurement_identity(
                evidence,
                {
                    "transport": "nginx-tls-unix",
                    "nginx_sha256": hashlib.sha256(proxy.executable.read_bytes()).hexdigest(),
                    "config_sha256": hashlib.sha256(CONFIG.read_bytes()).hexdigest(),
                    "verifier_config_sha256": hashlib.sha256(
                        VERIFIER_CONFIG.read_bytes()
                    ).hexdigest(),
                    "bcrypt_cost": BCRYPT_COST,
                    "hash_generation_seconds": proxy.hash_seconds,
                    **client_configuration(writer),
                },
            ),
        )

        writer_store = populate(writer, backend)

        reader_evidence = evidence / "reader"
        reader_evidence.mkdir()
        reader = ClientFixture(
            work,
            reader_evidence,
            socket_path=client_socket,
            cache_endpoint=endpoint,
            webdav_credentials=("reader", proxy.passwords["reader"]),
            webdav_read_only=True,
            tls_ca=proxy.ca_certificate,
        )

        resources.callback(reader.close)
        workload = RipgrepWorkload(reader)
        workload.build("reader-warm")
        miss_rustflags = "--cfg=access_reader_miss"
        workload.build("reader-miss-control", cached=False, rustflags=miss_rustflags)
        workload.build("reader-miss", rustflags=miss_rustflags)

        retire_reader(reader, backend.root, writer_store)
        verify_protected(writer.results, reader.results)
        write_json(
            evidence / "reader-store-observation.json",
            {"unchanged": True, "objects": len(writer_store["objects"])},
        )

        started_at_seconds = time.monotonic()
        connection = proxy.connection(operator=True)
        try:
            connection.request(
                "GET",
                "/_inspect?slot=0",
                headers={"Authorization": proxy.authorization("operator")},
            )
            response = connection.getresponse()
            capture_bytes = response.read()
            if response.status != 200:
                raise RuntimeError("protected operator capture failed")
        finally:
            connection.close()

        write_json(
            evidence / "operator-observation.json",
            {
                "seconds": time.monotonic() - started_at_seconds,
                "capture_bytes": len(capture_bytes),
                "scope": "one end-to-end authenticated TLS observation, including authentication, not metadata-only or saturation cost",
            },
        )
        write_json(evidence / "operator-capture.json", json.loads(capture_bytes))

    write_json(
        evidence / "completed.json",
        {"completed": True, "transport": "nginx-tls-unix", "roles": ["writer", "reader"]},
    )


def main() -> None:
    parser = CommandParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    arguments = parser.parse_args()
    evidence = arguments.output.resolve()
    evidence.mkdir(parents=True, exist_ok=False)
    run(evidence)


if __name__ == "__main__":
    main()
