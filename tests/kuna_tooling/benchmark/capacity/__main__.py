"""Run only the sustained trial against a prepared executable and checkout."""

import os
from pathlib import Path

from kuna_tooling.benchmark.capacity.trial import capacity
from kuna_tooling.evidence_files import EvidenceFiles
from kuna_tooling.source import ROOT, source_manifest


def main() -> None:
    evidence = Path(os.environ["KUNA_ARTIFACT_DIR"])
    evidence.mkdir(parents=True, exist_ok=True)
    if any(evidence.iterdir()):
        raise ValueError("capacity results directory must be empty")

    manifest = Path(os.environ["KUNA_SOURCE_MANIFEST"])
    if EvidenceFiles(manifest.parent).read(manifest.name) != source_manifest(ROOT).encode():
        raise ValueError("prepared source differs from checkout")
    capacity(evidence)


if __name__ == "__main__":
    main()
