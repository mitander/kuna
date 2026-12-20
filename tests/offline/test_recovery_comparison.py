"""Challenge recovery inputs, child retirement and pairing without Linux process metrics."""

import hashlib
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kuna_tooling.benchmark import recovery
from kuna_tooling.benchmark.recovery_evidence import (
    Sample,
    check_hit,
    check_inspection,
    check_miss,
    check_store,
    compare,
)
from kuna_tooling.evidence_json import object_record
from kuna_tooling.measurement import StoredObject, StoreSnapshot
from kuna_tooling.server import Daemon


class RecoveryObservationTests(unittest.TestCase):
    def test_exact_hit_and_object_miss(self) -> None:
        value: StoredObject = {"body_bytes": 3, "sha256": hashlib.sha256(b"abc").hexdigest()}
        check_hit((200, b"abc"), value)
        with self.assertRaisesRegex(ValueError, "incorrect recovered hit"):
            check_hit((200, b"abd"), value)

        check_miss((404, b""))
        for response in ((200, b"abc"), (404, b"not found\n"), (503, b"")):
            with self.subTest(response=response), self.assertRaisesRegex(ValueError, "object miss"):
                check_miss(response)

    def test_inspection_requires_owned_pid_and_exact_charges(self) -> None:
        def inspect(pid: int, stored: int, reserved: int) -> tuple[int, int]:
            core = {"stored_bytes": stored, "reserved_bytes": reserved}
            return check_inspection({"process_id": pid, "core": core}, 123, 4096)

        self.assertEqual(inspect(123, 16_973_824, 0), (16_973_824, 0))
        with self.assertRaisesRegex(ValueError, "PID"):
            inspect(124, 16_973_824, 0)
        for stored, reserved in ((16_973_825, 0), (16_973_823, 0), (16_973_824, 1)):
            with (
                self.subTest(stored=stored, reserved=reserved),
                self.assertRaisesRegex(ValueError, "charges"),
            ):
                inspect(123, stored, reserved)

    def test_balanced_inventory_with_swapped_keys_is_rejected(self) -> None:
        expected: dict[str, StoredObject] = {
            f"{i:064x}": {"body_bytes": 4096, "sha256": f"{i:064x}"} for i in range(4096)
        }
        observed = expected.copy()
        snapshot: StoreSnapshot = {
            "objects": observed,
            "metadata_records": 4096,
            "probe": None,
            "body_bytes": 16_777_216,
            "charged_bytes": 16_973_824,
            "allocated_file_bytes": 33_554_432,
        }
        check_store(snapshot, expected, 4096)
        a, b = "0" * 64, "0" * 63 + "1"
        observed[a], observed[b] = expected[b], expected[a]
        with self.assertRaisesRegex(ValueError, "inventory"):
            check_store(snapshot, expected, 4096)


class RecoveryPairTests(unittest.TestCase):
    def setUp(self) -> None:
        self.samples: list[Sample] = []
        for block in range(8):
            for files, slots in ((256, 256), (256, 4096), (1024, 4096), (4096, 4096)):
                pair = ["candidate", "reference"]
                if block % 2:
                    pair.reverse()
                for arm in pair:
                    ticks = 100 if arm == "reference" else 80
                    if not block:
                        ticks //= 2
                    misses = 8192 if not block else 16384
                    self.samples.append(
                        {
                            "files": files,
                            "entries_max": slots,
                            "block": block,
                            "arm": arm,
                            "pid": 1 + len(self.samples),
                            "core_pool_bytes": 40320 if slots == 256 else 624000,
                            "startup_seconds": 1 if arm == "reference" else 0.75,
                            "startup_cpu_ticks": 1,
                            "misses": misses,
                            "miss_seconds": 3,
                            "miss_cpu_ticks": ticks,
                            "verified_hits": files,
                            "stored_bytes": 16_777_216 + 48 * files,
                            "reserved_bytes": 0,
                            "retired": True,
                        }
                    )

    def test_differences_follow_arms_not_execution_order_and_respect_tick_resolution(self) -> None:
        first = compare(self.samples, 100, 1e-9)[0]
        self.assertEqual(object_record(first["startup_seconds"])["paired_differences"], [-0.25] * 7)
        self.assertIs(object_record(first["startup_cpu_seconds"])["inconclusive"], True)
        self.assertIs(object_record(first["cpu_seconds_per_miss"])["inconclusive"], False)
        self.samples[9]["miss_cpu_ticks"] = 49
        first = compare(self.samples, 100, 1e-9)[0]
        self.assertIs(object_record(first["cpu_seconds_per_miss"])["inconclusive"], True)

    def test_cpu_resolution_is_decided_in_ticks_before_conversion_to_seconds(self) -> None:
        for start, other_start, misses, inconclusive in (
            (30, 28, 96, True),
            (28, 26, 96, True),  # Subtracting the converted seconds rounds above two ticks.
            (30, 27, 95, False),
            (30, 1, 49, True),
        ):
            with self.subTest(start=start, other_start=other_start, misses=misses):
                for sample in self.samples:
                    if sample["block"]:
                        reference = sample["arm"] == "reference"
                        sample["startup_cpu_ticks"] = start if reference else other_start
                        sample["miss_cpu_ticks"] = 100 if reference else misses
                first = compare(self.samples, 100, 1e-9)[0]
                startup = object_record(first["startup_cpu_seconds"])
                per_miss = object_record(first["cpu_seconds_per_miss"])
                self.assertIs(startup["inconclusive"], inconclusive)
                self.assertIs(per_miss["inconclusive"], inconclusive)
                self.assertEqual(startup["median_difference"], (other_start - start) / 100)
                self.assertEqual(per_miss["median_difference"], (misses - 100) / (100 * 16384))

    def test_missing_duplicate_unmatched_and_unretired_arms_fail_closed(self) -> None:
        for incomplete in (self.samples[:-1], [*self.samples[:-1], self.samples[-2]]):
            with self.assertRaisesRegex(ValueError, "recovery samples"):
                compare(incomplete, 100, 1e-9)
        self.samples[-1]["misses"] -= 1
        with self.assertRaisesRegex(ValueError, "miss count"):
            compare(self.samples, 100, 1e-9)
        self.samples[-1]["misses"] += 1
        self.samples[-1]["retired"] = False
        with self.assertRaisesRegex(ValueError, "retire"):
            compare(self.samples, 100, 1e-9)


class RecoveryRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.binary = self.root / "kuna"
        self.binary.write_bytes(b"executable")
        self.manifest = self.root / "source-sha256.txt"
        self.manifest.write_bytes(b"manifest")

    def run_pair(self, binary: Path, manifest: Path, output: Path) -> None:
        args = [
            "recovery",
            "--reference",
            str(binary),
            str(manifest),
            "--candidate",
            str(self.binary),
            str(self.manifest),
            "--output",
            str(output),
        ]
        with patch.object(sys, "argv", args), patch("platform.system", return_value="Linux"):
            recovery.main()

    def test_unsafe_build_inputs_fail_before_measurement(self) -> None:
        source = self.root / "source"
        (source / "build").mkdir(parents=True)
        file = source / "build" / "input"
        file.write_bytes(b"input")
        link = self.root / "link"
        link.symlink_to(file)
        alias = self.root / "alias"
        alias.symlink_to(source, target_is_directory=True)
        hard_link = self.root / "hard-link"
        (self.root / "original").write_bytes(b"original")
        hard_link.hardlink_to(self.root / "original")
        fifo = self.root / "fifo"
        os.mkfifo(fifo)
        oversized = self.root / "oversized"

        for is_binary, limit in ((True, 128 * 1024**2), (False, 4 * 1024**2)):
            with oversized.open("wb") as stream:
                stream.truncate(limit + 1)
            for i, path in enumerate(
                (
                    link,
                    alias / "build" / "input",
                    source / ".." / "kuna",
                    hard_link,
                    fifo,
                    oversized,
                )
            ):
                binary, manifest = (path, self.manifest) if is_binary else (self.binary, path)
                with (
                    self.subTest(path=path, is_binary=is_binary),
                    patch.object(Path, "read_bytes", side_effect=AssertionError("unbounded read")),
                    patch.object(recovery, "measurement_identity_for") as identify,
                    patch.object(subprocess, "Popen") as spawn,
                ):
                    with self.assertRaises((ValueError, OSError)):
                        self.run_pair(binary, manifest, self.root / f"out-{is_binary}-{i}")
                    identify.assert_not_called()
                    spawn.assert_not_called()

    def test_sigterm_during_spawn_or_measurement_reaps_child_before_removing_root(self) -> None:
        # An absent runner handler must fail the test, not terminate the test process.
        previous = signal.signal(signal.SIGTERM, signal.SIG_IGN)
        self.addCleanup(signal.signal, signal.SIGTERM, previous)
        handlers = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGALRM)}
        for during_spawn in (True, False):
            with self.subTest(during_spawn=during_spawn):
                self.check_interruption(during_spawn=during_spawn)
                self.assertEqual({s: signal.getsignal(s) for s in handlers}, handlers)

    def check_interruption(self, *, during_spawn: bool) -> None:
        stop, alarm = Daemon.stop, signal.alarm
        children: list[subprocess.Popen[bytes]] = []
        roots: list[Path] = []

        def spawn(command: list[str], *, stderr: int) -> subprocess.Popen[bytes]:
            roots.append(Path(command[1]).parent)
            child = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"], stderr=stderr
            )
            children.append(child)
            if during_spawn:
                signal.raise_signal(signal.SIGTERM)
            return child

        def arm(seconds: int) -> int:
            if seconds and not during_spawn:
                signal.raise_signal(signal.SIGTERM)
            return alarm(seconds)

        def retire(daemon: Daemon, *, crash: bool = False) -> None:
            self.assertTrue(daemon.root.exists())
            signal.raise_signal(signal.SIGTERM)
            stop(daemon, crash=crash)

        output = self.root / f"result-{during_spawn}"
        try:
            with (
                patch.object(recovery, "measurement_identity_for", return_value={}) as identify,
                patch.object(recovery, "CASES", ((256, 256),)),
                patch("kuna_tooling.server.unused_port", return_value=0),
                patch.object(recovery, "subprocess", Popen=spawn, PIPE=subprocess.PIPE),
                patch.object(signal, "alarm", arm),
                patch.object(Daemon, "stop", retire),
                self.assertRaises(SystemExit) as interrupted,
            ):
                self.run_pair(self.binary, self.manifest, output)
            self.assertEqual(interrupted.exception.code, 128 + signal.SIGTERM)
            self.assertEqual(len(children), 1)
            self.assertEqual(children[0].returncode, -signal.SIGKILL)
            with self.assertRaises(ChildProcessError):
                os.waitpid(children[0].pid, os.WNOHANG)
            self.assertFalse(roots[0].exists())
            self.assertTrue((output / "failure.json").exists())
            self.assertFalse((output / "comparison.json").exists())
            self.assertEqual(
                identify.call_args.args[:2],
                (
                    hashlib.sha256(b"executable").hexdigest(),
                    hashlib.sha256(b"manifest").hexdigest(),
                ),
            )
        finally:
            for child in children:
                child.kill()
                child.wait(timeout=5)
