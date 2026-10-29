"""Compare a refused lookup with a response-free lookup using the compiler probe.

This is a compiler-command experiment, not whole-build outage qualification.
Startup capability checks are skipped explicitly. The investigation never releases
its stalled request to help fallback, except for a watchdog that fails the experiment.
No Kuna backend, ripgrep build or supported client relay is involved.
"""

import argparse
import hashlib
import os
import re
import subprocess
import tempfile
import threading
import time
from contextlib import ExitStack
from pathlib import Path

from kuna_tooling.client_fixture import ClientFixture
from kuna_tooling.compiler_probe import CompilerProbe, require_probe_output
from kuna_tooling.lookup_proxy import LookupProxy
from kuna_tooling.measurement import write_json
from kuna_tooling.server import unused_port

STALL_WATCHDOG_SECONDS = 90


def run(evidence: Path, *, read_timeout_seconds: int | None = None) -> None:
    with ExitStack() as cleanup:
        directory = cleanup.enter_context(tempfile.TemporaryDirectory(prefix="kuna-lookup-"))
        proxy = LookupProxy(unused_port(), evidence / "http.jsonl")
        # Keep construction failure covered before transferring the serving lifetime to the fixture.
        cleanup.callback(proxy.server_close)
        fixture = ClientFixture(
            Path(directory),
            evidence,
            proxy=proxy,
            skip_cache_check=True,
            read_timeout_seconds=read_timeout_seconds,
        )
        cleanup.callback(fixture.close)
        probe = CompilerProbe(fixture)
        watchdog: threading.Timer | None = None
        try:
            reference = probe.reference()
            write_json(
                evidence / "identity.json",
                {
                    "sccache_sha256": hashlib.sha256(
                        Path(fixture.session.binary).read_bytes()
                    ).hexdigest(),
                    "sccache_version": subprocess.check_output(
                        [fixture.session.binary, "--version"], text=True, timeout=10
                    ).strip(),
                    "rustc": subprocess.check_output(["rustc", "-vV"], text=True, timeout=10),
                    "probe_source": (fixture.work / "probe.rs").read_text(),
                    "cache_environment": {
                        name: value
                        for name, value in fixture.cache_environment(
                            probe.compiler_settings()
                        ).items()
                        if name.startswith("SCCACHE_")
                    },
                    "scope": "compiler command only; excludes daemon startup and retirement",
                    "watchdog_seconds": STALL_WATCHDOG_SECONDS,
                },
            )

            def release_stalled_request() -> None:
                try:
                    write_json(
                        evidence / "watchdog-release.json",
                        {"released_at_seconds": time.monotonic()},
                    )
                finally:
                    proxy.stall_release.set()

            comparisons: dict[str, dict[str, float]] = {}
            for name in ("fast-error", "stalled-lookup"):
                if name == "stalled-lookup":
                    proxy.is_stall_armed = True
                    watchdog = threading.Timer(STALL_WATCHDOG_SECONDS, release_stalled_request)
                    watchdog.start()
                result = probe.run(name)
                if watchdog is not None:
                    watchdog.cancel()
                    watchdog.join()
                require_probe_output(result, reference)
                comparisons[name] = {
                    "uncached_command_seconds": reference["seconds"],
                    "cached_command_seconds": result["seconds"],
                    "additional_command_seconds": result["seconds"] - reference["seconds"],
                }
                write_json(evidence / "summary.json", comparisons)
            if proxy.stall_release.is_set():
                raise RuntimeError("stalled lookup required watchdog assistance")
        finally:
            if watchdog is not None:
                watchdog.cancel()
                watchdog.join()

    # Cleanup releases and joins the stalled handler before its final record is inspected.
    runtime_key_path = r"/rust-ci/v1/[0-9a-f]/[0-9a-f]/[0-9a-f]/[0-9a-f]{64}"
    fast_errors = [
        record
        for record in proxy.records
        if record["phase"] == "fast-error" and record["method"] == "GET"
    ]
    if not fast_errors or any(
        record.get("status") != 502
        or record.get("error") != "ConnectionRefusedError"
        or re.fullmatch(runtime_key_path, record["path"]) is None
        for record in fast_errors
    ):
        raise RuntimeError("fast-error control did not observe refused cache-key requests")
    stalls = [record for record in proxy.records if record.get("fault") == "stalled-get"]
    if len(stalls) != 1:
        raise RuntimeError("expected exactly one retained stalled lookup")
    stall = stalls[0]
    if (
        stall["phase"] != "stalled-lookup"
        or stall["method"] != "GET"
        or re.fullmatch(runtime_key_path, stall["path"]) is None
        or "status" not in stall
        or stall["status"] is not None
        or stall.get("forwarded_bytes") != 0
        or stall.get("response_bytes") != 0
    ):
        raise RuntimeError("lookup fault was not a response-free runtime stall")
    write_json(
        evidence / "observations-completed.json",
        {"completed": True, "whole_build_qualification": False},
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--read-timeout-seconds", type=int)
    arguments = parser.parse_args()
    evidence = Path(os.environ["KUNA_ARTIFACT_DIR"]).resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    if any(evidence.iterdir()):
        parser.error("artifact directory must be empty")
    run(evidence, read_timeout_seconds=arguments.read_timeout_seconds)


if __name__ == "__main__":
    main()
