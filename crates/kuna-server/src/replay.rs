//! JSON captures tied to the source, for seeded exploration and a separate fixed debugging history.
//!
//! Seeded execution first flushes a reproduction record to stderr, including before a panic.
//! Returned simulation failures also include a stdout capture. Bad arguments or output errors can
//! prevent either record. A seed alone won't reproduce a history after the source changes.

use std::io::{self, Write};

use serde::Serialize;

use crate::simulation::{self, DebugStage};

const SEED_DEFAULT: u64 = 1;
const EVENT_COUNT_DEFAULT: u32 = 1000;
const CAPTURE_BYTES_MAX: usize = 32 * 1024;

#[derive(Debug, Eq, PartialEq)]
struct Options {
    seed: u64,
    events: u32,
    debug_stage: DebugStage,
}

#[derive(Serialize)]
struct Bookmark {
    schema_version: u32,
    source_sha256: &'static str,
    compiler_version: &'static str,
    target: &'static str,
    config: kuna_core::Config,
    initial_state: &'static str,
    scheduler_version: u32,
    seed: u64,
    event_prefix: u32,
    debug_stage: DebugStage,
}

#[derive(Serialize)]
#[serde(rename_all = "lowercase")]
enum RunStatus {
    Passed,
    Failed,
}

#[derive(Serialize)]
struct Capture<'a> {
    status: RunStatus,
    bookmark: &'a Bookmark,
    #[serde(skip_serializing_if = "Option::is_none")]
    simulation: Option<simulation::RunResult>,
    #[serde(skip_serializing_if = "Option::is_none")]
    debug: Option<simulation::DebugResult>,
    #[serde(skip_serializing_if = "Option::is_none")]
    failure: Option<String>,
}

/// Runs `[--seed N] [--events N] [--debug-stage STAGE]` and writes one bounded capture to stdout.
/// Defaults are seed 1, 1,000 events and the complete debugging history. At most one million events
/// are accepted. Seeded execution first flushes reproduction identity to stderr. A returned
/// simulation failure writes a failed stdout capture. A panic can prevent that final capture.
/// Bad arguments or output errors can prevent either record.
pub(super) fn execute(arguments: &[String]) -> Result<(), Box<dyn std::error::Error>> {
    let Options { seed, events, debug_stage } = parse_options(arguments)?;

    let bookmark = Bookmark {
        schema_version: 2,
        source_sha256: env!("KUNA_SOURCE_SHA256"),
        compiler_version: env!("KUNA_COMPILER"),
        target: env!("KUNA_TARGET"),
        config: simulation::MODEL_CONFIG,
        initial_state: simulation::INITIAL_STATE_ID,
        scheduler_version: simulation::SCHEDULER_VERSION,
        seed,
        event_prefix: events,
        debug_stage,
    };

    let result = simulation::run(seed, events)
        .and_then(|result| simulation::debug_flow(debug_stage).map(|debug| (result, debug)));
    let capture = match result {
        Ok((result, debug)) => Capture {
            status: RunStatus::Passed,
            bookmark: &bookmark,
            simulation: Some(result),
            debug: Some(debug),
            failure: None,
        },
        Err(error) => Capture {
            status: RunStatus::Failed,
            bookmark: &bookmark,
            simulation: None,
            debug: None,
            failure: Some(error.to_string()),
        },
    };

    let mut buffer = [0; CAPTURE_BYTES_MAX];
    let body = crate::diagnostic::encode(&mut buffer, &capture)?;
    let mut output = io::stdout().lock();
    output.write_all(body)?;
    output.write_all(b"\n")?;

    match capture.status {
        RunStatus::Passed => Ok(()),
        RunStatus::Failed => Err("simulation failed, preserve the bookmark above".into()),
    }
}

fn parse_options(arguments: &[String]) -> Result<Options, Box<dyn std::error::Error>> {
    let mut seed = None;
    let mut events = None;
    let mut debug_stage = None;
    let mut arguments = arguments.iter();
    while let Some(flag) = arguments.next() {
        let value = arguments
            .next()
            .ok_or_else(|| format!("missing value for {flag}"))?;
        match flag.as_str() {
            "--seed" if seed.is_none() => seed = Some(value.parse::<u64>()?),
            "--events" if events.is_none() => events = Some(value.parse::<u32>()?),
            "--debug-stage" if debug_stage.is_none() => {
                debug_stage = Some(DebugStage::parse(value).ok_or("invalid debug stage")?);
            }
            _ => return Err(format!("unknown or repeated option: {flag}").into()),
        }
    }

    let events = events.unwrap_or(EVENT_COUNT_DEFAULT);
    if events > simulation::EVENT_COUNT_MAX {
        return Err(format!("at most {} events per run", simulation::EVENT_COUNT_MAX).into());
    }
    Ok(Options {
        seed: seed.unwrap_or(SEED_DEFAULT),
        events,
        debug_stage: debug_stage.unwrap_or(DebugStage::Complete),
    })
}

#[cfg(test)]
#[allow(
    clippy::unwrap_used,
    reason = "Test setup and assertions fail by panicking"
)]
mod tests {
    use super::*;

    #[test]
    fn unit_run_status_preserves_capture_tags() {
        let mut buffer = [0; 16];
        for (status, expected) in [
            (RunStatus::Passed, b"\"passed\"".as_slice()),
            (RunStatus::Failed, b"\"failed\"".as_slice()),
        ] {
            assert_eq!(
                crate::diagnostic::encode(&mut buffer, &status).unwrap(),
                expected
            );
        }
    }

    #[test]
    fn unit_named_options_preserve_defaults_and_allow_any_order() {
        for (arguments, seed, events, debug_stage) in [
            (vec![], 1, 1000, DebugStage::Complete),
            (vec!["--seed", "7"], 7, 1000, DebugStage::Complete),
            (vec!["--events", "0"], 1, 0, DebugStage::Complete),
            (
                vec![
                    "--debug-stage",
                    "slot_reused",
                    "--events",
                    "1000000",
                    "--seed",
                    "18446744073709551615",
                ],
                u64::MAX,
                1_000_000,
                DebugStage::SlotReused,
            ),
        ] {
            let arguments: Vec<String> = arguments.into_iter().map(String::from).collect();
            assert_eq!(
                parse_options(&arguments).unwrap(),
                Options { seed, events, debug_stage }
            );
        }
    }

    #[test]
    fn unit_invalid_options_are_rejected() {
        for arguments in [
            vec!["7", "1000"],
            vec!["--unknown", "7"],
            vec!["--seed"],
            vec!["--events"],
            vec!["--debug-stage"],
            vec!["--seed", "-1"],
            vec!["--seed", "18446744073709551616"],
            vec!["--events", "many"],
            vec!["--events", "1000001"],
            vec!["--events", "4294967296"],
            vec!["--debug-stage", "unknown"],
            vec!["--seed", "1", "--seed", "2"],
            vec!["--events", "1", "--events", "2"],
            vec!["--debug-stage", "complete", "--debug-stage", "complete"],
        ] {
            let arguments: Vec<String> = arguments.into_iter().map(String::from).collect();
            assert!(parse_options(&arguments).is_err(), "{arguments:?}");
        }
    }
}
