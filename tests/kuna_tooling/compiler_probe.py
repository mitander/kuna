"""Exercise a tiny Rust compilation independently of any Cargo workload.

Probe output from sccache, including dep-info, is compared with a local uncached reference.
`cached` selects sccache, even when the backend is unavailable. Scenarios pass an existing
session environment to arrange faults after startup without the probe choosing when to inject them.
"""

import hashlib
import shutil
from typing import Literal, overload

from kuna_tooling.client_fixture import ClientFixture
from kuna_tooling.client_records import CachedProbeResult, ProbeResult
from kuna_tooling.measurement import write_json

PROBE_SOURCE = "pub fn cached_value() -> u32 { 42 }\n"


class CompilerProbe:
    def __init__(self, fixture: ClientFixture) -> None:
        self.fixture = fixture

    def compiler_settings(self) -> dict[str, str]:
        # Preserve compiler-visible inputs even when this probe runs without Cargo.
        return {"CARGO_TARGET_DIR": str(self.fixture.work / "target"), "CARGO_INCREMENTAL": "0"}

    def reference(self) -> ProbeResult:
        """Write the valid source and compile it without sccache."""
        (self.fixture.work / "probe.rs").write_text(PROBE_SOURCE)
        return self.run("probe-uncached-reference", cached=False)

    def invalid_source(self) -> None:
        source = self.fixture.work / "probe.rs"
        source.write_text("pub fn cached_value() -> u32 { not_valid_rust }\n")
        try:
            self.run("invalid-source", expect_success=False)
        finally:
            source.write_text(PROBE_SOURCE)

    @overload
    def run(
        self,
        name: str,
        *,
        cached: Literal[True] = True,
        environment: dict[str, str] | None = None,
        expect_success: bool = True,
    ) -> CachedProbeResult: ...

    @overload
    def run(
        self,
        name: str,
        *,
        cached: Literal[False],
        environment: dict[str, str] | None = None,
        expect_success: bool = True,
    ) -> ProbeResult: ...

    @overload
    def run(
        self,
        name: str,
        *,
        cached: bool,
        environment: dict[str, str] | None = None,
        expect_success: bool = True,
    ) -> ProbeResult: ...

    def run(
        self,
        name: str,
        *,
        cached: bool = True,
        environment: dict[str, str] | None = None,
        expect_success: bool = True,
    ) -> ProbeResult | CachedProbeResult:
        fixture = self.fixture
        output_root = fixture.work / "probe-output"
        if output_root.exists():
            shutil.rmtree(output_root)
        output_root.mkdir()

        if environment is None:
            settings = self.compiler_settings()
            environment = (
                fixture.start_cache(name, overrides=settings)
                if cached
                else fixture.session.environment(settings)
            )

        arguments = [
            "rustc",
            "--crate-name",
            "cache_probe",
            "--crate-type",
            "lib",
            "--emit",
            "link,dep-info",
            str(fixture.work / "probe.rs"),
            "--out-dir",
            str(output_root),
        ]
        if cached:
            arguments.insert(0, fixture.session.binary)
        command_result = fixture.session.command(
            arguments, name, environment=environment, expect_success=expect_success
        )

        statistics = fixture.session.stats(name, environment) if cached else None
        artifact_path = output_root / "libcache_probe.rlib"
        probe_result: ProbeResult = {
            **command_result,
            "artifact_sha256": (
                hashlib.sha256(artifact_path.read_bytes()).hexdigest()
                if artifact_path.exists()
                else None
            ),
            "artifact_manifest": {
                path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                for path in sorted(output_root.iterdir())
                if path.is_file()
            },
        }
        if statistics is not None:
            probe_result["stats"] = statistics

        if cached:
            fixture.session.stop(name)
            fixture.save_result(name, probe_result)
        else:
            write_json(fixture.evidence / "probe-reference.json", probe_result)
        return probe_result
