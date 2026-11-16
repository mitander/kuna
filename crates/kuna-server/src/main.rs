//! Entry point for the loopback cache server and deterministic replay command.
//!
//! Selects the CLI mode and installs allocation measurement. Policy, storage and serving stay in
//! their own modules. The executable does not provide a supported Rust SDK.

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

#[global_allocator]
static ALLOCATOR: allocation::Meter = allocation::Meter;

fn main() -> std::process::ExitCode {
    let arguments: Vec<String> = std::env::args().skip(1).collect();
    let result = if arguments
        .first()
        .is_some_and(|argument| argument == "explore")
    {
        replay::execute(&arguments[1..])
    } else {
        server::execute(&arguments)
    };

    match result {
        Ok(()) => std::process::ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("{error}");
            std::process::ExitCode::FAILURE
        }
    }
}
