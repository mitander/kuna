"""Command and compiler observations retained for diagnosis."""

from typing import TypedDict


class CommandResult(TypedDict):
    argv: list[str]
    exit_code: int
    seconds: float


class BuildResult(CommandResult, total=False):
    binary_sha256: str
    artifact_manifest: dict[str, str]
    wrapper: str
    username: str | None
    read_only: bool
    rustflags: str | None
    stats: dict[str, object]
