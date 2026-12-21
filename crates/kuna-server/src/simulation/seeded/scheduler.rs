//! Scheduler version 7 operation inventory, selection policy and deterministic random stream.
//!
//! Selection consumes five unconditional draws per event. The selected branch in History
//! determines whether any additional draws occur.

use super::{KEY_COUNT, PENDING_UPLOADS_MAX, PINNED_READS_MAX};

const HOT_KEY_COUNT: usize = 2;

/// Length of one repeating event window, including its fault and healthy portions.
pub(super) const WORKLOAD_WINDOW_EVENTS: u32 = 512;

/// Initial events in each workload window during which fault choices are not remapped.
pub(super) const FAULT_WINDOW_EVENTS: u32 = 128;

/// Scheduler choice. Declaration order fixes the coverage bits independently of the draw order.
#[derive(Clone, Copy)]
pub(super) enum Operation {
    /// Attempt to reserve a private entry for the selected upload.
    BeginUpload,
    /// Offer a prefix of the selected upload's body to the modeled worker.
    IssueWrite,
    /// Advance eligible write or publication work with a successful physical result.
    CompleteIo,
    /// Record the known publication outcome without applying it.
    NotifyPublication,
    /// Apply the notified publication and settle its owners.
    ApplyPublication,
    /// Advance eligible work with a known physical failure.
    FailIo,
    /// Record the completed body length and digest before publication.
    SealUpload,
    /// Prepare and submit the selected sealed upload for publication.
    StartPublication,
    /// Cancel the selected request without losing any outstanding return.
    CancelUpload,
    /// Open a pinned read of the selected fixture key.
    BeginRead,
    /// Request or retry close preparation without releasing the reader pin.
    EndRead,
    /// Physically close a prepared read before reporting the result.
    ExecuteClose,
    /// Record that descriptor closure finished without releasing the pin.
    NotifyClose,
    /// Settle a notified close and release its pin.
    ApplyClose,
    /// Attempt a bounded victim selection and modeled unlink.
    Evict,
    /// Rebuild modeled state from the values visible across restart.
    Restart,
    /// Attempt to unlink abandoned private storage. Failure leaves it charged for retry.
    ReapGarbage,
    /// Observe the current state without intentionally mutating it.
    Inspect,
    /// Request a PUT that needs both initial values reclaimed.
    BeginPressure,
    /// Give the pressure request or its outstanding eviction one turn.
    AdvanceAdmission,
    /// Disconnect during the second physical result, racing its notification.
    CancelAdmission,
}

impl Operation {
    // Preserve the ordinary stream. Pressure turns reuse draws for otherwise idle upload work.
    const ORDINARY: [Self; 18] = [
        Self::BeginUpload,
        Self::IssueWrite,
        Self::CompleteIo,
        Self::NotifyPublication,
        Self::ApplyPublication,
        Self::FailIo,
        Self::SealUpload,
        Self::StartPublication,
        Self::CancelUpload,
        Self::BeginRead,
        Self::EndRead,
        Self::ExecuteClose,
        Self::NotifyClose,
        Self::ApplyClose,
        Self::Evict,
        Self::Restart,
        Self::ReapGarbage,
        Self::Inspect,
    ];

    /// Returns the stable bit for this operation in the scheduler coverage mask.
    pub(super) fn coverage_bit(self) -> u32 {
        1 << self as u8
    }
}

/// One scheduled turn. Indices select fixture records, not Core pool slots. The seeded prefix
/// uses random choices. Settlement selects records directly and forces healthy behavior.
pub(super) struct Selection {
    /// Zero-based prefix position. Settlement reuses the prefix length or zero.
    pub(super) event_index: u32,
    /// Fixture key index, subject to hot-key bias in the prefix.
    pub(super) key_index: usize,
    /// Candidate slot in the model's pending-upload array.
    pub(super) upload_index: usize,
    /// Candidate slot in the model's pinned-read array.
    pub(super) read_index: usize,
    /// Operation after applying the healthy-window remap.
    pub(super) operation: Operation,
    /// Whether fault choices are remapped for this event.
    pub(super) is_healthy_window: bool,
}

impl Selection {
    /// Always draws the key, hot-key bias, upload index, read index and operation, in that order.
    /// One quarter of seeds start with pressure. Neither remap consumes another draw.
    pub(super) fn choose(random: &mut Random, event_index: u32, has_pressure: bool) -> Self {
        let starts_pressure = event_index == 0 && random.0.is_multiple_of(4);
        let mut key_index = random.below(KEY_COUNT as u64);
        if random.below(2) == 1 {
            key_index %= HOT_KEY_COUNT;
        }
        let upload_index = random.below(PENDING_UPLOADS_MAX as u64);
        let read_index = random.below(PINNED_READS_MAX as u64);
        let mut operation = Operation::ORDINARY[random.below(Operation::ORDINARY.len() as u64)];

        let is_healthy_window = event_index % WORKLOAD_WINDOW_EVENTS >= FAULT_WINDOW_EVENTS;
        if is_healthy_window
            && matches!(
                operation,
                Operation::FailIo | Operation::CancelUpload | Operation::Restart
            )
        {
            operation = Operation::CompleteIo;
        }

        if starts_pressure {
            operation = Operation::BeginPressure;
        } else if has_pressure {
            operation = match operation {
                Operation::IssueWrite | Operation::CompleteIo | Operation::Evict => {
                    Operation::AdvanceAdmission
                }
                Operation::CancelUpload | Operation::FailIo => Operation::CancelAdmission,
                other => other,
            };
        }

        Self {
            event_index,
            key_index,
            upload_index,
            read_index,
            operation,
            is_healthy_window,
        }
    }
}

/// SplitMix64 stream for deterministic replay, independent of library RNG changes.
/// The field starts at the seed and holds stream state, not the last mixed output.
/// Use it for fixture scheduling, not cryptographic decisions.
pub(super) struct Random(pub(super) u64);

impl Random {
    /// Advances the stream by exactly one draw and returns the full mixed value.
    pub(super) fn next(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9e3779b97f4a7c15);
        let mut value = self.0;
        value = (value ^ (value >> 30)).wrapping_mul(0xbf58476d1ce4e5b9);
        value = (value ^ (value >> 27)).wrapping_mul(0x94d049bb133111eb);
        value ^ (value >> 31)
    }

    /// Consumes one draw using the scheduler's modulo mapping. Pass a nonzero fixture bound
    /// representable as `usize`. Replacing modulo with rejection sampling would change replays.
    pub(super) fn below(&mut self, upper: u64) -> usize {
        usize::try_from(self.next() % upper)
            .expect("scheduler bounds are small fixture counts representable as usize")
    }
}
