"""Check or run an explicitly trusted, digest-pinned two-host recipe on the operator's Mac."""

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import BinaryIO

from kuna_tooling.evidence_json import array, count, digest, object_record, require
from kuna_tooling.terminal import CommandParser, event, failure

MANIFEST = "observer-sources.json"
ARCHIVE = "kuna-linux-x86_64.tar.gz"
CONTROL = "control-identity.json"
WORKLOAD = "workload-control.json"
BUNDLE = "observer.zip"
DRIVER = "run-campaign.py"
REPORT = "campaign-reconciliation.json"


def _copy_and_hash(source: BinaryIO, destination: BinaryIO | None) -> str:
    checksum = hashlib.sha256()
    while chunk := source.read(1024 * 1024):
        checksum.update(chunk)
        if destination is not None:
            destination.write(chunk)
    return checksum.hexdigest()


def _inputs(recipe: Path, expected: str) -> tuple[bytes, dict[str, str]]:
    raw = (recipe / MANIFEST).read_bytes()
    require(hashlib.sha256(raw).hexdigest() == digest(expected), "recipe manifest digest differs")
    inputs = {name: digest(value) for name, value in object_record(json.loads(raw)).items()}
    require({ARCHIVE, CONTROL, WORKLOAD, BUNDLE, DRIVER} <= inputs.keys(), "missing recipe input")
    for name in inputs:
        # Never stage a result, guest identity, pyc or startup hook from a previous run.
        if name not in {ARCHIVE, CONTROL, WORKLOAD, BUNDLE}:
            require(
                re.fullmatch(r"(?:source/tests/kuna_tooling/)?[a-zA-Z0-9_-]+\.py", name)
                is not None,
                "unexpected recipe input path",
            )
    return raw, inputs


def _check_result(output: Path, inputs: dict[str, str]) -> None:
    report = object_record(json.loads((output / REPORT).read_bytes()))
    require(
        report.get("archive_sha256") == inputs[ARCHIVE]
        and report.get("workload_sha256") == inputs[WORKLOAD],
        "result is not for the selected candidate and workload",
    )
    windows = [object_record(value) for value in array(report.get("windows"))]
    require(
        [row.get("window") for row in windows]
        == [f"{n}-{pressure}" for n in range(3) for pressure in ("byte", "entry")],
        "missing or duplicate capacity window",
    )
    require(
        all(
            count(row.get("successes")) == 1200 and count(row.get("retention")) == 16
            for row in windows
        ),
        "incomplete capacity window",
    )


def qualify(recipe: Path, expected: str, *, output: Path | None) -> None:
    """Without an output directory this only reads inputs. A run consumes a new directory once."""
    recipe = recipe.resolve(strict=True)
    raw, inputs = _inputs(recipe, expected)
    if output is not None:
        output = output.parent.resolve(strict=True) / output.name
        require(not output.is_relative_to(recipe), "keep run state outside the recipe")
        output.mkdir(mode=0o700, exist_ok=False)
        event(sys.stdout, "running", "two-host qualification", f"private directory: {output}")
        (output / MANIFEST).write_bytes(raw)

    for name, checksum in inputs.items():
        path = recipe / name
        require(
            path.resolve(strict=True) == path and path.is_file(), "expected a regular recipe input"
        )
        with path.open("rb") as source:
            if output is None:
                observed = _copy_and_hash(source, None)
            else:
                target = output / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as dest:
                    observed = _copy_and_hash(source, dest)
        require(observed == checksum, f"recipe input differs: {name}")

    control = object_record(json.loads(((output or recipe) / CONTROL).read_bytes()))
    for name, key in (
        (ARCHIVE, "archive_sha256"),
        (WORKLOAD, "workload_sha256"),
        (BUNDLE, "observer_bundle_sha256"),
    ):
        require(control.get(key) == inputs[name], f"{name} does not match the loopback control")
    print(
        f"recipe verified (SHA-256)\n  recipe: {expected}\n  archive: {inputs[ARCHIVE]}", flush=True
    )
    if output is None:
        return

    # The reviewed driver owns guest/relay deadlines, retirement and independent reconciliation.
    # On a lost acknowledgement or an interrupted run, keep this directory. Never submit again.
    env = {
        "PATH": os.defpath + ":/usr/sbin:/sbin",
        "HOME": str(Path.home()),
        "KUNA_OBSERVER_SHA256": expected,
    }
    if agent := os.environ.get("SSH_AUTH_SOCK"):
        env["SSH_AUTH_SOCK"] = agent
    subprocess.run([sys.executable, "-ESBu", str(output / DRIVER)], cwd=output, env=env, check=True)
    _check_result(output, inputs)
    event(
        sys.stdout, "passed", "two-host qualification", "6 windows verified", str(output / REPORT)
    )


def main() -> None:
    parser = CommandParser(description=__doc__)
    parser.add_argument("action", choices=("check", "run"))
    parser.add_argument(
        "recipe", type=Path, help="private recipe directory, not a results directory"
    )
    parser.add_argument(
        "--sha256", required=True, help="independently reviewed recipe manifest digest"
    )
    parser.add_argument("--output", type=Path, help="new private run directory, required for run")
    args = parser.parse_args()
    if (args.action == "run") != (args.output is not None):
        parser.error("--output is required for run and is not accepted for check")
    if args.action == "run" and sys.platform != "darwin":
        parser.error("run requires the selected trusted Mac")
    os.umask(0o077)
    try:
        qualify(args.recipe, args.sha256, output=args.output)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        failure(sys.stderr, "two-host " + args.action, error)
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
