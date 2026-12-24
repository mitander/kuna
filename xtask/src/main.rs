//! Contributor command dispatch from the workspace root. Cargo handles compilation and caching.
//!
//! Run `cargo xtask help` for commands. `fmt` writes canonical formatting, while `ci` runs the
//! deterministic completion gate without opening sockets. `native` adds real files and loopback
//! sockets. Fetch locked workspace dependencies before invoking xtask. `setup` installs tools.
//! Client qualification and measurement commands forward to the maintained Python tooling.

mod documentation;
mod markdown;
mod package;
mod terminal;
mod test_routes;
mod tools;

use std::{
    env,
    path::{Path, PathBuf},
    process::{Command, ExitCode},
};

const BUILD_BINARY_ARGUMENTS: [&str; 9] = [
    "build",
    "--offline",
    "--locked",
    "--release",
    "--package",
    "kuna-server",
    "--bin",
    "kuna",
    "--message-format=json-render-diagnostics",
];

const SERVER_PACKAGE: [&str; 2] = ["--package", "kuna-server"];
const UNIT_FILTER: [&str; 1] = ["unit_"];
const SIM_FILTER: [&str; 1] = ["sim_"];
const NATIVE_FILTER: [&str; 4] = ["native_", "--ignored", "--skip", "protected_operator_diagnosis"];

enum FormatMode {
    Write,
    Check,
}

fn main() -> ExitCode {
    let mut arguments = env::args().skip(1);
    let lane = arguments.next().unwrap_or_else(|| "help".into());
    match execute(&lane, arguments.collect()) {
        Ok(()) => {
            if matches!(
                lane.as_str(),
                "setup"
                    | "fmt"
                    | "fmt-check"
                    | "python-check"
                    | "docs-check"
                    | "ci"
                    | "native"
                    | "unit"
                    | "sim"
            ) {
                terminal::passed(&lane, &[]);
            }
            ExitCode::SUCCESS
        }
        Err(error) => {
            terminal::failure(&lane, &error);
            ExitCode::FAILURE
        }
    }
}

fn execute(lane: &str, lane_arguments: Vec<String>) -> Result<(), String> {
    let root = Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("xtask's manifest directory is a child of the workspace root");
    env::set_current_dir(root).map_err(|error| error.to_string())?;

    if !lane_arguments.is_empty()
        && !matches!(
            lane,
            "explore" | "qualify" | "experiment" | "coverage" | "setup" | "mutants" | "package"
        )
    {
        return Err("This lane does not accept arguments. Run cargo xtask help.".into());
    }

    match lane {
        "setup" if lane_arguments == ["mutants"] => tools::setup_mutants(),
        "setup" if lane_arguments == ["coverage"] => tools::setup_coverage(),
        "setup" if lane_arguments.is_empty() => tools::setup(),
        "setup" => Err("setup accepts only the optional 'coverage' or 'mutants' selection".into()),
        "package" => package::prepare(&lane_arguments),
        "fmt" => format(FormatMode::Write),
        "fmt-check" => format(FormatMode::Check),
        "docs-check" => check_documentation(),
        "markdown-events" => markdown::extract(),
        "python-check" => {
            let tools = tools::Tools::local();
            tools.check(tools::PYTHON_TOOLS)?;
            run(
                "Ruff lint",
                Command::new(&tools.ruff).args(["check", "tests", "config"]),
            )?;
            tools.check_python_types()
        }
        "ci" => check_ci(),
        "audit" => test_routes::audit(),
        "unit" => run(
            "unit",
            cargo_test().arg("--workspace").arg("--").args(UNIT_FILTER),
        ),
        "sim" => run(
            "sim",
            cargo_test().args(SERVER_PACKAGE).arg("--").args(SIM_FILTER),
        ),
        "native" => check_native(),
        "explore" => {
            let mut command = Command::new("cargo");
            command.args([
                "run",
                "--offline",
                "--locked",
                "--release",
                "--package",
                "kuna-server",
                "--bin",
                "kuna",
                "--",
                "explore",
            ]);
            command.args(
                lane_arguments
                    .iter()
                    .filter(|argument| argument.as_str() != "--"),
            );
            run("explore", &mut command)
        }
        "mutants" => {
            if !lane_arguments.is_empty() && lane_arguments != ["--list"] {
                return Err(
                    "mutants accepts only --list. Edit .cargo/mutants.toml to change scope".into(),
                );
            }
            let tool = tools::Tools::local().mutants()?;
            run(
                "cargo-mutants",
                &mut mutation_command(&tool, &lane_arguments),
            )
        }
        "coverage" => {
            tools::Tools::local().check_coverage()?;
            run(
                lane,
                Command::new("python3")
                    .args(["tests/tooling.py", "coverage"])
                    .args(&lane_arguments)
                    .env("PYTHONDONTWRITEBYTECODE", "1"),
            )
        }
        "qualify" | "experiment" => run(
            lane,
            Command::new("python3")
                .arg("tests/tooling.py")
                .arg(lane)
                .args(&lane_arguments)
                .env("PYTHONDONTWRITEBYTECODE", "1"),
        ),
        "help" | "--help" | "-h" => {
            println!(
                "cargo xtask COMMAND

  setup [coverage|mutants]
  fmt, fmt-check, python-check, docs-check
  audit, unit, sim, ci, native

  explore [OPTIONS]
  mutants [--list]
  coverage [--output DIR]
  qualify [client|transport|protected] --output DIR
  experiment bench --output DIR
  package [--release-tag TAG] --output NEW_DIR"
            );
            Ok(())
        }
        _ => Err("Unknown lane. Run cargo xtask help.".into()),
    }
}

fn check_ci() -> Result<(), String> {
    let tools = tools::Tools::local();
    tools.check(&[tools::Tool::Pyright])?;
    format(FormatMode::Check)?;
    tools.check_python_types()?;

    // Cargo 1.100's build.warnings=deny does not fail raw JSON diagnostic runs. Keep
    // compiler warning denial so the gate remains strict regardless of output format.
    run(
        "Clippy",
        Command::new("cargo").args([
            "clippy",
            "--offline",
            "--locked",
            "--workspace",
            "--all-targets",
            "--",
            "-D",
            "warnings",
        ]),
    )?;
    check_documentation()?;

    run(
        "offline Python tests",
        Command::new("python3")
            .args(["-m", "unittest", "discover", "-s", "tests/offline", "-t", "tests"])
            .env("PYTHONDONTWRITEBYTECODE", "1"),
    )?;
    test_routes::audit()?;
    run("workspace tests", cargo_test().arg("--workspace"))?;

    build_binary().map(|_| ())
}

fn check_native() -> Result<(), String> {
    let binary = build_binary()?;

    run(
        "server tests",
        Command::new("python3")
            .args(["tests/test_server.py", "--binary"])
            .arg(binary)
            .env("PYTHONDONTWRITEBYTECODE", "1"),
    )?;
    run(
        "native adapter tests",
        cargo_test()
            .arg("--release")
            .args(SERVER_PACKAGE)
            .arg("--")
            .args(NATIVE_FILTER),
    )?;
    run(
        "trace proxy tests",
        Command::new("python3")
            .args(["-m", "unittest", "discover", "-s", "tests", "-p", "test_trace_proxy.py"])
            .env("PYTHONDONTWRITEBYTECODE", "1"),
    )?;
    Ok(())
}

fn mutation_command(tool: &Path, arguments: &[String]) -> Command {
    let mut command = Command::new(tool);
    command
        .args(["mutants", "--package", "kuna-core", "--package", "kuna-engine", "--no-shuffle"])
        .args(arguments)
        .env("CARGO_NET_OFFLINE", "true")
        .env("RUSTUP_AUTO_INSTALL", "0")
        .env_remove("CARGO_TARGET_DIR");
    command
}

fn format(mode: FormatMode) -> Result<(), String> {
    let tools = tools::Tools::local();
    tools.check(tools::FORMAT_TOOLS)?;

    for (name, mut command) in format_commands(mode, &tools) {
        run(name, &mut command)?;
    }
    Ok(())
}

fn format_commands(mode: FormatMode, tools: &tools::Tools) -> Vec<(&'static str, Command)> {
    let mut rustfmt = Command::new("cargo");
    rustfmt
        .args(["fmt", "--all"])
        .env("RUSTUP_AUTO_INSTALL", "0");
    if matches!(mode, FormatMode::Check) {
        rustfmt.arg("--check");
    }
    let mut commands = vec![("rustfmt", rustfmt)];

    let mut ruff_check = Command::new(&tools.ruff);
    ruff_check.args(["check", "--no-cache"]);
    if matches!(mode, FormatMode::Write) {
        ruff_check.args(["--fix", "--select=I001", "--exit-zero"]);
    }
    ruff_check.args(["tests", "config"]);
    commands.push((
        if matches!(mode, FormatMode::Write) {
            "Ruff imports"
        } else {
            "Ruff lint"
        },
        ruff_check,
    ));

    let mut ruff_format = Command::new(&tools.ruff);
    ruff_format.args(["format", "--no-cache"]);
    let operation = match mode {
        FormatMode::Write => "fmt",
        FormatMode::Check => {
            ruff_format.arg("--check");
            "check"
        }
    };
    ruff_format.args(["tests", "config"]);
    commands.push(("Ruff format", ruff_format));
    commands.push(("dprint", tools.dprint_command(operation)));

    if matches!(mode, FormatMode::Check) {
        for script in ["tests/setup-client.sh", "tests/setup-protected.sh"] {
            let mut syntax = Command::new("bash");
            syntax.args(["-n", script]);
            commands.push((script, syntax));
        }
    }
    commands
}

fn check_documentation() -> Result<(), String> {
    run(
        "Markdown links and diagrams",
        Command::new("python3")
            .args(["-IB", "tests/kuna_tooling/markdown.py"])
            .arg(env::current_exe().map_err(|error| error.to_string())?),
    )?;
    documentation::check(Path::new("."))?;
    run(
        "rustdoc",
        Command::new("cargo")
            .args([
                "doc",
                "--offline",
                "--locked",
                "--workspace",
                "--no-deps",
                "--document-private-items",
            ])
            .env("RUSTDOCFLAGS", "-D warnings"),
    )
}

fn cargo_test() -> Command {
    let mut command = Command::new("cargo");
    command.args(["test", "--offline", "--locked"]);
    command
}

/// Use Cargo's artifact message, not a guessed target directory. A custom Cargo configuration
/// must not make the native lane test a stale binary from another build directory.
fn build_binary() -> Result<PathBuf, String> {
    build_binary_with(Command::new("cargo"), None)
}

/// Runs Cargo with the shared build arguments appended to the caller's command.
/// If a log path is supplied, writes captured stderr before checking Cargo's exit status.
/// A log-write failure stops the operation. Writes `.build/binary-path` only after a successful
/// build reports exactly one Kuna executable.
fn build_binary_with(mut command: Command, log: Option<&Path>) -> Result<PathBuf, String> {
    command.args(BUILD_BINARY_ARGUMENTS);
    terminal::running("release build");
    let output = command
        .output()
        .map_err(|error| format!("release build: {error}"))?;

    if let Some(path) = log {
        std::fs::write(path, &output.stderr).map_err(|error| error.to_string())?;
    }
    if !output.status.success() {
        let diagnostics = match log {
            Some(path) => format!("see {}", terminal::path(path)),
            None => String::from_utf8_lossy(&output.stderr).into_owned(),
        };
        return Err(format!("release build: {}\n{diagnostics}", output.status));
    }

    let messages = std::str::from_utf8(&output.stdout).map_err(|error| error.to_string())?;
    let binary = parse_kuna_executable(messages)?;

    std::fs::create_dir_all(".build").map_err(|error| error.to_string())?;
    std::fs::write(".build/binary-path", format!("{}\n", binary.display()))
        .map_err(|error| error.to_string())?;
    Ok(binary)
}

fn parse_kuna_executable(messages: &str) -> Result<PathBuf, String> {
    let mut binary = None;
    for line in messages.lines() {
        let message: serde_json::Value = serde_json::from_str(line)
            .map_err(|error| format!("invalid Cargo message: {error}"))?;
        if message["reason"] == "compiler-artifact"
            && message["target"]["name"] == "kuna"
            && let Some(path) = message["executable"].as_str()
        {
            if binary.is_some() {
                return Err("multiple Kuna executables reported by Cargo".into());
            }
            binary = Some(PathBuf::from(path));
        }
    }

    binary.ok_or_else(|| "Cargo did not report the Kuna executable".into())
}

fn run(name: &str, command: &mut Command) -> Result<(), String> {
    terminal::running(name);
    let status = command
        .status()
        .map_err(|error| format!("{name}: {error}"))?;
    if status.success() {
        Ok(())
    } else {
        Err(format!("{name}: {status}"))
    }
}

fn capture_stdout(command: &mut Command) -> Result<String, String> {
    Ok(String::from_utf8_lossy(&capture_bytes(command)?)
        .trim()
        .to_owned())
}

fn capture_bytes(command: &mut Command) -> Result<Vec<u8>, String> {
    let program = terminal::path(Path::new(command.get_program()));
    let output = command
        .output()
        .map_err(|error| format!("{program}: {error}"))?;
    if !output.status.success() {
        return Err(format!(
            "{program}: {}\n{}",
            output.status,
            String::from_utf8_lossy(&output.stderr)
        ));
    }
    Ok(output.stdout)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unit_build_failure_keeps_original_log_bytes_and_one_evidence_location() {
        let root = capture_stdout(Command::new("mktemp").args(["-d", "-t", "kuna-build.XXXXXXXX"]))
            .unwrap();
        let log = Path::new(&root).join("a\nb.log");
        let mut command = Command::new("sh");
        command.args(["-c", "printf 'private\\n' >&2; exit 7"]);
        let reason = build_binary_with(command, Some(&log)).unwrap_err();
        assert_eq!(std::fs::read(&log).unwrap(), b"private\n");
        std::fs::remove_file(&log).unwrap();
        std::fs::remove_dir(&root).unwrap();
        assert_eq!(
            reason,
            format!("release build: exit status: 7\nsee {root}/a\\nb.log")
        );
    }

    #[test]
    fn unit_failed_commands_identify_the_phase_without_dumping_invocations() {
        let mut command = Command::new("sh");
        command
            .args(["-c", "exit 7", "private argument"])
            .env("PRIVATE", "hidden");
        assert_eq!(
            run("check", &mut command).unwrap_err(),
            "check: exit status: 7"
        );
        assert_eq!(
            capture_bytes(&mut command).unwrap_err(),
            "sh: exit status: 7\n"
        );
    }

    #[test]
    fn unit_mutation_command_selects_core_and_engine_without_reusing_build_outputs() {
        let command = mutation_command(Path::new("local/cargo-mutants"), &["--list".into()]);
        assert_eq!(command.get_program(), "local/cargo-mutants");
        assert_eq!(
            command.get_args().collect::<Vec<_>>(),
            [
                "mutants",
                "--package",
                "kuna-core",
                "--package",
                "kuna-engine",
                "--no-shuffle",
                "--list"
            ]
        );
        assert_eq!(
            command.get_envs().collect::<Vec<_>>(),
            [
                ("CARGO_NET_OFFLINE".as_ref(), Some("true".as_ref())),
                ("CARGO_TARGET_DIR".as_ref(), None),
                ("RUSTUP_AUTO_INSTALL".as_ref(), Some("0".as_ref())),
            ]
        );
    }

    #[test]
    fn unit_formatter_commands_separate_formatting_from_lint_checks() {
        for (mode, expected) in [
            (
                FormatMode::Write,
                vec![
                    vec!["cargo", "fmt", "--all"],
                    vec![
                        "ruff",
                        "check",
                        "--no-cache",
                        "--fix",
                        "--select=I001",
                        "--exit-zero",
                        "tests",
                        "config",
                    ],
                    vec!["ruff", "format", "--no-cache", "tests", "config"],
                    vec!["dprint", "fmt", "--config", "dprint.json"],
                ],
            ),
            (
                FormatMode::Check,
                vec![
                    vec!["cargo", "fmt", "--all", "--check"],
                    vec!["ruff", "check", "--no-cache", "tests", "config"],
                    vec!["ruff", "format", "--no-cache", "--check", "tests", "config"],
                    vec!["dprint", "check", "--config", "dprint.json"],
                    vec!["bash", "-n", "tests/setup-client.sh"],
                    vec!["bash", "-n", "tests/setup-protected.sh"],
                ],
            ),
        ] {
            let commands = format_commands(mode, &tools::Tools::local());
            assert_eq!(
                commands[0].1.get_envs().collect::<Vec<_>>(),
                vec![("RUSTUP_AUTO_INSTALL".as_ref(), Some("0".as_ref()))]
            );
            let actual: Vec<Vec<&str>> = commands
                .iter()
                .map(|(_, command)| {
                    let program = Path::new(command.get_program())
                        .file_name()
                        .unwrap()
                        .to_str()
                        .unwrap();
                    std::iter::once(program)
                        .chain(
                            command
                                .get_args()
                                .map(|argument| argument.to_str().unwrap()),
                        )
                        .collect()
                })
                .collect();
            assert_eq!(actual, expected);
        }
    }

    #[test]
    fn unit_native_artifact_uses_cargo_path_not_a_default_target() {
        let artifact = serde_json::json!({
            "reason": "compiler-artifact",
            "target": { "name": "kuna" },
            "executable": "/custom-output/release/kuna"
        })
        .to_string();
        assert_eq!(
            parse_kuna_executable(&artifact).unwrap(),
            Path::new("/custom-output/release/kuna")
        );

        for invalid in [
            serde_json::json!({
                "reason": "compiler-artifact",
                "target": { "name": "kuna" },
                "executable": null
            })
            .to_string(),
            serde_json::json!({
                "reason": "compiler-artifact",
                "target": { "name": "other" },
                "executable": "/stale/kuna"
            })
            .to_string(),
            "not JSON".to_owned(),
            String::new(),
        ] {
            assert!(parse_kuna_executable(&invalid).is_err());
        }
        assert!(parse_kuna_executable(&format!("{artifact}\n{artifact}")).is_err());
    }
}
