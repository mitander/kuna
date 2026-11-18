//! Scheduler version 6 operation inventory, selection policy and deterministic random stream.
//!
//! Selection consumes five unconditional draws per event. The selected branch in History
//! determines whether any additional draws occur.

use super::{KEY_COUNT, PENDING_UPLOADS_MAX, PINNED_READS_MAX};

const HOT_KEY_COUNT: usize = 2;
pub(super) const WORKLOAD_WINDOW_EVENTS: u32 = 512;
pub(super) const FAULT_WINDOW_EVENTS: u32 = 128;

// Declaration order fixes the coverage bits, independently of the draw order in `ALL`.
#[derive(Clone, Copy)]
pub(super) enum Operation {
    BeginUpload,
    IssueWrite,
    CompleteIo,
    NotifyPublication,
    ApplyPublication,
    FailIo,
    SealUpload,
    StartPublication,
    CancelUpload,
    BeginRead,
    EndRead,
    ExecuteClose,
    NotifyClose,
    ApplyClose,
    Evict,
    Restart,
    ReapGarbage,
    Inspect,
}

impl Operation {
    // This array maps version 6 operation draws to operations.
    const ALL: [Self; 18] = [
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

    pub(super) fn coverage_bit(self) -> u32 {
        1 << self as u8
    }
}

// Indices select fixture records, not Core pool slots.
pub(super) struct Selection {
    pub(super) event_index: u32,
    pub(super) key_index: usize,
    pub(super) upload_index: usize,
    pub(super) read_index: usize,
    pub(super) operation: Operation,
    pub(super) is_healthy_window: bool,
}

impl Selection {
    /// Always draws the key, hot-key bias, upload index, read index and operation, in that order.
    /// The healthy-window remap uses the operation already drawn.
    pub(super) fn choose(random: &mut Random, event_index: u32) -> Self {
        let mut key_index = random.below(KEY_COUNT as u64);
        if random.below(2) == 1 {
            key_index %= HOT_KEY_COUNT;
        }
        let upload_index = random.below(PENDING_UPLOADS_MAX as u64);
        let read_index = random.below(PINNED_READS_MAX as u64);
        let mut operation = Operation::ALL[random.below(Operation::ALL.len() as u64)];

        let is_healthy_window = event_index % WORKLOAD_WINDOW_EVENTS >= FAULT_WINDOW_EVENTS;
        if is_healthy_window
            && matches!(
                operation,
                Operation::FailIo | Operation::CancelUpload | Operation::Restart
            )
        {
            operation = Operation::CompleteIo;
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

// SplitMix64 fixes the scheduler stream independently of a library's changing default RNG.
// It is not used for keys, credentials or cryptographic decisions.
pub(super) struct Random(pub(super) u64);

impl Random {
    pub(super) fn next(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9e3779b97f4a7c15);
        let mut value = self.0;
        value = (value ^ (value >> 30)).wrapping_mul(0xbf58476d1ce4e5b9);
        value = (value ^ (value >> 27)).wrapping_mul(0x94d049bb133111eb);
        value ^ (value >> 31)
    }

    pub(super) fn below(&mut self, upper: u64) -> usize {
        usize::try_from(self.next() % upper)
            .expect("scheduler bounds are small fixture counts representable as usize")
    }
}
