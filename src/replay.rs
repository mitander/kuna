//! Source-bound JSON captures for seeded exploration and a separate fixed debugging history.
//!
//! Simulation failures include their bookmark. Argument validation and output failures can occur
//! before a complete capture is written. A seed alone does not identify a history across source changes.

use std::io::{self, Write};

use serde::Serialize;

use crate::simulation::{self, DebugStage};

/// Runs `SEED EVENTS [DEBUG_STAGE]` and writes one bounded capture to stdout.
/// Defaults are seed 1, 1,000 events and the complete debugging history. At most one million events
/// are accepted. Simulation failure writes a failed capture before returning an error. Invalid
/// arguments or output errors need not produce a complete capture.
pub(super) fn execute(arguments: &[String]) -> Result<(), Box<dyn std::error::Error>> {
    if arguments.len() > 3 {
        return Err("expected SEED EVENTS [DEBUG_STAGE]".into());
    }

    let seed = arguments
        .first()
        .map_or(Ok(1), |value| value.parse::<u64>())?;
    let steps = arguments
        .get(1)
        .map_or(Ok(1000), |value| value.parse::<u32>())?;
    if steps > 1_000_000 {
        return Err("at most 1000000 events per run".into());
    }
    let stage = DebugStage::parse(arguments.get(2).map_or("complete", String::as_str))
        .ok_or("invalid debug stage")?;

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
        source_sha256: env!("STUVA_SOURCE_SHA256"),
        compiler_version: env!("STUVA_COMPILER"),
        target: env!("STUVA_TARGET"),
        config: simulation::MODEL_CONFIG,
        initial_state: "two_complete_values_v1",
        scheduler_version: simulation::SCHEDULER_VERSION,
        seed,
        event_prefix: steps,
        debug_stage: stage,
    };

    let result = simulation::run(seed, steps)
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
