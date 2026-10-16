//! Thin contributor lanes. Cargo owns compilation and caching. Only `setup` downloads tools.

mod documentation;
mod tools;

use std::{
    env,
    path::{Path, PathBuf},
    process::{Command, ExitCode},
};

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
    env::set_current_dir(Path::new(env!("CARGO_MANIFEST_DIR")).parent().unwrap())
        .map_err(|error| error.to_string())?;

    let mut arguments = env::args().skip(1);
    let lane = arguments.next().unwrap_or_else(|| "help".into());
    let remaining: Vec<String> = arguments.collect();
    if !remaining.is_empty() && lane != "explore" {
        return Err(format!("{lane} does not accept arguments"));
    }

    match lane.as_str() {
        "setup" => {
            tools::setup()?;
            cargo(&["fetch", "--locked"])
        }
        "fmt" => format(false),
        "fmt-check" => format(true),
        "docs-check" => check_documentation(),
        "ci" => {
            format(true)?;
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
            cargo(&["test", "--offline", "--locked", "--workspace"])?;
            build_candidate().map(|_| ())
        }
        "unit" => cargo(&[
            "test",
            "--offline",
            "--locked",
            "--package",
            "stuva",
            "unit_",
        ]),
        "sim" => cargo(&[
            "test",
            "--offline",
            "--locked",
            "--package",
            "stuva",
            "sim_",
        ]),
        "native" => {
            let binary = build_candidate()?;
            run(Command::new("python3")
                .args(["research/executable-design/test_server.py", "--binary"])
                .arg(binary)
                .env("PYTHONDONTWRITEBYTECODE", "1"))?;
            cargo(&[
                "test",
                "--offline",
                "--locked",
                "--release",
                "--package",
                "stuva",
                "native_",
                "--",
                "--ignored",
            ])?;
            run(Command::new("python3")
                .args([
                    "-m",
                    "unittest",
                    "discover",
                    "-s",
                    "research/cache-client",
                    "-p",
                    "test_trace_proxy.py",
                ])
                .env("PYTHONDONTWRITEBYTECODE", "1"))
        }
        "explore" => {
            let mut command = Command::new("cargo");
            command.args([
                "run",
                "--offline",
                "--locked",
                "--release",
                "--package",
                "stuva",
                "--",
                "explore",
            ]);
            command.args(
                remaining
                    .iter()
                    .filter(|argument| argument.as_str() != "--"),
            );
            run(&mut command)
        }
        "help" => {
            eprintln!(
                "cargo xtask <setup|fmt|fmt-check|docs-check|ci|unit|sim|native|explore [SEED EVENTS STAGE]>"
            );
            Ok(())
        }
        _ => Err(format!("unknown lane: {lane}")),
    }
}

fn format(check: bool) -> Result<(), String> {
    let tools = tools::Tools::local();
    tools.check()?;
    tools::format_rust(check)?;

    if check {
        run(Command::new(&tools.ruff).args(["check", "research"]))?;
        run(Command::new(&tools.ruff).args(["format", "--check", "research"]))?;
        tools.dprint("check")
    } else {
        run(Command::new(&tools.ruff).args(["check", "--fix", "research"]))?;
        run(Command::new(&tools.ruff).args(["format", "research"]))?;
        tools.dprint("fmt")
    }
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
fn build_candidate() -> Result<PathBuf, String> {
    let mut command = Command::new("cargo");
    command.args([
        "build",
        "--offline",
        "--locked",
        "--release",
        "--package",
        "stuva",
        "--bin",
        "stuva",
        "--message-format=json-render-diagnostics",
    ]);
    eprintln!("+ {command:?}");
    let messages = stdout(&mut command)?;
    let binary = artifact_path(&messages)?;

    std::fs::create_dir_all(".build").map_err(|error| error.to_string())?;
    std::fs::write(".build/candidate-path", format!("{}\n", binary.display()))
        .map_err(|error| error.to_string())?;

    Ok(binary)
}

fn artifact_path(messages: &str) -> Result<PathBuf, String> {
    let mut binary = None;
    for line in messages.lines() {
        let message: serde_json::Value = serde_json::from_str(line)
            .map_err(|error| format!("invalid Cargo message: {error}"))?;
        if message["reason"] == "compiler-artifact"
            && message["target"]["name"] == "stuva"
            && let Some(path) = message["executable"].as_str()
        {
            if binary.is_some() {
                return Err("multiple candidate executables reported by Cargo".into());
            }
            binary = Some(PathBuf::from(path));
        }
    }

    binary.ok_or_else(|| "Cargo did not report the candidate executable".into())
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

fn stdout(command: &mut Command) -> Result<String, String> {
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
mod tests {
    use super::*;

    #[test]
    fn unit_native_artifact_uses_cargo_path_not_a_default_target() {
        let artifact = r#"{"reason":"compiler-artifact","target":{"name":"stuva"},"executable":"/custom-output/release/stuva"}"#;
        assert_eq!(
            artifact_path(artifact).unwrap(),
            Path::new("/custom-output/release/stuva")
        );

        for invalid in [
            r#"{"reason":"compiler-artifact","target":{"name":"stuva"},"executable":null}"#,
            r#"{"reason":"compiler-artifact","target":{"name":"other"},"executable":"/stale/stuva"}"#,
            "not JSON",
            "",
        ] {
            assert!(artifact_path(invalid).is_err());
        }
        assert!(artifact_path(&format!("{artifact}\n{artifact}")).is_err());
    }
}
