"""Read result files with limits on file size, read count and total bytes.

The caller must keep the directory tree unchanged. Descriptor-relative reads reject links and
special files but don't provide an atomic snapshot. The caller decides what the results mean.
"""

import hashlib
import json
import os
import stat
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import BinaryIO

from kuna_tooling.evidence_json import object_record, require

JSON_BYTES_MAX = 4 * 1024 * 1024
RETAINED_BINARY_BYTES_MAX = 128 * 1024 * 1024
FILE_READ_BYTES_TOTAL_MAX = 512 * 1024 * 1024
FILE_READ_COUNT_MAX = 4000


class EvidenceFiles:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.file_read_bytes_total = 0
        self.file_read_count = 0

    @contextmanager
    def file(
        self, relative: str, file_size_bytes_max: int = JSON_BYTES_MAX
    ) -> Generator[tuple[BinaryIO, int], None, None]:
        require(0 < len(relative.encode()) <= 4096, "invalid evidence path")
        path_parts = relative.split("/")
        require(
            len(path_parts) <= 64
            and all(part not in ("", ".", "..") for part in path_parts)
            and all(character.isprintable() for character in relative),
            "unsafe evidence path",
        )

        self.file_read_count += 1
        require(self.file_read_count <= FILE_READ_COUNT_MAX, "evidence file count exceeds bound")

        with ExitStack() as opened_descriptors:
            directory_fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            opened_descriptors.callback(os.close, directory_fd)
            for part in path_parts[:-1]:
                directory_fd = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory_fd
                )
                opened_descriptors.callback(os.close, directory_fd)
            file_fd = os.open(
                path_parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd
            )
            opened_descriptors.callback(os.close, file_fd)

            file_stat_before = os.fstat(file_fd)
            require(
                stat.S_ISREG(file_stat_before.st_mode) and file_stat_before.st_nlink == 1,
                "evidence must be standalone regular files",
            )
            require(
                file_stat_before.st_size <= file_size_bytes_max, "evidence file exceeds byte bound"
            )
            self.file_read_bytes_total += file_stat_before.st_size
            require(
                self.file_read_bytes_total <= FILE_READ_BYTES_TOTAL_MAX,
                "evidence reads exceed total byte bound",
            )

            # The stream closes its duplicate; the original descriptor still identifies
            # the same file for the post-read check.
            with os.fdopen(os.dup(file_fd), "rb") as stream:
                yield stream, file_stat_before.st_size

            file_stat_after = os.fstat(file_fd)
            require(
                (
                    file_stat_before.st_size,
                    file_stat_before.st_mtime_ns,
                    file_stat_before.st_ctime_ns,
                )
                == (
                    file_stat_after.st_size,
                    file_stat_after.st_mtime_ns,
                    file_stat_after.st_ctime_ns,
                ),
                "evidence changed during verification",
            )

    def read(self, relative: str) -> bytes:
        with self.file(relative) as (stream, file_size_bytes):
            contents_bytes = stream.read(file_size_bytes + 1)
            require(len(contents_bytes) == file_size_bytes, "evidence file size changed")
            return contents_bytes

    def sha256(self, relative: str, file_size_bytes_max: int = JSON_BYTES_MAX) -> str:
        with self.file(relative, file_size_bytes_max) as (stream, file_size_bytes):
            hasher = hashlib.sha256()
            remaining_bytes = file_size_bytes
            while remaining_bytes:
                block = stream.read(min(65536, remaining_bytes))
                require(bool(block), "evidence file truncated")
                hasher.update(block)
                remaining_bytes -= len(block)
            require(not stream.read(1), "evidence file grew")
            return hasher.hexdigest()

    def json(self, relative: str) -> dict[str, object]:
        return object_record(json.loads(self.read(relative)))

    def completed(self, relative: str) -> dict[str, object]:
        completion_record = self.json(relative)
        require(completion_record.get("completed") is True, "missing completion in " + relative)
        return completion_record
