//! Contributor command dispatch from the workspace root. Cargo handles compilation and caching.
//!
//! Run `cargo xtask help` for commands. `fmt` writes canonical formatting, while `ci` runs the
//! deterministic completion gate without opening sockets. `native` adds real files and loopback
//! sockets. Only explicit `setup` installs contributor tools and fetches Cargo dependencies.
//! Client qualification and evidence commands forward to the maintained Python tooling.

mod documentation;
mod tools;

use std::{
    env,
    path::{Path, PathBuf},
    process::{Command, ExitCode},
};

enum FormatMode {
    Write,
    Check,
}

fn main() -> ExitCode {
    match execute() {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("{error}");
            ExitCode::FAILURE
        }
    }
}

fn execute() -> Result<(), String> {
    let root = Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("xtask's manifest directory is a child of the workspace root");
    env::set_current_dir(root).map_err(|error| error.to_string())?;

    let mut arguments = env::args().skip(1);
    let lane = arguments.next().unwrap_or_else(|| "help".into());
    let lane_arguments: Vec<String> = arguments.collect();
    if !lane_arguments.is_empty()
        && !matches!(
            lane.as_str(),
            "explore" | "qualify" | "experiment" | "verify" | "coverage" | "setup" | "mutants"
        )
    {
        return Err(format!("{lane} does not accept arguments"));
    }

    match lane.as_str() {
        "setup" if lane_arguments == ["mutants"] => tools::setup_mutants(),
        "setup" if lane_arguments == ["coverage"] => tools::setup_coverage(),
        "setup" if lane_arguments.is_empty() => {
            tools::setup()?;
            cargo(&["fetch", "--locked"])
        }
        "setup" => Err("setup accepts only the optional 'coverage' or 'mutants' selection".into()),
        "fmt" => format(FormatMode::Write),
        "fmt-check" => format(FormatMode::Check),
        "docs-check" => check_documentation(),
        "python-check" => {
            let tools = tools::Tools::local();
            tools.check()?;
            run(Command::new(&tools.ruff).args(["check", "tests"]))?;
            tools.check_python_types()
        }
        "ci" => {
            format(FormatMode::Check)?;
            tools::Tools::local().check_python_types()?;
            cargo(&[
                "clippy",
                "--offline",
                "--locked",
                "--workspace",
                "--all-targets",
                "--",
                "-D",
                "warnings",
            ])?;
            check_documentation()?;
            for pattern in [
                "test_linux.py",
                "test_benchmark.py",
                "test_evidence.py",
                "test_*_evidence.py",
                "test_client.py",
                "test_myran_runner.py",
                "test_coverage.py",
            ] {
                run(Command::new("python3")
                    .args(["-m", "unittest", "discover", "-s", "tests", "-p", pattern])
                    .env("PYTHONDONTWRITEBYTECODE", "1"))?;
            }
            cargo(&["test", "--offline", "--locked", "--workspace"])?;
            build_binary().map(|_| ())
        }
        "unit" => cargo(&["test", "--offline", "--locked", "--workspace", "unit_"]),
        "sim" => cargo(&["test", "--offline", "--locked", "--package", "kuna-server", "sim_"]),
        "native" => {
            let binary = build_binary()?;
            run(Command::new("python3")
                .args(["tests/test_server.py", "--binary"])
                .arg(binary)
                .env("PYTHONDONTWRITEBYTECODE", "1"))?;
            cargo(&[
                "test",
                "--offline",
                "--locked",
                "--release",
                "--package",
                "kuna-server",
                "native_",
                "--",
                "--ignored",
            ])?;
            for pattern in ["test_trace_proxy.py", "test_lookup_proxy.py"] {
                run(Command::new("python3")
                    .args(["-m", "unittest", "discover", "-s", "tests", "-p", pattern])
                    .env("PYTHONDONTWRITEBYTECODE", "1"))?;
            }
            Ok(())
        }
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
            run(&mut command)
        }
        "mutants" => {
            if !lane_arguments.is_empty() && lane_arguments != ["--list"] {
                return Err(
                    "mutants accepts only --list. Edit .cargo/mutants.toml to change scope".into(),
                );
            }
            let tool = tools::Tools::local().mutants()?;
            run(&mut mutation_command(&tool, &lane_arguments))
        }
        "coverage" => {
            tools::Tools::local().check_coverage()?;
            run(Command::new("python3")
                .args(["tests/tooling.py", "coverage"])
                .args(&lane_arguments)
                .env("PYTHONDONTWRITEBYTECODE", "1"))
        }
        "qualify" | "experiment" | "verify" => run(Command::new("python3")
            .arg("tests/tooling.py")
            .arg(&lane)
            .args(&lane_arguments)
            .env("PYTHONDONTWRITEBYTECODE", "1")),
        "help" => {
            eprintln!(
                "cargo xtask <setup [coverage|mutants]|fmt|fmt-check|python-check|docs-check|ci|unit|sim|native|mutants [--list]|coverage [--output DIR]|explore [OPTIONS]|qualify [client reuse] --output DIR|experiment SUITE --output DIR|verify DIR --expect [SUITES] [--source-root ROOT]>"
            );
            Ok(())
        }
        _ => Err(format!("unknown lane: {lane}")),
    }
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
    tools.check()?;

    for mut command in format_commands(mode, &tools) {
        run(&mut command)?;
    }
    Ok(())
}

fn format_commands(mode: FormatMode, tools: &tools::Tools) -> Vec<Command> {
    let mut commands = Vec::new();
    let operation = match mode {
        FormatMode::Write => "fmt",
        FormatMode::Check => {
            let mut lint = Command::new(&tools.ruff);
            lint.args(["check", "tests"]);
            commands.push(lint);

            let mut syntax = Command::new("bash");
            syntax.args(["-n", "tests/setup-client.sh"]);
            commands.push(syntax);
            "check"
        }
    };
    commands.push(tools.dprint_command(operation));
    commands
}

fn check_documentation() -> Result<(), String> {
    documentation::check(Path::new("."))?;
    run(Command::new("cargo")
        .args([
            "doc",
            "--offline",
            "--locked",
            "--workspace",
            "--no-deps",
            "--document-private-items",
        ])
        .env("RUSTDOCFLAGS", "-D warnings"))
}

fn cargo(arguments: &[&str]) -> Result<(), String> {
    run(Command::new("cargo").args(arguments))
}

/// Use Cargo's artifact message, not a guessed target directory. A custom Cargo configuration
/// must not make the native lane test a stale binary from another build directory.
fn build_binary() -> Result<PathBuf, String> {
    let mut command = Command::new("cargo");
    command.args([
        "build",
        "--offline",
        "--locked",
        "--release",
        "--package",
        "kuna-server",
        "--bin",
        "kuna",
        "--message-format=json-render-diagnostics",
    ]);
    eprintln!("+ {command:?}");
    let messages = capture_stdout(&mut command)?;
    let binary = parse_kuna_executable(&messages)?;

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

fn run(command: &mut Command) -> Result<(), String> {
    eprintln!("+ {command:?}");
    let status = command.status().map_err(|error| error.to_string())?;
    if status.success() {
        Ok(())
    } else {
        Err(format!("{command:?}: {status}"))
    }
}

fn capture_stdout(command: &mut Command) -> Result<String, String> {
    let output = command.output().map_err(|error| error.to_string())?;
    if !output.status.success() {
        return Err(format!(
            "{command:?}: {}",
            String::from_utf8_lossy(&output.stderr)
        ));
    }

    Ok(String::from_utf8_lossy(&output.stdout).trim().to_owned())
}

#[cfg(test)]
#[allow(
    clippy::unwrap_used,
    reason = "Test setup and assertions fail by panicking"
)]
mod tests {
    use super::*;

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
                vec![vec!["dprint", "fmt", "--config", "dprint.json"]],
            ),
            (
                FormatMode::Check,
                vec![
                    vec!["ruff", "check", "tests"],
                    vec!["bash", "-n", "tests/setup-client.sh"],
                    vec!["dprint", "check", "--config", "dprint.json"],
                ],
            ),
        ] {
            let commands = format_commands(mode, &tools::Tools::local());
            let actual: Vec<Vec<&str>> = commands
                .iter()
                .map(|command| {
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
        let artifact = r#"{"reason":"compiler-artifact","target":{"name":"kuna"},"executable":"/custom-output/release/kuna"}"#;
        assert_eq!(
            parse_kuna_executable(artifact).unwrap(),
            Path::new("/custom-output/release/kuna")
        );

        for invalid in [
            r#"{"reason":"compiler-artifact","target":{"name":"kuna"},"executable":null}"#,
            r#"{"reason":"compiler-artifact","target":{"name":"other"},"executable":"/stale/kuna"}"#,
            "not JSON",
            "",
        ] {
            assert!(parse_kuna_executable(invalid).is_err());
        }
        assert!(parse_kuna_executable(&format!("{artifact}\n{artifact}")).is_err());
    }
}
