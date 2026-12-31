//! Run the HTTP cache over loopback TCP or Unix sockets, or use `explore` for deterministic replay.
//!
//! This entry point selects the command and installs the allocation meter. The executable doesn't
//! provide a supported Rust SDK.

#[allow(
    unsafe_code,
    reason = "Measurement-only System allocator forwarding is the sole audited unsafe boundary"
)]
mod allocation;
mod configuration;
mod diagnostic;
mod executor;
mod files;
mod inspection;
mod protocol;
mod replay;
mod server;
mod simulation;
#[cfg(test)]
mod test_directory;

#[global_allocator]
static ALLOCATOR: allocation::Meter = allocation::Meter;

fn main() -> std::process::ExitCode {
    let arguments: Vec<String> = std::env::args().skip(1).collect();
    if let [option] = arguments.as_slice() {
        match option.as_str() {
            "--help" | "-h" => {
                println!(
                    "Single-node HTTP artifact cache\n\nUsage:\n  kuna {}\n  kuna --check-config {}\n  kuna explore [--seed N] [--events N] [--debug-stage STAGE]\n  kuna --version\n\nSocket paths must be absolute. The operator socket requires Unix data mode.",
                    configuration::ARGUMENTS,
                    configuration::ARGUMENTS
                );
                return std::process::ExitCode::SUCCESS;
            }
            "--version" | "-V" => {
                println!("kuna {}", env!("CARGO_PKG_VERSION"));
                return std::process::ExitCode::SUCCESS;
            }
            _ => {}
        }
    }

    let result = match arguments.first().map(String::as_str) {
        Some("explore") => replay::execute(&arguments[1..]),
        Some("--check-config") => configuration::parse(&arguments[1..])
            .map(|config| println!("valid arguments: {config}"))
            .map_err(Into::into),
        _ => server::execute(&arguments),
    };

    match result {
        Ok(()) => std::process::ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("{error}");
            std::process::ExitCode::FAILURE
        }
    }
}
