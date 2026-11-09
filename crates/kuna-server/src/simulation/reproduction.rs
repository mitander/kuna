//! Flush a seeded history's reproduction identity before it can fail or panic.
//!
//! This is an external diagnostic, not simulator state or an acceptance oracle. Stdout replay
//! captures keep their existing schema. The caller owns a stationary executable from launch through
//! replay. Its pathname file digest is cached per process, not proof of the loaded image if that
//! precondition is violated.

use std::{
    fs::File,
    io::{self, Read, Write},
    sync::OnceLock,
};

use serde::Serialize;
use sha2::{Digest, Sha256};

use super::{INITIAL_STATE_ID, MODEL_CONFIG, SCHEDULER_VERSION, SEEDED_ENGINE_LIMITS};

#[derive(Serialize)]
struct Reproduction {
    kind: &'static str,
    schema_version: u32,
    source_sha256: &'static str,
    executable_file_sha256: &'static str,
    executable_file_assumption: &'static str,
    compiler_version: &'static str,
    target: &'static str,
    build_profile: &'static str,
    optimization_level: &'static str,
    rustflags: &'static str,
    debug_assertions: bool,
    config: kuna_core::Config,
    operations_max: usize,
    buffers_max: usize,
    initial_state: &'static str,
    scheduler_version: u32,
    seed: u64,
    event_prefix: u32,
}

/// Flushes identity to stderr, releases the output lock, then executes the seeded history.
/// The caller must keep the executable file unchanged from process launch through replay. Hashing
/// `current_exe()` observes a pathname file, not the loaded image after concurrent replacement.
/// A file-read or output failure prevents execution. A later panic does not erase the record.
pub(super) fn before<T>(
    seed: u64,
    event_prefix: u32,
    execute: impl FnOnce() -> T,
) -> io::Result<T> {
    let record = Reproduction {
        kind: "simulation-reproduction",
        schema_version: 1,
        source_sha256: env!("KUNA_SOURCE_SHA256"),
        executable_file_sha256: executable_file_sha256()?,
        executable_file_assumption: "unchanged_since_launch",
        compiler_version: env!("KUNA_COMPILER"),
        target: env!("KUNA_TARGET"),
        build_profile: env!("KUNA_BUILD_PROFILE"),
        optimization_level: env!("KUNA_OPT_LEVEL"),
        rustflags: env!("KUNA_RUSTFLAGS"),
        debug_assertions: cfg!(debug_assertions),
        config: MODEL_CONFIG,
        operations_max: SEEDED_ENGINE_LIMITS.operations_max,
        buffers_max: SEEDED_ENGINE_LIMITS.buffers_max,
        initial_state: INITIAL_STATE_ID,
        scheduler_version: SCHEDULER_VERSION,
        seed,
        event_prefix,
    };
    write_then(io::stderr().lock(), &record, execute)
}

fn executable_file_sha256() -> io::Result<&'static str> {
    static IDENTITY: OnceLock<String> = OnceLock::new();
    if let Some(identity) = IDENTITY.get() {
        return Ok(identity);
    }
    let mut executable = File::open(std::env::current_exe()?)?;
    let mut hasher = Sha256::new();
    let mut buffer = [0; 64 * 1024];
    loop {
        let count = executable.read(&mut buffer)?;
        if count == 0 {
            break;
        }
        hasher.update(&buffer[..count]);
    }
    Ok(IDENTITY.get_or_init(|| format!("{:x}", hasher.finalize())))
}

fn write_then<T>(
    mut output: impl Write,
    record: &impl Serialize,
    execute: impl FnOnce() -> T,
) -> io::Result<T> {
    serde_json::to_writer(&mut output, record)?;
    output.write_all(b"\n")?;
    output.flush()?;
    drop(output);
    Ok(execute())
}

#[cfg(test)]
#[allow(
    clippy::unwrap_used,
    reason = "Test setup and assertions fail by panicking"
)]
mod tests {
    use std::panic::{AssertUnwindSafe, catch_unwind};

    use super::*;

    #[test]
    fn unit_reproduction_is_flushed_before_a_panicking_history() {
        #[derive(Default)]
        struct Observation {
            bytes: Vec<u8>,
            flushed: bool,
        }
        impl Write for Observation {
            fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
                self.bytes.extend_from_slice(bytes);
                Ok(bytes.len())
            }
            fn flush(&mut self) -> io::Result<()> {
                self.flushed = true;
                Ok(())
            }
        }

        let mut output = Observation::default();
        let failure = catch_unwind(AssertUnwindSafe(|| {
            write_then(
                &mut output,
                &serde_json::json!({"seed": 19, "event_prefix": 37}),
                || panic!("independent history failure"),
            )
        }));
        assert!(failure.is_err());
        assert!(output.flushed);
        assert_eq!(output.bytes, b"{\"event_prefix\":37,\"seed\":19}\n");
    }

    #[test]
    fn unit_reproduction_output_failure_prevents_execution() {
        struct FailedOutput {
            fail_write: bool,
        }
        impl Write for FailedOutput {
            fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
                if self.fail_write {
                    Err(io::Error::other("output unavailable"))
                } else {
                    Ok(bytes.len())
                }
            }
            fn flush(&mut self) -> io::Result<()> {
                Err(io::Error::other("flush failed"))
            }
        }
        for fail_write in [true, false] {
            let mut executed = false;
            let result = write_then(FailedOutput { fail_write }, &"recipe", || executed = true);
            assert!(result.is_err());
            assert!(!executed);
        }
    }
}
