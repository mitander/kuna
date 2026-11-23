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
    check_covered_functions,
    check_python_report,
    executed_lines,
    main,
    parse_environment,
    profiling_flags,
)
from kuna_tooling.evidence_json import object_record


def rust_report(filename: str, covered_line_count: int) -> dict[str, object]:
    file_record = {"filename": filename, "summary": {"lines": {"covered": covered_line_count}}}
    return {"data": [{"files": [file_record]}]}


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

    def test_empty_test_filters_cannot_be_hidden_by_allocator_counters(self) -> None:
        check_covered_functions("_Runit_checks\n_Rsim_history\n_Rallocation", ("unit_", "sim_"))
        for markers in (("unit_",), ("sim_",), ("native_",), ("protocol",)):
            with self.subTest(markers=markers), self.assertRaises(ValueError):
                check_covered_functions("_Rallocation\n_Rmain", markers)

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

    def test_coverage_keeps_the_ordinary_native_selection_without_opt_in_proxy_work(self) -> None:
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

    def test_command_failure_keeps_log_and_failed_phase(self) -> None:
        run = CoverageRun(self.root, self.output)
        with redirect_stdout(io.StringIO()), self.assertRaises(subprocess.CalledProcessError):
            run.command(
                "broken", [sys.executable, "-c", "print('failure detail'); raise SystemExit(7)"]
            )

        summary = object_record(json.loads((self.output / "summary.json").read_text()))
        self.assertEqual(summary["status"], "running")
        self.assertEqual(run.summary["phases"][0]["status"], "failed")
        self.assertIn("failure detail", (self.output / "broken.log").read_text())

    def test_collection_needs_current_pid_profiles_and_nonzero_parser_execution(self) -> None:
        for defect in (
            None,
            "zero-counters",
            "missing-killed-profile",
            "missing-native",
            "empty-native-filter",
            "empty-simulation-filter",
            "empty-executable-profile",
        ):
            with self.subTest(defect=defect), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                output = root / "reports"
                output.mkdir()
                run = CoverageRun(root, output)
                run.instrumented_target_dir.mkdir(parents=True)
                profile_prefixes = ["rust", "native", "python", "probe-term-123", "probe-kill-123"]
                if defect == "missing-native":
                    profile_prefixes.remove("native")
                if defect == "missing-killed-profile":
                    profile_prefixes.remove("probe-kill-123")
                for prefix in profile_prefixes:
                    profile_path = run.instrumented_target_dir / f"{prefix}-fixture.profraw"
                    profile_path.write_bytes(b"profile fixture")

                def fake_command(
                    name: str,
                    arguments: list[str],
                    *,
                    output: str | None = None,
                    environment: dict[str, str] | None = None,
                    run: CoverageRun = run,
                    defect: str | None = defect,
                ) -> Path:
                    stdout_path = run.output / (output or name + ".log")
                    if name.startswith("probe-"):
                        stdout_path.write_text(json.dumps({"pid": 123}))
                    elif name.startswith("inspect-"):
                        stdout_path.write_text(
                            json.dumps(
                                rust_report(
                                    "/checkout/crates/kuna-server/src/protocol.rs",
                                    0 if defect == "zero-counters" else 17,
                                )
                            )
                        )
                    elif name.startswith("covered-family-"):
                        covered_functions = [
                            "_Runit_checks",
                            "_Rsim_history",
                            "_Rnative_storage",
                            "_Rprotocol_parse",
                        ]
                        if defect == "empty-native-filter":
                            covered_functions.remove("_Rnative_storage")
                        if defect == "empty-simulation-filter":
                            covered_functions.remove("_Rsim_history")
                        if defect == "empty-executable-profile":
                            covered_functions.remove("_Rprotocol_parse")
                        stdout_path.write_text("\n".join([*covered_functions, "_Rallocation"]))
                    return stdout_path

                with patch.object(run, "command", side_effect=fake_command):
                    if defect is None:
                        run.verify_collection(root / "llvm", root / "kuna")
                        self.assertTrue((output / "collection.json").is_file())
                    else:
                        with self.assertRaises(ValueError):
                            run.verify_collection(root / "llvm", root / "kuna")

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
            with patch.object(CoverageRun, "execute", side_effect=ValueError("missing profiles")):
                self.assertEqual(main(["--output", str(failed)]), 1)

        summary = object_record(json.loads((failed / "summary.json").read_text()))
        self.assertEqual(summary["status"], "failed")
        self.assertIn("missing profiles", str(summary["error"]))
        self.assertFalse((failed / "index.html").exists())


if __name__ == "__main__":
    unittest.main()
