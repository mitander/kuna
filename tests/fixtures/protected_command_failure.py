"""Fail after writing a synthetic fixture credential to the protected client's command log."""

import os
import sys
from pathlib import Path

from kuna_tooling.client_fixture import ClientFixture
from kuna_tooling.client_records import CommandResult
from kuna_tooling.protected_client import reject_retained_credentials
from kuna_tooling.resources import FixtureResources


class SuccessfulResult(CommandResult):
    stats: dict[str, str]


if __name__ == "__main__":
    evidence = Path(os.environ["KUNA_ARTIFACT_DIR"])
    with FixtureResources() as cleanup:
        fixture = ClientFixture(evidence, evidence, cache_endpoint="http://127.0.0.1:12345")
        cleanup.callback(lambda: reject_retained_credentials(evidence, [os.environ["SENTINEL"]]))
        cleanup.callback(fixture.close)
        result: SuccessfulResult = {
            "argv": ["fixture"],
            "exit_code": 0,
            "seconds": 0.1,
            "stats": {"extra": os.environ["SENTINEL"]},
        }
        fixture.save_result("stats", result)
        try:
            fixture.commands.run(
                [
                    sys.executable,
                    "-c",
                    "import os; print(os.environ['SENTINEL']); raise SystemExit(7)",
                ],
                "compile",
                environment=dict(os.environ),
            )
        except RuntimeError as error:
            print(error, file=sys.stderr)
            raise
