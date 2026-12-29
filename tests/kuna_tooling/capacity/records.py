"""Shared inputs and observations for the sustained capacity trial."""

import hashlib
from dataclasses import dataclass
from typing import Literal, TypedDict


@dataclass(frozen=True)
class Value:
    index: int
    size_bytes: int
    version: int = 0

    @property
    def key(self) -> str:
        return hashlib.sha256(f"standalone-v1/{self.index}".encode()).hexdigest()

    def payload(self) -> bytes:
        return hashlib.shake_256(f"standalone-v1/{self.index}/{self.version}".encode()).digest(
            self.size_bytes
        )


class Operation(TypedDict):
    phase: str
    method: str
    key: str
    version: int
    body_bytes: int
    status: int | None
    request_sha256: str | None
    response_bytes: int | None
    response_sha256: str | None
    outcome: str
    elapsed_ms: float


Pressure = Literal["byte", "entry"]
Work = tuple[str, Value]
Workload = tuple[list[Value], list[Work], list[Value]]
