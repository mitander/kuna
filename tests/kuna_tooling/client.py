"""Check released sccache against Kuna in a disposable Linux fixture.

Run setup-client.sh inside the pinned ripgrep checkout. Conformance owns the
ordered restart and failure scenarios, not the workloads or resource mechanisms.
"""

import argparse
import hashlib
import json
import os
import tempfile
import time
from pathlib import Path

from kuna_tooling.client_fixture import BACKEND_CAPACITY_BYTES, ClientFixture
from kuna_tooling.compiler_probe import CompilerProbe, require_probe_output
from kuna_tooling.measurement import measurement_identity, write_json
from kuna_tooling.ripgrep import BUILD_JOBS, RipgrepWorkload


class ClientSuite:
    def __init__(self, fixture: ClientFixture) -> None:
        self.fixture = fixture
        self.workload = RipgrepWorkload(fixture)
        self.probe = CompilerProbe(fixture)

    def capture(self, name: str) -> None:
        fixture = self.fixture
        if fixture.daemon is None:
            raise RuntimeError("diagnostic capture requires a running backend")
        status, body = fixture.daemon.request("GET", "/_inspect")
        if status != 200:
            raise RuntimeError("diagnostic capture failed")
        write_json(fixture.evidence / f"{name}-capture.json", json.loads(body))

    def wait_for_interrupted_upload(self) -> None:
        fixture = self.fixture
        if fixture.daemon is None:
            raise RuntimeError("interrupted upload cleanup requires a running backend")
        # A client write failure precedes backend cancellation and physical cleanup.
        # Observe that boundary before offering a new upload for the same key. This
        # never retries a compiler or treats a missing reply as publication failure.
        deadline_seconds = time.monotonic() + 2
        while any(fixture.daemon.root.glob(".upload-*")):
            if time.monotonic() >= deadline_seconds:
                raise RuntimeError("interrupted upload did not retire before repair")
            time.sleep(0.01)

    def run(self) -> None:
        fixture = self.fixture
        fixture.start_backend("cache")
        self.workload.build("uncached-clean", cached=False)
        self.workload.build("populate")
        self.workload.build("warm", expected_hits=33)
        self.capture("warm")

        fixture.stop_backend()
        fixture.start_backend("cache")
        self.workload.build("crash-restart", expected_hits=33)
        fixture.stop_backend()
        fixture.start_backend("empty-cache")
        self.workload.build("empty-restart")

        if fixture.mode == "direct":
            clean_build_results = [
                result for result in fixture.results if "binary_sha256" in result
            ]
            if len({result["binary_sha256"] for result in clean_build_results}) != 1:
                raise RuntimeError("direct clean-build executable hashes differ")
            write_json(
                fixture.evidence / "client-completed.json",
                {"completed": True, "mode": fixture.mode},
            )
            return

        probe_reference = self.probe.reference()
        environment = fixture.start_cache("interrupted", overrides=self.probe.compiler_settings())
        if fixture.proxy is None or fixture.daemon is None:
            raise RuntimeError("trace conformance requires a proxy and Kuna backend")
        fixture.proxy.should_interrupt_next_put = True
        interrupted_probe = self.probe.run("interrupted", environment=environment)
        if interrupted_probe["stats"]["stats"]["cache_write_errors"] != 1:
            raise RuntimeError("interruption did not produce the expected client write failure")

        upload_faults = [record for record in fixture.proxy.records if record.get("fault")]
        if len(upload_faults) != 1:
            raise RuntimeError("expected one interrupted upload")
        upload_fault = upload_faults[0]
        status, body = fixture.daemon.request("GET", upload_fault["path"])
        if status != 404:
            raise RuntimeError(f"incomplete object was visible: {status}, {len(body)} bytes")
        self.capture("interrupted")
        self.wait_for_interrupted_upload()

        fixture.proxy.should_interrupt_next_put = False
        repaired_probe = self.probe.run("repaired")
        warm_probe = self.probe.run("probe-warm")
        for result in (interrupted_probe, repaired_probe, warm_probe):
            require_probe_output(result, probe_reference)
        if sum(warm_probe["stats"]["stats"]["cache_hits"]["counts"].values()) != 1:
            raise RuntimeError("repaired probe did not hit")
        self.probe.qualify_invalid_source()

        environment = fixture.start_cache(
            "unavailable-runtime", overrides=self.probe.compiler_settings()
        )
        fixture.stop_backend()
        unavailable_probe = self.probe.run("unavailable-runtime", environment=environment)
        require_probe_output(unavailable_probe, probe_reference)
        startup_command = fixture.session.command(
            [fixture.session.binary, "--start-server"],
            "unavailable-startup",
            environment=fixture.cache_environment(self.probe.compiler_settings()),
            expect_success=False,
        )
        if startup_command["exit_code"] == 0:
            fixture.session.is_active = True
            raise RuntimeError("unexpected startup success against absent server")
        fixture.save_result("unavailable-startup", startup_command)

        clean_build_results = [result for result in fixture.results if "binary_sha256" in result]
        if len({result["binary_sha256"] for result in clean_build_results}) != 1:
            raise RuntimeError("clean-build executable hashes differ")
        write_json(
            fixture.evidence / "client-completed.json",
            {"completed": True, "builds": len(clean_build_results), "fault": upload_fault},
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("trace", "direct"), default="trace")
    parser.add_argument("--repetitions", type=int, choices=range(1, 6), default=1)
    arguments = parser.parse_args()
    evidence = Path(os.environ["KUNA_ARTIFACT_DIR"]).resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    write_json(
        evidence / "client-identity.json",
        measurement_identity(
            evidence,
            {
                **vars(arguments),
                "build_jobs": BUILD_JOBS,
                "incremental": False,
                "backend_quota_bytes": BACKEND_CAPACITY_BYTES,
                "key_prefix": "rust-ci/v1",
                "sccache_sha256": hashlib.sha256(
                    Path(os.environ["SCCACHE_BINARY"]).read_bytes()
                ).hexdigest(),
            },
        ),
    )
    for repetition in range(arguments.repetitions):
        repetition_evidence = (
            evidence if arguments.repetitions == 1 else evidence / f"repeat-{repetition}"
        )
        repetition_evidence.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="kuna-client-") as work_directory:
            fixture = ClientFixture(Path(work_directory), repetition_evidence, mode=arguments.mode)
            try:
                ClientSuite(fixture).run()
            finally:
                fixture.close()


if __name__ == "__main__":
    main()
