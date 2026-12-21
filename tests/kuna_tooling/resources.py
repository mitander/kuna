"""Keep fixture roots until every registered resource has retired, including after failure."""

import shutil
import sys
import tempfile
import threading
from collections.abc import Callable
from contextlib import ExitStack, suppress
from pathlib import Path
from types import TracebackType
from typing import Literal

from kuna_tooling.terminal import event, printable


def retire_thread(thread: threading.Thread, *, timeout_seconds: float = 10) -> None:
    """Join an owned started thread, rejecting a timeout rather than treating it as retirement."""
    thread.join(timeout=timeout_seconds)
    if thread.is_alive():
        raise RuntimeError("fixture thread did not retire")


class FixtureResources:
    """Own dependent roots and retirement callbacks. Context entry is single-use.

    Independent callbacks are all attempted in reverse registration order. Callbacks must be safe to
    retry, including those that already succeeded: a later retry also repeats final redaction after
    previously unresolved work. Roots have no garbage-collection cleanup that could erase a
    still-running resource's shutdown path.
    """

    def __init__(self) -> None:
        self._retirements: list[Callable[[], None]] = []
        self._roots: list[Path] = []
        self._entered = False

    def __enter__(self) -> "FixtureResources":
        if self._entered:
            raise RuntimeError("fixture resource scopes cannot be reused")
        self._entered = True
        return self

    def __exit__(
        self,
        error_type: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> Literal[False]:
        self.close()
        return False

    def directory(self, *, prefix: str, parent: Path | None = None) -> Path:
        root = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))
        self._roots.append(root)
        return root

    def callback(self, retire: Callable[[], None]) -> None:
        self._retirements.append(retire)

    def _remove_root(self, root: Path) -> None:
        shutil.rmtree(root)
        self._roots.remove(root)

    def close(self) -> None:
        """Attempt independent retirements/removals, retaining unresolved work for explicit retry."""
        try:
            with ExitStack() as retirements:
                for retire in self._retirements:
                    retirements.callback(retire)
            self._retirements.clear()

            with ExitStack() as root_removals:
                for root in self._roots:
                    root_removals.callback(self._remove_root, root)
        except BaseException:
            event(sys.stderr, "failed", "fixture cleanup")
            with suppress(OSError, ValueError):
                for root in self._roots:
                    print(f"  retained root: {printable(root)}", file=sys.stderr)
            raise
