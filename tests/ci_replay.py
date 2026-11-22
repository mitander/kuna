"""Hand the hosted check's replay between steps through an owned loopback Kuna store."""

import argparse
import hashlib
from pathlib import Path

from kuna_tooling.server import Daemon, object_path


def publish(daemon: Daemon, path: str, source: Path) -> str:
    body = source.read_bytes()
    if not body:
        raise ValueError("cannot publish an empty replay")
    digest = hashlib.sha256(body).hexdigest()
    status, _ = daemon.request("PUT", path, body)
    if status != 201:
        raise RuntimeError(f"replay PUT returned {status}")
    return digest


def restore(daemon: Daemon, path: str, destination: Path, expected: str) -> None:
    status, body = daemon.request("GET", path)
    if status != 200:
        raise RuntimeError(f"replay GET returned {status}")
    if hashlib.sha256(body).hexdigest() != expected:
        raise ValueError("fetched replay differs from producer SHA-256")
    with destination.open("xb") as output:
        output.write(body)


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
    path = object_path(hashlib.sha256(args.run_key.encode()).hexdigest())
    daemon = Daemon(args.store)
    try:
        daemon.start()
        if args.command == "publish":
            print(publish(daemon, path, args.source))
        else:
            restore(daemon, path, args.destination, args.expected_sha256)
    finally:
        daemon.stop()


if __name__ == "__main__":
    main()
