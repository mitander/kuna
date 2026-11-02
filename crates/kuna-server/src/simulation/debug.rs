//! Fixed cancellation checkpoints that separate request reuse from physical settlement.

use kuna_core::Config;
use kuna_engine::{AppliedWrite, Engine, PrivateFile};

use super::{
    DebugResult, DebugStage, Error, MODEL_ENGINE_LIMITS, ModelFile,
    operations::{
        audit_core_records, cleanup, complete_write, digest_for, finish_publication, issue_write,
        key_for,
    },
    require,
};

/// Runs the fixed cancellation history. Garbage stays charged through slot reuse and late I/O.
pub(crate) fn debug_flow(stop_after: DebugStage) -> Result<DebugResult, Error> {
    let mut state = Engine::new(
        Config {
            disk_bytes_max: 1024,
            entries_max: 4,
            uploads_max: 1,
            readers_max: 2,
        },
        MODEL_ENGINE_LIMITS,
    )?;
    let old = state.begin_upload(key_for(0), 10)?;
    let first = issue_write(
        &mut state,
        old,
        PrivateFile::new(ModelFile::new(Vec::new())),
        &[0; 3],
        0,
    )?;
    let AppliedWrite { private, delivered, .. } = complete_write(&mut state, first, false, 0)?;
    require(delivered, "initial prefix accepted")?;
    let pending = issue_write(&mut state, old, private, &[0; 7], 0)?;
    let garbage = state.cancel_upload(old)?;
    let cancelled = state.inspect(0);
    require(
        cancelled.reserved_bytes == 0 && cancelled.stored_bytes == 58,
        "cancel retains physical charge",
    )?;
    let mut result = DebugResult {
        schema_version: 1,
        stage: stop_after,
        cancelled,
        reused: None,
        stale_accepted: None,
        finished: cancelled,
    };
    if stop_after == DebugStage::ReservationReleased {
        return Ok(result);
    }

    let reused = state.begin_upload(key_for(1), 20)?;
    require(
        old.slot() == reused.slot() && old.generation() != reused.generation(),
        "request slot generation advances",
    )?;
    result.reused = Some(reused);
    result.finished = state.inspect(0);
    if stop_after == DebugStage::SlotReused {
        return Ok(result);
    }

    let before_entries: Vec<_> = state.entries().collect();
    let before_uploads: Vec<_> = state.uploads().collect();
    let before_reads: Vec<_> = state.readers().collect();
    let before_capture = state.inspect(0);
    state.inspect(usize::MAX);
    require(
        before_entries.into_iter().eq(state.entries())
            && before_uploads.into_iter().eq(state.uploads())
            && before_reads.into_iter().eq(state.readers())
            && before_capture == state.inspect(0),
        "inspection changes authority",
    )?;

    let AppliedWrite {
        private: settled,
        delivered: was_stale_accepted,
        ..
    } = complete_write(&mut state, pending, false, 0)?;
    drop(settled);
    require(
        !was_stale_accepted
            && state
                .upload(reused)
                .is_some_and(|upload| upload.written_bytes() == 0),
        "stale completion changed reused upload",
    )?;
    result.stale_accepted = Some(was_stale_accepted);
    result.finished = state.inspect(0);
    if stop_after == DebugStage::StaleRejected {
        return Ok(result);
    }

    cleanup(&mut state, garbage)?;
    let job = issue_write(
        &mut state,
        reused,
        PrivateFile::new(ModelFile::new(Vec::new())),
        &[0; 20],
        0,
    )?;
    let AppliedWrite { private: settled, delivered, .. } =
        complete_write(&mut state, job, false, 0)?;
    require(delivered, "replacement write accepted")?;
    state.seal(reused, digest_for(1))?;
    finish_publication(&mut state, reused, settled)?;
    audit_core_records(&state)?;
    result.finished = state.inspect(0);
    Ok(result)
}

#[cfg(test)]
#[allow(
    clippy::unwrap_used,
    reason = "Test setup and assertions fail by panicking"
)]
mod tests {
    use serde::Serialize;

    use super::*;

    #[test]
    fn sim_cancel_inspect_stale_completion_and_exact_replay() {
        let first = debug_flow(DebugStage::Complete).unwrap();
        assert_eq!(first, debug_flow(DebugStage::Complete).unwrap());

        #[derive(Serialize)]
        struct Charges {
            event_position: u64,
            reserved_bytes: u64,
            stored_bytes: u64,
        }

        #[derive(Serialize)]
        struct Complete {
            event_position: u64,
            reserved_bytes: u64,
            stored_bytes: u64,
            stale_count: u64,
        }

        #[derive(Serialize)]
        struct Semantic {
            schema_version: u32,
            cancelled: Charges,
            reused_generation: u64,
            stale_accepted: bool,
            complete: Complete,
        }

        let semantic = Semantic {
            schema_version: 1,
            cancelled: Charges {
                event_position: first.cancelled.event_position,
                reserved_bytes: first.cancelled.reserved_bytes,
                stored_bytes: first.cancelled.stored_bytes,
            },
            reused_generation: first.reused.unwrap().generation(),
            stale_accepted: first.stale_accepted.unwrap(),
            complete: Complete {
                event_position: first.finished.event_position,
                reserved_bytes: first.finished.reserved_bytes,
                stored_bytes: first.finished.stored_bytes,
                stale_count: first.finished.stale_count,
            },
        };
        let mut buffer = [0; 1024];
        let actual = crate::diagnostic::encode(&mut buffer, &semantic).unwrap();
        let actual: serde_json::Value = serde_json::from_slice(actual).unwrap();
        let expected: serde_json::Value =
            serde_json::from_str(include_str!("../snapshots/cancel_reuse.json")).unwrap();
        assert_eq!(actual, expected);
    }
}
