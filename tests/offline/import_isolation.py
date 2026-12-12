"""Check import boundaries before other tests can populate the interpreter's module cache."""

import os
import subprocess
import sys
from pathlib import Path


def assert_import_isolated(statement: str, *, forbidden: set[str]) -> None:
    probe = (
        "import sys\n"
        f"{statement}\n"
        f"unexpected = {forbidden!r} & sys.modules.keys()\n"
        "if unexpected: raise SystemExit(f'unexpected imports: {sorted(unexpected)}')"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(f"{statement} exited {result.returncode}: {result.stderr}")
