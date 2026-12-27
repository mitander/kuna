"""Own one client's commands, sccache session and diagnostic build records."""

import sys
from contextlib import ExitStack
from pathlib import Path

from kuna_tooling.client.command import ClientCommands
from kuna_tooling.client.records import CommandResult
from kuna_tooling.client.sccache import SccacheSession
from kuna_tooling.measurement import write_json
from kuna_tooling.terminal import event


class ClientFixture:
    def __init__(
        self,
        work: Path,
        evidence: Path,
        *,
        cache_endpoint: str,
        socket_path: Path | None = None,
        webdav_credentials: tuple[str, str] | None = None,
        webdav_read_only: bool = False,
        tls_ca: Path | None = None,
    ) -> None:
        self.work = work
        self.evidence = evidence
        self.commands = ClientCommands(Path.cwd(), evidence)
        self.session = SccacheSession(
            work,
            self.commands,
            socket_path=socket_path,
            webdav_credentials=webdav_credentials,
            webdav_read_only=webdav_read_only,
            tls_ca=tls_ca,
        )
        self.cache_endpoint = cache_endpoint
        self.results: list[dict[str, object]] = []

    def save_result(self, name: str, result: CommandResult) -> None:
        self.results.append({"name": name, **result})
        write_json(self.evidence / "results.json", self.results)
        # Arguments and tool-supplied statistics belong only in the redacted evidence tree.
        event(sys.stdout, "saved", name, f"exit {result['exit_code']}")

    def close(self) -> None:
        with ExitStack() as cleanup:
            cleanup.callback(self.commands.close)
            cleanup.callback(self.session.stop, "cleanup")
