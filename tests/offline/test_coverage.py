"""Check coverage isolation and missing-data rejection without requiring coverage tools or sockets."""

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from kuna_tooling.coverage_run import (
    CoverageRun,
    check_python_report,
    executed_lines,
    main,
    parse_environment,
    profiling_flags,
)
from kuna_tooling.evidence_json import object_record

# Representative llvm-profdata --covered names, without build-specific crate hashes.
_UNIT = "_RNvNtNtC4kuna8protocol5testss_41unit_strict_framing_and_header_boundaries"
_SIMULATION = (
    "_RNvNtNtNtC4kuna10simulation6seeded5testss_"
    "55sim_interleaved_faults_independent_values_and_ownership"
)
_NATIVE = (
    "_RNvNtNtC4kuna6server12native_testss_"
    "76native_rename_completion_retains_namespace_and_descriptors_until_application"
)
_SERVER = "_RNvNtC4kuna6server7execute"
_PARSER = "_RNvNtC4kuna8protocol5parse"
_PROBES = {"probe-term-123": "17", "probe-kill-456": "29"}


def rust_report(filename: str, covered_line_count: int) -> dict[str, object]:
    file_record = {"filename": filename, "summary": {"lines": {"covered": covered_line_count}}}
    return {"data": [{"files": [file_record]}]}


def _profile_command(
    run: CoverageRun,
    name: str,
    arguments: list[str],
    *,
    output: str | None = None,
    environment: dict[str, str] | None = None,
) -> Path:
    stdout = run.output / (output or name + ".log")
    if arguments[1:3] == ["-m", "kuna_tooling.coverage_probe"]:
        pid = {"term": 123, "kill": 456}[arguments[3]]
        stdout.write_text(json.dumps({"pid": pid}))
    elif arguments[1] == "merge":
        # Only the raw profiles selected by the collector reach the index.
        inputs = arguments[3 : arguments.index("-o")]
        Path(arguments[-1]).write_text("\n".join(Path(path).read_text() for path in inputs))
    elif arguments[1] == "export":
        index = Path(arguments[arguments.index("--instr-profile") + 1])
        report = rust_report("/checkout/crates/kuna-server/src/protocol.rs", int(index.read_text()))
        stdout.write_text(json.dumps(report))
    elif arguments[1:3] == ["show", "--covered"]:
        stdout.write_text(Path(arguments[-1]).read_text())
    else:
        raise AssertionError(f"unexpected command: {arguments}")
    return stdout


def _collect_profiles(profiles: dict[str, str]) -> object:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        run = CoverageRun(root, root / "reports")
        run.output.mkdir()
        run.instrumented_target_dir.mkdir(parents=True)
        for prefix, contents in profiles.items():
            (run.instrumented_target_dir / f"{prefix}-fixture.profraw").write_text(contents)

        with patch.object(CoverageRun, "command", _profile_command):
            run.verify_collection(root / "llvm", root / "kuna")
        return json.loads((run.output / "collection.json").read_text())


class CoverageTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.output = self.root / "reports"
        self.output.mkdir()
        (self.root / ".build").mkdir()

        system = patch("kuna_tooling.coverage_run.platform.system", return_value="Linux")
        system.start()
        self.addCleanup(system.stop)

    def test_platform_flags_preserve_profiles_without_changing_shutdown(self) -> None:
        self.assertEqual(profiling_flags("Linux"), "-C llvm-args=-runtime-counter-relocation")
        for system in ("Darwin", "Windows"):
            with self.subTest(system=system), self.assertRaises(ValueError):
                profiling_flags(system)
        with (
            patch("kuna_tooling.coverage_run.platform.system", return_value="Darwin"),
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit),
        ):
            main(["--output", str(self.root / "unsupported")])
        self.assertFalse((self.root / "unsupported").exists())

    def test_exported_environment_preserves_quoting_without_shell_evaluation(self) -> None:
        environment = parse_environment(
            "CARGO_LLVM_COV=1 RUSTC_WRAPPER='/a path/cargo-llvm-cov' "
            "__CARGO_LLVM_COV_RUSTC_WRAPPER_RUSTFLAGS='-C\x1finstrument-coverage' EMPTY=''"
        )
        self.assertEqual(environment["RUSTC_WRAPPER"], "/a path/cargo-llvm-cov")
        self.assertEqual(
            environment["__CARGO_LLVM_COV_RUSTC_WRAPPER_RUSTFLAGS"], "-C\x1finstrument-coverage"
        )
        self.assertEqual(environment["EMPTY"], "")

        for invalid in (
            "RUSTC_WRAPPER=tool",
            "CARGO_LLVM_COV=1 RUSTC_WRAPPER=tool; exit",
            "CARGO_LLVM_COV=1 RUSTC_WRAPPER=tool RUSTC_WRAPPER=other",
            "CARGO_LLVM_COV=1 RUSTC_WRAPPER=tool invalid-key=value",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                parse_environment(invalid)

    def test_execution_check_rejects_existing_but_zero_or_unrelated_profiles(self) -> None:
        parser_suffix = "crates/kuna-server/src/protocol.rs"
        parser_filename = "/checkout/" + parser_suffix
        self.assertEqual(executed_lines(rust_report(parser_filename, 9), parser_suffix), 9)

        invalid_reports: list[dict[str, object]] = [
            rust_report(parser_filename, 0),
            rust_report("/checkout/other.rs", 99),
            {"data": []},
            rust_report(parser_filename, -1),
        ]
        for report in invalid_reports:
            with self.subTest(report=report), self.assertRaises(ValueError):
                executed_lines(report, parser_suffix)

    def test_collection_rejects_profiles_from_other_families(self) -> None:
        # Ordinary units mention native_ in both a test name and a module. All three families parse.
        rust = "\n".join(
            (
                _UNIT,
                _SIMULATION,
                "_RNvNtNtC5xtask5testss_57unit_native_artifact_uses_cargo_path_not_a_default_target",
                "_RNvNtNtC4kuna8executor12native_testss_"
                "67unit_executor_settings_bound_queue_workers_and_stack_before_startup",
                _PARSER,
            )
        )
        families = {
            "rust": rust,
            "native": f"{_NATIVE}\n{_PARSER}",
            "python": f"{_SERVER}\n{_PARSER}",
        }
        healthy = _PROBES | families
        _collect_profiles(healthy)

        substitutes = families | {"empty": "", "allocator": "_Rallocation\n_Rmain"}
        for target in families:
            missing = healthy.copy()
            del missing[target]
            with (
                self.subTest(missing=target),
                self.assertRaisesRegex(ValueError, f"no {target} coverage profiles"),
            ):
                _collect_profiles(missing)

            for source, symbols in substitutes.items():
                if source == target:
                    continue
                with (
                    self.subTest(target=target, source=source),
                    self.assertRaisesRegex(ValueError, "no executed functions matching"),
                ):
                    _collect_profiles(healthy | {target: symbols})

    def test_python_report_requires_branches_and_exercised_observers(self) -> None:
        files: dict[str, object] = {
            "tests/kuna_tooling/verify_evidence.py": {"executed_lines": [37]},
            "tests/kuna_tooling/run.py": {"executed_lines": [51]},
            "tests/kuna_tooling/coverage_run.py": {"executed_lines": [79]},
        }
        report = {"meta": {"branch_coverage": True}, "files": files}
        check_python_report(report)

        with self.assertRaises(ValueError):
            check_python_report({"meta": {"branch_coverage": False}, "files": files})
        files["tests/kuna_tooling/verify_evidence.py"] = {"executed_lines": []}
        with self.assertRaises(ValueError):
            check_python_report(report)

    def test_instrumentation_is_isolated_from_normal_builds_and_parent_environment(self) -> None:
        parent_environment = {
            "CARGO_TARGET_DIR": "/ordinary/builds",
            "RUSTFLAGS": "-C opt-level=0",
            "RUSTC_WRAPPER": "/compiler-cache",
            "LLVM_PROFILE_FILE": "/stale/profiles",
            "LLVM_COV_FLAGS": "--ignore-filename-regex=.*",
            "CARGO_LLVM_COV_SETUP": "yes",
        }
        with patch.dict(os.environ, parent_environment):
            run = CoverageRun(self.root, self.output)
            self.assertEqual(
                run.environment["CARGO_TARGET_DIR"], str(self.root / ".build/coverage-target")
            )
            self.assertEqual(run.environment["CARGO_LLVM_COV_SETUP"], "no")
            self.assertEqual(run.environment["CARGO_NET_OFFLINE"], "true")
            self.assertEqual(run.environment["RUSTUP_AUTO_INSTALL"], "0")
            self.assertNotIn("RUSTC_WRAPPER", run.environment)
            self.assertNotIn("LLVM_COV_FLAGS", run.environment)

            profile_environment = run.profile_environment("python", continuous=True)
            self.assertTrue(
                profile_environment["LLVM_PROFILE_FILE"].endswith("/python-%p-%m%c.profraw")
            )
            self.assertNotIn("LLVM_PROFILE_FILE", run.environment)
            for key, value in parent_environment.items():
                self.assertEqual(os.environ[key], value)
        self.assertFalse((self.root / ".build/binary-path").exists())

    def test_rust_report_excludes_tooling_without_excluding_runtime_observations(self) -> None:
        run = CoverageRun(self.root, self.output)
        with patch.object(run, "command") as command, self.assertRaises(FileNotFoundError):
            run.reports()
        rust_report_arguments = command.call_args_list[0].args[1]
        regex_index = rust_report_arguments.index("--ignore-filename-regex") + 1
        exclusion_pattern = re.compile(rust_report_arguments[regex_index])
        for path in (
            "xtask/src/main.rs",
            "crates/kuna-server/src/simulation.rs",
            "crates/kuna-server/src/simulation/reads.rs",
            "crates/kuna-server/src/replay.rs",
            "crates/kuna-server/src/server/native_tests/reads.rs",
            "crates/kuna-server/src/files/faults.rs",
        ):
            with self.subTest(excluded=path):
                self.assertIsNotNone(exclusion_pattern.search("/checkout/" + path))
        for path in (
            "crates/kuna-core/src/lib.rs",
            "crates/kuna-engine/src/read.rs",
            "crates/kuna-server/src/server.rs",
            "crates/kuna-server/src/files.rs",
        ):
            with self.subTest(included=path):
                self.assertIsNone(exclusion_pattern.search("/checkout/" + path))

    def test_missing_html_report_fails_collection(self) -> None:
        run = CoverageRun(self.root, self.output)
        python_report_dir = self.output / "python"
        python_report_dir.mkdir()
        (python_report_dir / "coverage.json").write_text(
            json.dumps(
                {
                    "meta": {"branch_coverage": True},
                    "files": {
                        f"tests/kuna_tooling/{name}.py": {"executed_lines": [1]}
                        for name in ("verify_evidence", "run", "coverage_run")
                    },
                }
            )
        )

        with patch.object(run, "command"), self.assertRaisesRegex(ValueError, "missing coverage"):
            run.reports()

    def test_coverage_selects_native_and_discovers_root_and_offline_tests(self) -> None:
        run = CoverageRun(self.root, self.output)
        instrumented_binary = self.root / "instrumented-kuna"
        instrumented_binary.write_bytes(b"instrumented executable")
        messages_path = self.output / "build-messages.jsonl"
        messages_path.write_text(
            json.dumps(
                {
                    "reason": "compiler-artifact",
                    "target": {"name": "kuna"},
                    "executable": str(instrumented_binary),
                }
            )
            + "\n"
        )

        with patch.object(run, "command", return_value=messages_path) as command:
            self.assertEqual(run.build_and_test(), instrumented_binary)

        native_call = next(
            call for call in command.call_args_list if call.args[0] == "native-tests"
        )
        self.assertEqual(
            native_call.args[1],
            [
                "cargo",
                "test",
                "--offline",
                "--locked",
                "--release",
                "--package",
                "kuna-server",
                "native_",
                "--",
                "--ignored",
                "--skip",
                "protected_operator_diagnosis",
            ],
        )

        tests = self.root / "tests"
        (tests / "offline").mkdir(parents=True)
        (tests / "offline/__init__.py").touch()
        for module in ("test_server", "offline/test_observer"):
            (tests / f"{module}.py").write_text(
                "from unittest import TestCase\n"
                "class Sentinel(TestCase):\n"
                "    def test_selected(self):\n"
                "        print(__name__)\n"
            )

        python_call = next(
            call for call in command.call_args_list if call.args[0] == "python-tests"
        )
        arguments: list[str] = python_call.args[1]
        selection = arguments[arguments.index("unittest") - 1 :]
        discovered = subprocess.run(
            [sys.executable, *selection],
            cwd=self.root,
            env=python_call.kwargs["environment"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        self.assertCountEqual(
            discovered.stdout.splitlines(), ["test_server", "offline.test_observer"]
        )

    def test_command_failure_keeps_log_and_failed_phase(self) -> None:
        run = CoverageRun(self.root, self.output)
        with (
            redirect_stdout(io.StringIO()) as console,
            self.assertRaises(subprocess.CalledProcessError),
        ):
            run.command(
                "broken", [sys.executable, "-c", "print('failure detail'); raise SystemExit(7)"]
            )

        summary = object_record(json.loads((self.output / "summary.json").read_text()))
        self.assertEqual(summary["status"], "running")
        self.assertEqual(run.summary["phases"][0]["status"], "failed")
        self.assertEqual((self.output / "broken.log").read_bytes(), b"failure detail\n")
        running, failed = console.getvalue().splitlines()
        self.assertEqual(running, f"running  broken  {self.output / 'broken.log'}")
        self.assertRegex(failed, r"^failed   broken  \d+\.\d{3}s$")

    def test_closed_progress_pipe_cannot_replace_the_failed_command(self) -> None:
        run = CoverageRun(self.root, self.output)
        with (
            redirect_stdout(io.StringIO()) as console,
            patch.object(console, "flush", side_effect=[None, BrokenPipeError()]),
            self.assertRaises(subprocess.CalledProcessError) as failure,
        ):
            run.command("broken", [sys.executable, "-c", "raise SystemExit(7)"])
        self.assertEqual(failure.exception.returncode, 7)
        self.assertEqual(run.summary["phases"][0]["status"], "failed")

    def test_cli_prints_report_locations_separately_from_captured_output(self) -> None:
        def collect(run: CoverageRun) -> None:
            run.command("probe", [sys.executable, "-c", "print(42)"], output="probe.json")
            run.summary["status"] = "passed"

        with (
            patch("kuna_tooling.coverage_run.ROOT", self.root),
            patch.object(CoverageRun, "execute", collect),
            redirect_stdout(io.StringIO()) as console,
        ):
            self.assertEqual(main(["--output", str(self.output)]), 0)
        self.assertEqual((self.output / "probe.json").read_bytes(), b"42\n")
        self.assertEqual((self.output / "probe.log").read_bytes(), b"")
        output = console.getvalue()
        self.assertRegex(output, r"passed +probe +\d+\.\d{3}s\npassed +coverage\n")
        for path in ("rust/html/index.html", "python/html/index.html", "summary.json"):
            self.assertIn(str(self.output.resolve() / path), output)

    def test_collection_checks_each_probe_pid_and_merged_family(self) -> None:
        healthy = _PROBES | {
            "rust-1": _UNIT,
            "rust-2": _SIMULATION,
            "native-3": _NATIVE,
            "python-4": _SERVER,
            "python-5": _PARSER,
        }
        self.assertEqual(
            _collect_profiles(healthy),
            [
                {"termination": "term", "pid": 123, "parser_lines": 17},
                {"termination": "kill", "pid": 456, "parser_lines": 29},
            ],
        )

        wrong_pid = healthy.copy()
        wrong_pid["probe-kill-123"] = wrong_pid.pop("probe-kill-456")
        for profiles, rejection in (
            (healthy | {"probe-kill-456": "0"}, "no executed Rust lines"),
            (wrong_pid, "missing or ambiguous profile after kill"),
            (healthy | {"rust-1": "_Rallocation"}, "no executed functions matching unit_"),
            (healthy | {"rust-2": "_Rallocation"}, "no executed functions matching sim_"),
            (
                healthy | {"native-3": _NATIVE.replace("76native_", "81unit_native_")},
                "no executed functions matching native_",
            ),
            (
                healthy | {"python-4": _SERVER + "s_0B5_"},
                "no executed functions matching kuna::server::execute",
            ),
            (
                healthy | {"python-5": "_Rallocation"},
                "no executed functions matching kuna::protocol::parse",
            ),
        ):
            with self.subTest(rejection=rejection), self.assertRaisesRegex(ValueError, rejection):
                _collect_profiles(profiles)

    def test_changed_source_cannot_receive_a_passing_summary(self) -> None:
        run = CoverageRun(self.root, self.output)
        with (
            patch.object(run, "prepare", return_value=(self.root, "original manifest")),
            patch.object(run, "build_and_test", return_value=self.root / "binary"),
            patch.object(run, "verify_collection"),
            patch.object(run, "reports"),
            patch("kuna_tooling.coverage_run.source_manifest", return_value="changed manifest"),
            self.assertRaisesRegex(ValueError, "source changed"),
        ):
            run.execute()

        self.assertNotEqual(run.summary["status"], "passed")
        self.assertFalse((self.output / "index.html").exists())

    def test_cli_rejects_existing_results_and_records_collection_failure(self) -> None:
        sentinel = self.output / "keep"
        sentinel.write_text("existing results")
        with patch("kuna_tooling.coverage_run.ROOT", self.root), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                main(["--output", str(self.output)])
            self.assertEqual(sentinel.read_text(), "existing results")
            (self.root / ".build").rmdir()
            failed = self.root / "failed"
            with (
                patch.object(CoverageRun, "execute", side_effect=ValueError("missing profiles")),
                redirect_stderr(io.StringIO()) as errors,
            ):
                self.assertEqual(main(["--output", str(failed)]), 1)
            self.assertEqual(
                errors.getvalue(),
                f"failed   coverage\n  missing profiles\n  see {failed.resolve() / 'summary.json'}\n",
            )

        summary = object_record(json.loads((failed / "summary.json").read_text()))
        self.assertEqual(summary["status"], "failed")
        self.assertIn("missing profiles", str(summary["error"]))
        self.assertFalse((failed / "index.html").exists())


if __name__ == "__main__":
    unittest.main()
