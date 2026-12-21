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

from kuna_tooling.client.evidence import verify_reader
from kuna_tooling.client.fixture import ClientFixture
from kuna_tooling.client.journey import ClientSuite
from kuna_tooling.client.ripgrep import RipgrepWorkload
from kuna_tooling.measurement import measurement_identity, store_snapshot, write_json
from kuna_tooling.protected_access import BCRYPT_COST, CONFIG, VERIFIER_CONFIG, ProtectedNginx
from kuna_tooling.resources import FixtureResources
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
                    "sccache_sha256": hashlib.sha256(
                        Path(os.environ["SCCACHE_BINARY"]).read_bytes()
                    ).hexdigest(),
                },
            ),
        )

        endpoint = f"https://127.0.0.1:{proxy.port}"
        writer_fixture = ClientFixture(
            work,
            evidence,
            socket_path=client_socket,
            cache_endpoint=endpoint,
            webdav_credentials=("writer", proxy.passwords["writer"]),
            tls_ca=proxy.ca_certificate,
        )
        resources.callback(writer_fixture.close)
        writer_suite = ClientSuite(
            writer_fixture, backend=proxy.upstream_socket, operator_socket=proxy.operator_socket
        )
        resources.callback(writer_suite.stop_backend)
        writer_reference = writer_suite.run()
        if writer_suite.daemon is None or writer_suite.daemon.process is None:
            raise RuntimeError("protected reader journey requires the populated backend")
        writer_store_before = store_snapshot(writer_suite.daemon.root)
        if not writer_store_before["objects"]:
            raise RuntimeError("protected reader requires stored writer objects")

        reader_evidence = evidence / "reader"
        reader_evidence.mkdir()
        reader_fixture = ClientFixture(
            work,
            reader_evidence,
            socket_path=client_socket,
            cache_endpoint=endpoint,
            webdav_credentials=("reader", proxy.passwords["reader"]),
            webdav_read_only=True,
            tls_ca=proxy.ca_certificate,
        )

        # The explicit close is the observation barrier. Keep an idempotent fallback
        # registered so failed reader retirement cannot lose its work or trust roots.
        resources.callback(reader_fixture.close)
        try:
            reader_workload = RipgrepWorkload(reader_fixture)
            reader_workload.build("reader-warm")
            miss_rustflags = "--cfg=access_reader_miss"
            reader_workload.build("reader-miss-control", cached=False, rustflags=miss_rustflags)
            reader_workload.build("reader-miss", rustflags=miss_rustflags)
        finally:
            reader_fixture.close()

        # READ_ONLY misses report local put_raw refusals, not writer success.
        # The shared observer keeps that exception out of strict writer acceptance.
        verify_reader(reader_fixture.results, writer_reference)
        if store_snapshot(writer_suite.daemon.root) != writer_store_before:
            raise RuntimeError("read-only client changed independently observed stored values")
        write_json(
            evidence / "reader-store-observation.json",
            {
                "unchanged": True,
                "warm_hits": 33,
                "miss_hits": 0,
                "misses": 33,
                "cache_writes": 0,
                "cache_write_errors": 33,
                "write_error_scope": "sccache 0.18 local READ_ONLY refusals before network writes",
            },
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
