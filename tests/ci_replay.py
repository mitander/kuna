"""Publish a replay in one CI step or fetch it in a later step and verify its SHA-256.

Each step starts a fresh loopback server on the same test store.
"""

import argparse
import hashlib
from pathlib import Path

from kuna_tooling.server import Daemon, object_path


def publish(daemon: Daemon, path: str, source: Path) -> str:
    body_bytes = source.read_bytes()
    if not body_bytes:
        raise ValueError("cannot publish an empty replay")
    replay_sha256 = hashlib.sha256(body_bytes).hexdigest()

    status, _ = daemon.request("PUT", path, body_bytes)
    if status != 201:
        raise RuntimeError(f"replay PUT returned {status}")
    return replay_sha256


def restore(daemon: Daemon, path: str, destination: Path, expected: str) -> None:
    status, body_bytes = daemon.request("GET", path)
    if status != 200:
        raise RuntimeError(f"replay GET returned {status}")
    if hashlib.sha256(body_bytes).hexdigest() != expected:
        raise ValueError("fetched replay differs from producer SHA-256")

    with destination.open("xb") as output:
        output.write(body_bytes)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("store", type=Path)
    parser.add_argument("run_key")
    commands = parser.add_subparsers(dest="command", required=True)
    writer = commands.add_parser("publish")
    writer.add_argument("source", type=Path)
    reader = commands.add_parser("restore")
    reader.add_argument("destination", type=Path)
    reader.add_argument("expected_sha256")
    args = parser.parse_args()

    replay_route = object_path(hashlib.sha256(args.run_key.encode()).hexdigest())
    daemon = Daemon(args.store)
    try:
        daemon.start()
        if args.command == "publish":
            print(publish(daemon, replay_route, args.source))
        else:
            restore(daemon, replay_route, args.destination, args.expected_sha256)
    finally:
        daemon.stop()


if __name__ == "__main__":
    main()
