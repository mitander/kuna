#!/usr/bin/env python3
"""Developer entry point for Kuna qualification, experiments and evidence checks."""

import sys

sys.dont_write_bytecode = True
from kuna_tooling.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
