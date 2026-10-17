//! Source-bound JSON captures for seeded exploration and a separate fixed debugging history.
//!
//! Simulation failures include their bookmark. Argument validation and output failures can occur
//! before a complete capture is written. A seed alone does not identify a history across source changes.

use std::io::{self, Write};

use serde::Serialize;

use crate::simulation::{self, DebugStage};

#[derive(Debug, Eq, PartialEq)]
struct Options {
    seed: u64,
    events: u32,
    stage: DebugStage,
}

/// Runs `[--seed N] [--events N] [--debug-stage STAGE]` and writes one bounded capture to stdout.
/// Defaults are seed 1, 1,000 events and the complete debugging history. At most one million events
/// are accepted. Simulation failure writes a failed capture before returning an error. Invalid
/// arguments or output errors need not produce a complete capture.
pub(super) fn execute(arguments: &[String]) -> Result<(), Box<dyn std::error::Error>> {
    let Options {
        seed,
        events,
        stage,
    } = parse_options(arguments)?;

    #[derive(Serialize)]
    struct Bookmark {
        schema_version: u32,
        source_sha256: &'static str,
        compiler_version: &'static str,
        target: &'static str,
        config: crate::core::Config,
        initial_state: &'static str,
        scheduler_version: u32,
        seed: u64,
        event_prefix: u32,
        debug_stage: DebugStage,
    }

    #[derive(Serialize)]
    struct Capture<'a> {
        status: &'static str,
        bookmark: &'a Bookmark,
        #[serde(skip_serializing_if = "Option::is_none")]
        simulation: Option<simulation::RunResult>,
        #[serde(skip_serializing_if = "Option::is_none")]
        debug: Option<simulation::DebugResult>,
        #[serde(skip_serializing_if = "Option::is_none")]
        failure: Option<String>,
    }

    let bookmark = Bookmark {
        schema_version: 2,
        source_sha256: env!("KUNA_SOURCE_SHA256"),
        compiler_version: env!("KUNA_COMPILER"),
        target: env!("KUNA_TARGET"),
        config: simulation::MODEL_CONFIG,
        initial_state: "two_complete_values_v1",
        scheduler_version: simulation::SCHEDULER_VERSION,
        seed,
        event_prefix: events,
        debug_stage: stage,
    };

    let result = simulation::run(seed, events)
        .and_then(|result| simulation::debug_flow(stage).map(|debug| (result, debug)));
    let (capture, passed) = match result {
        Ok((result, debug)) => (
            Capture {
                status: "passed",
                bookmark: &bookmark,
                simulation: Some(result),
                debug: Some(debug),
                failure: None,
            },
            true,
        ),
        Err(error) => (
            Capture {
                status: "failed",
                bookmark: &bookmark,
                simulation: None,
                debug: None,
                failure: Some(error.to_string()),
            },
            false,
        ),
    };

    let mut buffer = [0; 32768];
    let body = crate::diagnostic::encode(&mut buffer, &capture)?;
    let mut output = io::stdout().lock();
    output.write_all(body)?;
    output.write_all(b"\n")?;

    if passed {
        Ok(())
    } else {
        Err("simulation failed, preserve the bookmark above".into())
    }
}

fn parse_options(arguments: &[String]) -> Result<Options, Box<dyn std::error::Error>> {
    let mut seed = None;
    let mut events = None;
    let mut stage = None;
    let mut arguments = arguments.iter();
    while let Some(flag) = arguments.next() {
        let value = arguments
            .next()
            .ok_or_else(|| format!("missing value for {flag}"))?;
        match flag.as_str() {
            "--seed" if seed.is_none() => seed = Some(value.parse::<u64>()?),
            "--events" if events.is_none() => events = Some(value.parse::<u32>()?),
            "--debug-stage" if stage.is_none() => {
                stage = Some(DebugStage::parse(value).ok_or("invalid debug stage")?);
            }
            _ => return Err(format!("unknown or repeated option: {flag}").into()),
        }
    }

    let events = events.unwrap_or(1000);
    if events > 1_000_000 {
        return Err("at most 1000000 events per run".into());
    }
    Ok(Options {
        seed: seed.unwrap_or(1),
        events,
        stage: stage.unwrap_or(DebugStage::Complete),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unit_named_options_preserve_defaults_and_allow_any_order() {
        for (arguments, seed, events, stage) in [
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
                Options {
                    seed,
                    events,
                    stage
                }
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
