"""Describe selected history inputs, not execution or acceptance answers."""

from dataclasses import dataclass

METADATA_ENTRIES_MAX = 256
QUOTAS_BYTES = (1024 * 1048576, 16 * 1048576)


@dataclass(frozen=True)
class Revision:
    version: str
    commit: str
    lockfile_sha256: str


REVISIONS = (
    Revision(
        "15.0.0",
        "3a612f88b805e14aef45bfa43e25a54abc6297fc",
        "257bfa1eeacfa4d8222e2c50f9d2f8d15ef07e96adee46eaa87839f3b6cfa3b4",
    ),
    Revision(
        "15.1.0",
        "af60c2de9d85e7f3d81c78601669468cf02dabab",
        "658928bef2455826a883322110547971bb4cf20302cbc79d554149dae27e18a8",
    ),
    Revision(
        "15.2.0",
        "e89fff89ac9af12e8d4ce9d5fd07beb408ca730f",
        "7a7d39cda8a03930e578f1dbb724e055771901842eca239e03b01e19da946a64",
    ),
)


@dataclass(frozen=True)
class BuildInput:
    revision: Revision
    variant: int = 0

    @property
    def name(self) -> str:
        return f"{self.revision.version}-variant-{self.variant}"

    @property
    def rustflags(self) -> str:
        # Unused cfg flags force new cache keys. They don't represent ordinary source changes.
        return f"--cfg=kuna_history_{self.variant}" if self.variant else ""


def build_history() -> list[BuildInput]:
    releases = [BuildInput(revision) for revision in REVISIONS]
    churn = [BuildInput(REVISIONS[-1], variant) for variant in range(1, 9)]
    return [*releases, releases[0], *churn, releases[0], releases[-1], releases[-1]]
