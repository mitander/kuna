"""Exercise probe imports and outputs in a fresh interpreter without loading workloads."""

import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch


def main() -> None:
    from kuna_tooling.client.compiler_probe import CompilerProbe
    from kuna_tooling.client.fixture import ClientFixture

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        with patch.dict(os.environ, {"SCCACHE_BINARY": "/fixture/sccache"}):
            fixture = ClientFixture(root, root)

        def compile_probe(arguments: list[str], _name: str, **_options: object) -> dict[str, int]:
            if arguments[0] != "rustc":
                raise RuntimeError("uncached probe did not use rustc")
            output_root = Path(arguments[-1])
            (output_root / "libcache_probe.rlib").write_bytes(b"archive")
            (output_root / "cache_probe.d").write_bytes(b"dependencies")
            return {"exit_code": 0}

        try:
            with patch.object(fixture.session, "command", side_effect=compile_probe):
                uncached_reference = CompilerProbe(fixture).reference()
            if uncached_reference["artifact_manifest"] != {
                "libcache_probe.rlib": "0eb3e36bfb24dcd9bb1d1bece1531216b59539a8fde17ee80224af0653c92aa3",
                "cache_probe.d": "2188dfc2d889b53230f6891977d505642d718b940aa3eec23985afb379141dcd",
            }:
                raise RuntimeError("probe output hashes differ")
        finally:
            fixture.close()

    unexpected = {
        "kuna_tooling.client.journey",
        "kuna_tooling.client.ripgrep",
        "kuna_tooling.client.ripgrep_profile",
    } & sys.modules.keys()
    if unexpected:
        raise RuntimeError(f"probe loaded a workload: {unexpected}")


if __name__ == "__main__":
    main()
