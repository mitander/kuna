"""Exercise probe imports and outputs in a fresh interpreter without loading workloads."""

import importlib
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch


def main() -> None:
    importlib.import_module("kuna_tooling.client_lookup")
    from kuna_tooling.client_fixture import ClientFixture
    from kuna_tooling.compiler_probe import CompilerProbe

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        with (
            patch.dict(os.environ, {"SCCACHE_BINARY": "/fixture/sccache"}),
            patch("kuna_tooling.client_fixture.unused_port", return_value=12345),
        ):
            fixture = ClientFixture(root, root, mode="direct")

        def compile_probe(arguments: list[str], name: str, **kwargs: object) -> dict[str, int]:
            if arguments[0] != "rustc":
                raise RuntimeError("uncached probe did not use rustc")
            output = Path(arguments[-1])
            (output / "libcache_probe.rlib").write_bytes(b"archive")
            (output / "cache_probe.d").write_bytes(b"dependencies")
            return {"exit_code": 0}

        try:
            with patch.object(fixture.session, "command", side_effect=compile_probe):
                reference = CompilerProbe(fixture).reference()
            if set(reference["artifact_manifest"]) != {"libcache_probe.rlib", "cache_probe.d"}:
                raise RuntimeError("probe lost an output")
        finally:
            fixture.close()

    if {"kuna_tooling.client", "kuna_tooling.ripgrep"} & sys.modules.keys():
        raise RuntimeError("probe or lookup loaded a workload scenario")


if __name__ == "__main__":
    main()
