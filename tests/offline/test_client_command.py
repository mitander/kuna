"""Observe client command-group retirement with real disposable processes."""

import io
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import nullcontext, redirect_stderr
from pathlib import Path
from typing import BinaryIO
from unittest.mock import patch

from kuna_tooling.client.command import ClientCommands
from kuna_tooling.client.fixture import ClientFixture
from kuna_tooling.resources import FixtureResources


class CommandLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        environment = patch.dict(os.environ, SCCACHE_BINARY="/fixture/sccache")
        environment.start()
        self.addCleanup(environment.stop)

    def process_retired(self, pid: int) -> bool:
        observation = subprocess.run(
            ["ps", "-p", str(pid), "-o", "stat="],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if observation.stdout.strip():
            observation.check_returncode()
            return observation.stdout.strip().startswith("Z")
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        self.fail(f"ps did not report the state of existing process {pid}: {observation.stderr}")

    def test_timeout_and_interruption_retire_command_tree_not_managed_daemon(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            commands = ClientCommands(root, root)
            daemon = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            try:
                for index, interruption in enumerate(
                    (None, RuntimeError("observation interrupted"), KeyboardInterrupt())
                ):
                    pid_record = root / f"pids-{index}"
                    with self.subTest(index=index):

                        def interrupt_after_launch(
                            _leader_pid: int,
                            _timeout_seconds: float,
                            pid_record: Path = pid_record,
                            interruption: BaseException | None = interruption,
                        ) -> None:
                            deadline = time.monotonic() + 5
                            while not pid_record.exists() or not pid_record.read_text():
                                if time.monotonic() >= deadline:
                                    self.fail("command tree did not start")
                                time.sleep(0.01)
                            if interruption is not None:
                                raise interruption
                            self.fail("no interruption requested")

                        with (
                            patch(
                                "kuna_tooling.client.command._await_exit",
                                side_effect=interrupt_after_launch,
                            )
                            if interruption is not None
                            else nullcontext(),
                            self.assertRaises(
                                type(interruption) if interruption else subprocess.TimeoutExpired
                            ),
                        ):
                            commands.run(
                                [
                                    sys.executable,
                                    str(
                                        Path(__file__).resolve().parents[1]
                                        / "fixtures/command_tree.py"
                                    ),
                                    "parent",
                                    str(pid_record),
                                ],
                                str(index),
                                environment=dict(os.environ),
                                timeout_seconds=1,
                            )

                        command_pids = list(map(int, pid_record.read_text().split()))
                        self.assertEqual(len(command_pids), 2)
                        for pid in command_pids:
                            deadline = time.monotonic() + 5
                            while True:
                                if self.process_retired(pid):
                                    break
                                if time.monotonic() >= deadline:
                                    os.kill(pid, signal.SIGKILL)
                                    self.fail("command-owned process is still running")
                                time.sleep(0.01)

                        leader_pid = command_pids[0]
                        with self.assertRaises(ChildProcessError):
                            os.waitpid(leader_pid, os.WNOHANG)
                        self.assertIsNone(daemon.poll())
            finally:
                daemon.kill()
                daemon.wait(timeout=5)

    def test_leader_exit_retires_child_before_dependent_root_removal(self) -> None:
        script = Path(__file__).resolve().parents[1] / "fixtures/command_tree.py"
        for status, expected_success in ((0, True), (7, True), (7, False)):
            with FixtureResources() as cleanup:
                root = cleanup.directory(prefix="kuna-command-")
                fixture = ClientFixture(root, root, cache_endpoint="http://127.0.0.1:12345")
                cleanup.callback(fixture.close)
                record = root / "pids"
                with (
                    self.assertRaisesRegex(RuntimeError, "status 7")
                    if status and expected_success
                    else nullcontext()
                ):
                    result = fixture.commands.run(
                        [
                            sys.executable,
                            str(script),
                            "parent",
                            str(record),
                            "--exit-status",
                            str(status),
                        ],
                        "leader",
                        environment=dict(os.environ),
                        expect_success=expected_success,
                    )

                    self.assertEqual(result["exit_code"], status)

                child_pid = int(record.read_text().split()[1])
                self.assertTrue(record.with_suffix(".ready").exists())
                record.with_suffix(".release").touch()
                self.assertTrue(self.process_retired(child_pid))
                self.assertFalse(record.with_suffix(".witness").exists())
            self.assertFalse(root.exists())

    def test_sigint_after_launch_before_registration_retires_the_live_group(self) -> None:
        with FixtureResources() as cleanup:
            root = cleanup.directory(prefix="kuna-command-")
            fixture = ClientFixture(root, root, cache_endpoint="http://127.0.0.1:12345")
            cleanup.callback(fixture.close)
            leaders: list[int] = []

            def launch(
                arguments: list[str],
                *,
                cwd: Path,
                env: dict[str, str],
                stdout: BinaryIO,
                stderr: int,
                start_new_session: bool,
            ) -> subprocess.Popen[bytes]:
                process = subprocess.Popen(
                    arguments,
                    cwd=cwd,
                    env=env,
                    stdout=stdout,
                    stderr=stderr,
                    start_new_session=start_new_session,
                )
                leaders.append(process.pid)
                signal.raise_signal(signal.SIGINT)
                return process

            with (
                patch("kuna_tooling.client.command.Popen", side_effect=launch),
                self.assertRaises(KeyboardInterrupt),
            ):
                fixture.commands.run(
                    [sys.executable, "-c", "import time; time.sleep(5)"],
                    "acquire",
                    environment=dict(os.environ),
                )
            self.assertEqual(len(leaders), 1)
            with self.assertRaises(ChildProcessError):
                os.waitpid(leaders[0], os.WNOHANG)
            self.assertTrue(root.exists())
        self.assertFalse(root.exists())

    def test_failed_group_observation_keeps_root_and_waitable_leader_for_retry(self) -> None:
        cleanup = FixtureResources()
        root = cleanup.directory(prefix="kuna-command-")
        fixture = ClientFixture(root, root, cache_endpoint="http://127.0.0.1:12345")
        cleanup.callback(fixture.close)
        self.addCleanup(cleanup.close)
        with patch(
            "kuna_tooling.client.command._group_retired", side_effect=RuntimeError("no inventory")
        ) as inventory:
            for index in range(2):
                with self.assertRaisesRegex(RuntimeError, "no inventory"):
                    fixture.commands.run(
                        [sys.executable, "-c", "pass"], str(index), environment=dict(os.environ)
                    )
            leaders = {call.args[0] for call in inventory.call_args_list}
            self.assertEqual(len(leaders), 2)
            inventory.reset_mock()
            with (
                redirect_stderr(io.StringIO()) as errors,
                self.assertRaisesRegex(RuntimeError, "no inventory"),
            ):
                cleanup.close()
            self.assertIn(str(root), errors.getvalue())
            self.assertEqual({call.args[0] for call in inventory.call_args_list}, leaders)
        self.assertTrue(root.exists())
        cleanup.close()
        self.assertFalse(root.exists())

    def test_healthy_command_has_own_session_selected_source_root_and_is_reaped(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = ClientCommands(root, root).run(
                [sys.executable, "-c", "import os; print(os.getpid(), os.getsid(0), os.getcwd())"],
                "healthy",
                environment=dict(os.environ),
            )
            pid, session, cwd = (root / "healthy.log").read_text().split()
            self.assertEqual(pid, session)
            self.assertEqual(Path(cwd), root.resolve())
            self.assertEqual(result["exit_code"], 0)
            with self.assertRaises(ChildProcessError):
                os.waitpid(int(pid), os.WNOHANG)


if __name__ == "__main__":
    unittest.main()
