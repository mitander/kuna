"""Validate only the JSON shapes consumed by retained-evidence checks, not acceptance schemas."""

import re
from typing import TypeGuard


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def digest(value: object) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError("invalid SHA-256 identity")
    return value


def count(value: object) -> int:
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ValueError("invalid observation count")
    return value


def _is_mapping(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def _is_array(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def _has_string_keys(value: dict[object, object]) -> TypeGuard[dict[str, object]]:
    return all(isinstance(key, str) for key in value)


def object_record(value: object) -> dict[str, object]:
    if not _is_mapping(value) or not _has_string_keys(value):
        raise ValueError("expected JSON object with string keys")
    return value


def array(value: object) -> list[object]:
    if not _is_array(value):
        raise ValueError("expected JSON array")
    return value


def records(value: object) -> list[dict[str, object]]:
    return [object_record(item) for item in array(value)]


def text(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("expected JSON string")
    return value


def integer(value: object) -> int:
    if type(value) is not int:
        raise ValueError("expected JSON integer")
    return value


def number(value: object) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("expected JSON number")
    return value
