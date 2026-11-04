"""Run the existing released-client journey plus reader hits/misses through nginx TLS/Unix.

Invoke from the prepared pinned ripgrep checkout. Uses fresh fixture credentials and a private CA,
not system trust. This does not qualify the unchanged whole-build outage requirement or install a
service. NGINX_BINARY, HTPASSWD_BINARY and SCCACHE_BINARY select already-provisioned tools.
"""

import argparse
import hashlib
import json
import os
import tempfile
import time
from pathlib import Path

from kuna_tooling.client import ClientSuite
from kuna_tooling.client_fixture import ClientFixture
from kuna_tooling.measurement import measurement_identity, store_snapshot, write_json
from kuna_tooling.protected_access import BCRYPT_COST, CONFIG, ProtectedNginx
from kuna_tooling.ripgrep import RipgrepWorkload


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
    with tempfile.TemporaryDirectory(prefix="kuna-access-client-", dir="/tmp") as directory:
        work = Path(directory)
        proxy = ProtectedNginx(
            Path(os.environ["NGINX_BINARY"]),
            work / "http.sock",
            operator_socket=work / "operator.sock",
        )
        fixture: ClientFixture | None = None
        try:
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
                        "bcrypt_cost": BCRYPT_COST,
                        "hash_generation_seconds": proxy.hash_seconds,
                        "sccache_sha256": hashlib.sha256(
                            Path(os.environ["SCCACHE_BINARY"]).read_bytes()
                        ).hexdigest(),
                    },
                ),
            )
            fixture = ClientFixture(
                work,
                evidence,
                mode="direct",
                backend_socket=proxy.upstream_socket,
                backend_operator_socket=proxy.operator_socket,
                cache_endpoint=f"https://127.0.0.1:{proxy.port}",
                webdav_credentials=("writer", proxy.passwords["writer"]),
                tls_ca=proxy.ca_certificate,
            )
            ClientSuite(fixture).run()
            if fixture.daemon is None or fixture.daemon.process is None:
                raise RuntimeError("protected reader journey requires the populated backend")
            before = store_snapshot(fixture.daemon.root)
            # ClientSuite's first build is the uncached clean control, before population.
            writer_reference = fixture.results[0]["binary_sha256"]
            if not isinstance(writer_reference, str):
                raise RuntimeError("missing independent uncached executable reference")
            reader_evidence = evidence / "reader"
            reader_evidence.mkdir()
            reader = ClientFixture(
                work,
                reader_evidence,
                mode="direct",
                cache_endpoint=f"https://127.0.0.1:{proxy.port}",
                webdav_credentials=("reader", proxy.passwords["reader"]),
                webdav_read_only=True,
                tls_ca=proxy.ca_certificate,
            )
            reader.commands.observed_pids["server"] = fixture.daemon.process.pid
            try:
                workload = RipgrepWorkload(reader)
                warm = workload.build("reader-warm", expected_hits=33)
                if (
                    warm["binary_sha256"] != writer_reference
                    or warm["stats"]["stats"]["cache_writes"] != 0
                ):
                    raise RuntimeError("reader warm output or write count differs")
                flags = "--cfg=access_reader_miss"
                control = workload.build("reader-miss-control", cached=False, rustflags=flags)
                # sccache 0.18 refuses put_raw locally in READ_ONLY mode, reporting one write
                # error per cacheable miss. Keep the writer's zero-error conformance unchanged.
                miss = workload.build("reader-miss", expected_hits=None, rustflags=flags)
                counters = miss["stats"]["stats"]
                if (
                    miss["binary_sha256"] != control["binary_sha256"]
                    or sum(counters["cache_hits"]["counts"].values()) != 0
                    or sum(counters["cache_misses"]["counts"].values()) != 33
                    or counters["cache_writes"] != 0
                    or counters["cache_write_errors"] != 33
                ):
                    raise RuntimeError("reader miss output or read-only counters differ")
            finally:
                reader.close()
            if store_snapshot(fixture.daemon.root) != before:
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

            started = time.monotonic()
            connection = proxy.connection(operator=True)
            try:
                connection.request(
                    "GET",
                    "/_inspect?slot=0",
                    headers={"Authorization": proxy.authorization("operator")},
                )
                response = connection.getresponse()
                capture = response.read()
                if response.status != 200:
                    raise RuntimeError("protected operator capture failed")
            finally:
                connection.close()
            write_json(
                evidence / "operator-observation.json",
                {
                    "seconds": time.monotonic() - started,
                    "capture_bytes": len(capture),
                    "scope": "one end-to-end authenticated TLS observation, including authentication, not metadata-only or saturation cost",
                },
            )
            write_json(evidence / "operator-capture.json", json.loads(capture))
        finally:
            try:
                if fixture is not None:
                    fixture.close()
            finally:
                try:
                    proxy.stop()
                finally:
                    reject_retained_credentials(evidence, proxy.sensitive_values())
    write_json(
        evidence / "completed.json",
        {"completed": True, "transport": "nginx-tls-unix", "roles": ["writer", "reader"]},
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    arguments = parser.parse_args()
    evidence = arguments.output.resolve()
    evidence.mkdir(parents=True, exist_ok=False)
    run(evidence)


if __name__ == "__main__":
    main()
