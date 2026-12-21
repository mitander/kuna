//! Deterministic Engine/Core histories checked against independent values and resource owners.
//!
//! `seeded` owns scheduling and its semantic value oracle. `debug` owns the fixed cancellation
//! walkthrough. `operations` drives modeled Engine jobs without replacing production coordination.
//! Fixed test-only `reads` histories instead verify literal bytes and digest vectors. These modeled
//! histories do not qualify native filesystem behavior, real worker delivery or permanently stalled
//! I/O. `reproduction` records the source, executable and scheduler identities before seeded work.

mod debug;
#[cfg(test)]
mod namespace;
mod operations;
#[cfg(test)]
mod reads;
mod reproduction;
mod seeded;

use std::io;

use kuna_core::{Config, Failure, UploadId, inspection::CoreSnapshot};
use kuna_engine::{Limits, OperationError};
use serde::Serialize;

pub(super) use debug::debug_flow;
pub(super) use seeded::run;

// Pending I/O still needs an owner after cancellation and reuse of its Core upload slot.
const PENDING_UPLOADS_MAX: usize = 4;

const MODEL_ENGINE_LIMITS: Limits = Limits {
    operations_max: PENDING_UPLOADS_MAX,
    buffers_max: PENDING_UPLOADS_MAX,
};

// Three credits let pending uploads pressure idle close debt without increasing the entry pool.
// Fixed histories retain their four-credit schedules and physical observations.
const SEEDED_ENGINE_LIMITS: Limits = Limits { operations_max: 3, buffers_max: 3 };

// Keep this expected charge independent of Core's accounting helpers and constants.
const EXPECTED_ENVELOPE_BYTES: u64 = 48;

/// Small Core limits that force overlapping metadata use in replay histories tied to this source.
pub(super) const MODEL_CONFIG: Config = Config {
    disk_bytes_max: 512,
    entries_max: 4,
    uploads_max: 2,
    readers_max: 2,
};

/// Name of the initial value fixture recorded in replay bookmarks.
pub(super) const INITIAL_STATE_ID: &str = "two_complete_values_v1";

/// Version of operation selection and RNG draw order, recorded with the source and seed.
pub(super) const SCHEDULER_VERSION: u32 = 7;

/// Largest event prefix accepted by both exploration and its CLI adapter.
pub(super) const EVENT_COUNT_MAX: u32 = 1_000_000;

// Private file bytes have a real owned lifetime. Namespace values remain in the semantic oracle.
type ModelFile = io::Cursor<Vec<u8>>;

/// An unexpected coordination/Core rejection, reproduction failure or independent observation
/// error.
#[derive(Debug)]
pub(super) enum Error {
    /// Could not record the inputs needed to reproduce the history.
    Reproduction(io::Error),
    /// Core rejected a modeled transition.
    Core(Failure),
    /// Engine rejected a modeled operation.
    Operation(OperationError),
    /// Diagnostic label for a failed simulation check, including bounds or progress checks.
    Check(&'static str),
}

impl From<Failure> for Error {
    fn from(failure: Failure) -> Self {
        Self::Core(failure)
    }
}

impl From<OperationError> for Error {
    fn from(failure: OperationError) -> Self {
        Self::Operation(failure)
    }
}

impl std::fmt::Display for Error {
    fn fmt(&self, output: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Reproduction(failure) => write!(output, "reproduction: {failure}"),
            Self::Core(failure) => write!(output, "core: {failure}"),
            Self::Operation(failure) => write!(output, "operation: {failure}"),
            Self::Check(label) => output.write_str(label),
        }
    }
}

impl std::error::Error for Error {}

/// Stop point in the fixed cancellation history, separate from the random scheduler prefix.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum DebugStage {
    /// Stop after cancellation releases the original reservation.
    ReservationReleased,
    /// Stop after a new upload claims the reusable slot.
    SlotReused,
    /// Stop after rejecting the old write notification.
    StaleRejected,
    /// Run the entire debug history through its final observation.
    Complete,
}

impl DebugStage {
    /// Accepts exact serialized stage tags, returning `None` for unknown names or aliases.
    pub(super) fn parse(value: &str) -> Option<Self> {
        match value {
            "reservation_released" => Some(Self::ReservationReleased),
            "slot_reused" => Some(Self::SlotReused),
            "stale_rejected" => Some(Self::StaleRejected),
            "complete" => Some(Self::Complete),
            _ => None,
        }
    }
}

/// Bounded state observed at a fixed-history stop, including the cancelled upload's charge.
/// These records are for diagnostics. They cannot restore a live Core or its pending I/O.
#[derive(Debug, Eq, PartialEq, Serialize)]
pub(super) struct DebugResult {
    schema_version: u32,
    stage: DebugStage,
    cancelled: CoreSnapshot,
    reused: Option<UploadId>,
    stale_accepted: Option<bool>,
    #[serde(rename = "final")]
    finished: CoreSnapshot,
}

/// Counts important operation overlaps in one event prefix. This is not an exhaustive safety proof.
#[derive(Clone, Debug, Default, Eq, PartialEq, Serialize)]
pub(super) struct SemanticCoverage {
    cancel_with_pending_io: u32,
    stale_completion_after_reuse: u32,
    failed_publication: u32,
    replacement_with_pinned_reader: u32,
    metadata_exhaustion: u32,
    failed_write_after_partial: u32,
    publication_executed: u32,
    publication_notified: u32,
    fenced_read: u32,
    fenced_admission: u32,
    unrelated_work_while_result_held: u32,
    publication_applied_while_other_held: u32,
    failed_cleanup: u32,
    close_prepared: u32,
    close_executed: u32,
    close_notified: u32,
    close_credit_pressure: u32,
    close_after_pressure: u32,
    replacement_while_closing: u32,
    unrelated_work_while_close_held: u32,
    competitor_waited_for_cancelled_unlink: u32,
}

/// Observations for one seeded prefix, plus the number of events needed to settle it.
/// `coverage` marks operations exercised, not just successes. `signature` folds expected live
/// digests, not pending owners or the full model state. Prefix counters exclude the fair tail.
/// Pair this with source and configuration identities before using it as replay evidence.
#[derive(Clone, Debug, Eq, PartialEq, Serialize)]
pub(super) struct RunResult {
    signature: u64,
    events: u32,
    coverage: u32,
    published_count: u32,
    semantic_coverage: SemanticCoverage,
    settlement_events: u32,

    // Internal progress assertion, deliberately excluded from the versioned replay output.
    #[serde(skip)]
    healthy_published_count: u32,
}

fn require(condition: bool, label: &'static str) -> Result<(), Error> {
    if condition {
        Ok(())
    } else {
        Err(Error::Check(label))
    }
}
