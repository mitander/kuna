//! Deterministic scheduler over the real core, with independent values and physical-operation owners.
//!
//! The model stores complete values by key and pins versions, not a copy of the core's pool or
//! eviction algorithm. Atomic rename and eventual I/O completion are modeled assumptions. Native
//! filesystem and client lanes qualify different boundaries. Replay binds source and scheduler.

use kuna_core::{
    Config, Core, Digest, EntryId, EntryState, Failure, Key, ReaderId, UploadId,
    inspection::CoreSnapshot,
};
use serde::Serialize;

const KEY_COUNT: usize = 8;
const PINNED_READS_MAX: usize = MODEL_CONFIG.readers_max;

// Physical owners can outlive cancellation and reuse of their Core upload slots.
const PENDING_UPLOADS_MAX: usize = 4;

// These workload facts and the RNG draw order define scheduler version 3.
const INITIAL_VALUE_COUNT: usize = 2;
const INITIAL_BODY_BYTES: u64 = 32;
const HOT_KEY_COUNT: usize = 2;
const WORKLOAD_WINDOW_EVENTS: u32 = 512;
const FAULT_WINDOW_EVENTS: u32 = 128;
const WRITE_CHUNK_BYTES_MAX: u64 = 17;
const READ_RELEASE_INTERVAL_EVENTS: u32 = 4;
const RESTART_INTERVAL_EVENTS: u32 = 127;
const EVICTION_SCAN_MAX: usize = 3;
const SIGNATURE_OFFSET_BASIS: u64 = 0xcbf29ce484222325;
const SIGNATURE_PRIME: u64 = 0x100000001b3;

// Keep this charge fact independent of Core's accounting helpers and constants.
const EXPECTED_ENVELOPE_BYTES: u64 = 48;

/// Small production-core bounds that force metadata overlap in the source-bound replay history.
pub(super) const MODEL_CONFIG: Config = Config {
    disk_bytes_max: 512,
    entries_max: 4,
    uploads_max: 2,
    readers_max: 2,
};

/// Names the source-bound initial value fixture recorded in replay bookmarks.
pub(super) const INITIAL_STATE_ID: &str = "two_complete_values_v1";

/// Identity of operation selection and RNG draw order, recorded alongside source and seed.
pub(super) const SCHEDULER_VERSION: u32 = 3;

/// Largest event prefix accepted by both exploration and its CLI adapter.
pub(super) const EVENT_COUNT_MAX: u32 = 1_000_000;

/// Unexpected core rejection or an independently checked semantic invariant failure.
#[derive(Debug)]
pub(super) enum Error {
    Core(Failure),
    Check(&'static str),
}

impl From<Failure> for Error {
    fn from(failure: Failure) -> Self {
        Self::Core(failure)
    }
}

impl std::fmt::Display for Error {
    fn fmt(&self, output: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Core(failure) => write!(output, "core: {failure}"),
            Self::Check(label) => output.write_str(label),
        }
    }
}

impl std::error::Error for Error {}

fn require(condition: bool, label: &'static str) -> Result<(), Error> {
    if condition {
        Ok(())
    } else {
        Err(Error::Check(label))
    }
}

fn key_for(index: u8) -> Key {
    Key::object(&[b'0' + index; 64]).expect("model key indices are decimal digits")
}

fn digest_for(value: u8) -> Digest {
    [value; 32]
}

// Derive charges and ownership from records, without using accounting helpers as expectations.
fn audit_core_records(state: &Core) -> Result<(), Error> {
    let mut reserved_bytes = 0;
    let mut stored_bytes = 0;

    for (slot, entry) in state.entries().enumerate() {
        let value = entry.value();
        let mut reader_count = 0;
        let mut writer_count = 0;
        for reader in state.readers() {
            if reader.entry().slot() == slot {
                require(entry.id() == reader.entry(), "reader generation")?;
                reader_count += 1;
            }
        }

        for upload in state.uploads() {
            if upload.entry().slot() == slot {
                require(entry.id() == upload.entry(), "writer generation")?;
                require(
                    upload.written_bytes() <= value.body_bytes(),
                    "writer length",
                )?;
                writer_count += 1;
            }
        }

        require(entry.reader_count() == reader_count, "reader count")?;
        require(
            writer_count == usize::from(entry.state() == EntryState::Private),
            "private writer owner",
        )?;

        match entry.state() {
            EntryState::Free => require(reader_count == 0, "free entry pinned")?,
            EntryState::Private => reserved_bytes += value.body_bytes() + EXPECTED_ENVELOPE_BYTES,
            EntryState::Live | EntryState::Retired | EntryState::Garbage => {
                stored_bytes += value.body_bytes() + EXPECTED_ENVELOPE_BYTES
            }
        }

        if entry.state() == EntryState::Live {
            for other in state.entries().skip(slot + 1) {
                require(
                    other.state() != EntryState::Live || value.key() != other.value().key(),
                    "duplicate live key",
                )?;
            }
        }
    }

    let observed = state.inspect(0);
    require(
        reserved_bytes == observed.reserved_bytes,
        "record reservation sum",
    )?;
    require(stored_bytes == observed.stored_bytes, "record storage sum")?;
    require(
        reserved_bytes + stored_bytes <= observed.disk_bytes_max,
        "configured byte bound",
    )
}

fn publish(state: &mut Core, key: Key, body_bytes: u64, digest: Digest) -> Result<(), Error> {
    let upload = state.begin_upload(key, body_bytes)?;
    require(
        state.wrote(upload, 0, body_bytes)?,
        "complete write accepted",
    )?;
    state.seal(upload, digest)?;
    state.start_publish(upload)?;
    state.published(upload)?;
    Ok(())
}

/// Stop point in the fixed cancellation history, separate from the random scheduler prefix.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum DebugStage {
    ReservationReleased,
    SlotReused,
    StaleRejected,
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

/// Bounded observations at the selected fixed-history stop, including the cancellation charge.
/// Captures are diagnostic records, not state that can restore a live core or its physical I/O.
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

/// One reviewed cancellation history. The garbage charge outlives request-slot reuse and late I/O.
pub(super) fn debug_flow(stop_after: DebugStage) -> Result<DebugResult, Error> {
    let mut state = Core::new(Config {
        disk_bytes_max: 1024,
        entries_max: 4,
        uploads_max: 1,
        readers_max: 2,
    })?;
    let old = state.begin_upload(key_for(0), 10)?;
    state.wrote(old, 0, 3)?;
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

    let was_stale_accepted = state.wrote(old, 3, 7)?;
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

    // The modeled private I/O fence has now settled. Only successful cleanup permits reaping.
    state.reaped(garbage)?;
    state.wrote(reused, 0, 20)?;
    state.seal(reused, digest_for(1))?;
    state.start_publish(reused)?;
    state.published(reused)?;
    audit_core_records(&state)?;
    result.finished = state.inspect(0);
    Ok(result)
}

#[derive(Clone, Copy)]
struct Value {
    version: u64,
    body_bytes: u64,
}

#[derive(Clone, Copy, Eq, PartialEq)]
enum Phase {
    Writing,
    Sealed,
    Publishing,
    Cancelled,
}

#[derive(Clone, Copy)]
enum PendingIo {
    Write { count_bytes: u64 },
    Publish,
}

#[derive(Clone, Copy)]
struct PendingUpload {
    upload: UploadId,
    entry: EntryId,
    key_index: u8,
    value: Value,
    written_bytes: u64,
    phase: Phase,
    pending_io: Option<PendingIo>,
}

// This order fixes both scheduler choices and coverage bits. Renaming an operation must not
// change the RNG draw count or the histories selected by scheduler version 3.
#[derive(Clone, Copy)]
enum Operation {
    BeginUpload,
    IssueWrite,
    CompleteIo,
    FailIo,
    SealUpload,
    StartPublication,
    CancelUpload,
    BeginRead,
    EndRead,
    Evict,
    Restart,
    ReapGarbage,
    Inspect,
}

impl Operation {
    const ALL: [Self; 13] = [
        Self::BeginUpload,
        Self::IssueWrite,
        Self::CompleteIo,
        Self::FailIo,
        Self::SealUpload,
        Self::StartPublication,
        Self::CancelUpload,
        Self::BeginRead,
        Self::EndRead,
        Self::Evict,
        Self::Restart,
        Self::ReapGarbage,
        Self::Inspect,
    ];

    fn coverage_bit(self) -> u16 {
        1 << self as u8
    }
}

#[derive(Clone, Copy)]
struct PinnedValue {
    reader: ReaderId,
    entry: EntryId,
    key_index: u8,
    value: Value,
}

/// Counts consequential interleavings observed in one prefix, not an exhaustive safety proof.
#[derive(Debug, Default, Eq, PartialEq, Serialize)]
pub(super) struct SemanticCoverage {
    cancel_with_pending_io: u32,
    stale_completion_after_reuse: u32,
    failed_publication: u32,
    replacement_with_pinned_reader: u32,
    metadata_exhaustion: u32,
    failed_write_after_partial: u32,
}

/// Semantic signature, operation coverage and progress observations for one seeded prefix.
/// The caller pairs this with source/configuration identity before using it as replay evidence.
#[derive(Debug, Eq, PartialEq, Serialize)]
pub(super) struct RunResult {
    signature: u64,
    events: u32,
    coverage: u16,
    published_count: u32,
    semantic_coverage: SemanticCoverage,

    // Internal schedule observation, excluded from the versioned replay payload.
    #[serde(skip)]
    healthy_published_count: u32,
}

fn value_digest(value: Value) -> Digest {
    let mut digest = [0; 32];
    let version_bytes = value.version.to_le_bytes();
    digest[..version_bytes.len()].copy_from_slice(&version_bytes);
    digest
}

// SplitMix64 fixes the scheduler stream independently of a library's changing default RNG.
// It is not used for keys, credentials or cryptographic decisions.
struct Random(u64);

impl Random {
    fn next(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9e3779b97f4a7c15);
        let mut value = self.0;
        value = (value ^ (value >> 30)).wrapping_mul(0xbf58476d1ce4e5b9);
        value = (value ^ (value >> 27)).wrapping_mul(0x94d049bb133111eb);
        value ^ (value >> 31)
    }

    fn below(&mut self, upper: u64) -> usize {
        (self.next() % upper) as usize
    }
}

/// Runs a bounded prefix from two specified complete values. Every event compares independent
/// value/ownership observations against the real core. Permanent I/O stalls are not modeled liveness.
pub(super) fn run(seed: u64, event_count: u32) -> Result<RunResult, Error> {
    require(event_count <= EVENT_COUNT_MAX, "event prefix exceeds bound")?;

    let mut state = Core::new(MODEL_CONFIG)?;
    let mut random = Random(seed);
    let mut disk: [Option<Value>; KEY_COUNT] = [None; KEY_COUNT];
    let mut pending: [Option<PendingUpload>; PENDING_UPLOADS_MAX] = [None; PENDING_UPLOADS_MAX];
    let mut pinned: [Option<PinnedValue>; PINNED_READS_MAX] = [None; PINNED_READS_MAX];
    let mut signature = SIGNATURE_OFFSET_BASIS ^ seed;
    let mut coverage = 0;
    let mut published_count = 0;
    let mut healthy_published_count = 0;
    let mut semantic_coverage = SemanticCoverage::default();

    for (index, slot) in disk.iter_mut().enumerate().take(INITIAL_VALUE_COUNT) {
        let value = Value {
            version: index as u64 + 1,
            body_bytes: INITIAL_BODY_BYTES,
        };
        *slot = Some(value);
        publish(
            &mut state,
            key_for(index as u8),
            value.body_bytes,
            value_digest(value),
        )?;
    }

    for event_index in 0..event_count {
        let mut key_index = random.below(KEY_COUNT as u64);
        if random.below(2) == 1 {
            key_index %= HOT_KEY_COUNT;
        }
        let transfer_index = random.below(PENDING_UPLOADS_MAX as u64);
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

        match operation {
            Operation::BeginUpload if pending[transfer_index].is_none() => {
                let value = Value {
                    version: u64::from(event_index) + INITIAL_VALUE_COUNT as u64 + 1,
                    body_bytes: 1 + random.below(64) as u64,
                };
                match state.begin_upload(key_for(key_index as u8), value.body_bytes) {
                    Ok(upload) => {
                        pending[transfer_index] = Some(PendingUpload {
                            upload,
                            entry: state
                                .upload(upload)
                                .ok_or(Error::Check("admitted upload absent"))?
                                .entry(),
                            key_index: key_index as u8,
                            value,
                            written_bytes: 0,
                            phase: Phase::Writing,
                            pending_io: None,
                        });
                        coverage |= operation.coverage_bit();
                    }
                    Err(Failure::MetadataFull) => semantic_coverage.metadata_exhaustion += 1,
                    Err(Failure::Busy | Failure::Capacity | Failure::UploadsFull) => {}
                    Err(failure) => return Err(failure.into()),
                }
            }
            Operation::IssueWrite => {
                if let Some(request) = &mut pending[transfer_index]
                    && request.phase == Phase::Writing
                    && request.pending_io.is_none()
                    && request.written_bytes < request.value.body_bytes
                {
                    let remaining_bytes = request.value.body_bytes - request.written_bytes;
                    let count_bytes = WRITE_CHUNK_BYTES_MAX.min(remaining_bytes);
                    request.pending_io = Some(PendingIo::Write { count_bytes });
                    coverage |= operation.coverage_bit();
                }
            }
            Operation::CompleteIo => {
                if let Some(mut request) = pending[transfer_index]
                    && let Some(completed_io) = request.pending_io
                {
                    match completed_io {
                        PendingIo::Publish => {
                            for pin in pinned.iter().flatten() {
                                if pin.key_index == request.key_index {
                                    semantic_coverage.replacement_with_pinned_reader += 1;
                                }
                            }

                            // Filesystem rename and metadata application are one owner boundary.
                            // The separate crash schedule splits their observable stages.
                            disk[request.key_index as usize] = Some(request.value);
                            state.published(request.upload)?;
                            pending[transfer_index] = None;
                            published_count += 1;
                            if is_healthy_window {
                                healthy_published_count += 1;
                            }
                        }
                        PendingIo::Write { count_bytes } => {
                            if request.phase == Phase::Cancelled
                                && state
                                    .uploads()
                                    .any(|upload| upload.id().slot() == request.upload.slot())
                                && state.upload(request.upload).is_none()
                            {
                                semantic_coverage.stale_completion_after_reuse += 1;
                            }

                            let was_write_accepted =
                                state.wrote(request.upload, request.written_bytes, count_bytes)?;
                            require(
                                was_write_accepted == (request.phase != Phase::Cancelled),
                                "completion acceptance",
                            )?;
                            if was_write_accepted {
                                let was_duplicate_accepted = state.wrote(
                                    request.upload,
                                    request.written_bytes,
                                    count_bytes,
                                )?;
                                require(!was_duplicate_accepted, "duplicate write accepted")?;
                                request.written_bytes += count_bytes;
                            }

                            request.pending_io = None;
                            pending[transfer_index] = Some(request);
                        }
                    }
                    coverage |= operation.coverage_bit();
                }
            }
            Operation::FailIo => {
                if let Some(request) = &mut pending[transfer_index]
                    && request.phase != Phase::Cancelled
                    && request.pending_io.is_some()
                {
                    if request.phase == Phase::Publishing {
                        semantic_coverage.failed_publication += 1;
                    }
                    if request.phase == Phase::Writing && request.written_bytes > 0 {
                        semantic_coverage.failed_write_after_partial += 1;
                    }

                    if request.phase == Phase::Publishing {
                        state.publication_failed(request.upload)?;
                    } else {
                        state.cancel_upload(request.upload)?;
                    }
                    request.phase = Phase::Cancelled;
                    request.pending_io = None;
                    coverage |= operation.coverage_bit();
                }
            }
            Operation::SealUpload => {
                if let Some(request) = &mut pending[transfer_index]
                    && request.phase == Phase::Writing
                    && request.pending_io.is_none()
                    && request.written_bytes == request.value.body_bytes
                {
                    state.seal(request.upload, value_digest(request.value))?;
                    request.phase = Phase::Sealed;
                    coverage |= operation.coverage_bit();
                }
            }
            Operation::StartPublication => {
                if let Some(request) = &mut pending[transfer_index]
                    && request.phase == Phase::Sealed
                {
                    state.start_publish(request.upload)?;
                    request.phase = Phase::Publishing;
                    request.pending_io = Some(PendingIo::Publish);
                    coverage |= operation.coverage_bit();
                }
            }
            Operation::CancelUpload => {
                if let Some(request) = &mut pending[transfer_index] {
                    if request.phase == Phase::Publishing {
                        require(
                            state.cancel_upload(request.upload) == Err(Failure::State),
                            "cancel publishing succeeded",
                        )?;
                    } else if request.phase != Phase::Cancelled {
                        if request.pending_io.is_some() {
                            semantic_coverage.cancel_with_pending_io += 1;
                        }
                        state.cancel_upload(request.upload)?;
                        request.phase = Phase::Cancelled;
                        coverage |= operation.coverage_bit();
                    }
                }
            }
            Operation::BeginRead if pinned[read_index].is_none() => {
                let reader = state.begin_read(key_for(key_index as u8))?;
                require(
                    disk[key_index].is_some() == reader.is_some(),
                    "read visibility",
                )?;
                if let Some(reader) = reader {
                    pinned[read_index] = Some(PinnedValue {
                        reader,
                        entry: state
                            .reader(reader)
                            .ok_or(Error::Check("missing reader"))?
                            .entry(),
                        key_index: key_index as u8,
                        value: disk[key_index].ok_or(Error::Check("read missing model value"))?,
                    });
                }
                coverage |= operation.coverage_bit();
            }
            Operation::EndRead => {
                if let Some(reader) = pinned[read_index]
                    && event_index % READ_RELEASE_INTERVAL_EVENTS == 0
                {
                    state.end_read(reader.reader)?;
                    pinned[read_index] = None;
                    coverage |= operation.coverage_bit();
                }
            }
            Operation::Evict => {
                if let Some(victim) = state.eviction_candidate(EVICTION_SCAN_MAX) {
                    let selected = state
                        .entry(victim)
                        .ok_or(Error::Check("missing victim"))?
                        .value()
                        .key();
                    let Key::Object(key) = selected else {
                        return Err(Error::Check("unexpected probe eviction"));
                    };
                    let index = (key.bytes()[0] - b'0') as usize;
                    let value = disk[index].ok_or(Error::Check("evicted missing value"))?;
                    for pin in pinned.iter().flatten() {
                        require(pin.value.version != value.version, "evicted pinned version")?;
                    }

                    state.evicted(victim)?;
                    disk[index] = None;
                    coverage |= operation.coverage_bit();
                }
            }
            Operation::Restart if event_index % RESTART_INTERVAL_EVENTS == 0 => {
                state = Core::new(MODEL_CONFIG)?;
                pending = [None; PENDING_UPLOADS_MAX];
                pinned = [None; PINNED_READS_MAX];
                for (index, stored) in disk.iter().enumerate() {
                    if let Some(value) = stored {
                        publish(
                            &mut state,
                            key_for(index as u8),
                            value.body_bytes,
                            value_digest(*value),
                        )?;
                    }
                }
                coverage |= operation.coverage_bit();
            }
            Operation::ReapGarbage => {
                if let Some(request) = pending[transfer_index]
                    && request.phase == Phase::Cancelled
                    && request.pending_io.is_none()
                {
                    state.reaped(request.entry)?;
                    pending[transfer_index] = None;
                    coverage |= operation.coverage_bit();
                }
            }
            Operation::Inspect => {
                let before = state.inspect(0);
                let capture = state.inspect(random.below(16));
                require(
                    before.event_position == capture.event_position,
                    "inspection advances event",
                )?;
                coverage |= operation.coverage_bit();
            }
            Operation::BeginUpload | Operation::BeginRead | Operation::Restart => {}
        }

        audit_core_records(&state)?;
        check_model(&state, &disk, &pending, &pinned, &mut signature)?;
    }

    Ok(RunResult {
        signature,
        events: event_count,
        coverage,
        published_count,
        healthy_published_count,
        semantic_coverage,
    })
}

// The oracle knows complete semantic values and outstanding physical owners. It deliberately
// does not reproduce pool allocation, generation issuance or the production eviction choice.
fn check_model(
    state: &Core,
    disk: &[Option<Value>; KEY_COUNT],
    pending: &[Option<PendingUpload>; PENDING_UPLOADS_MAX],
    pinned: &[Option<PinnedValue>; PINNED_READS_MAX],
    signature: &mut u64,
) -> Result<(), Error> {
    let mut reserved_bytes = 0;
    let mut stored_bytes = 0;

    for private in pending.iter().flatten() {
        if private.phase == Phase::Cancelled {
            require(
                state.upload(private.upload).is_none(),
                "cancelled request retains upload slot",
            )?;
            stored_bytes += private.value.body_bytes + EXPECTED_ENVELOPE_BYTES;
        } else {
            let upload = state
                .upload(private.upload)
                .ok_or(Error::Check("missing upload owner"))?;
            let value = state
                .entry(private.entry)
                .ok_or(Error::Check("missing private entry"))?
                .value();
            require(
                upload.entry() == private.entry && upload.written_bytes() == private.written_bytes,
                "private operation correspondence",
            )?;
            require(
                value.body_bytes() == private.value.body_bytes
                    && value.key() == key_for(private.key_index),
                "private value correspondence",
            )?;
            reserved_bytes += private.value.body_bytes + EXPECTED_ENVELOPE_BYTES;
        }
    }

    for reader in state.readers() {
        let owner_count = pinned
            .iter()
            .flatten()
            .filter(|owner| owner.reader == reader.id())
            .count();
        require(owner_count == 1, "reader/model bijection")?;
    }

    for (index, expected) in disk.iter().enumerate() {
        let found = state.lookup(key_for(index as u8));
        require(expected.is_some() == found.is_some(), "lookup presence")?;
        let mut observed_digest = [0; 32];
        if let Some(value) = expected {
            let observed = state
                .entry(found.ok_or(Error::Check("missing live entry"))?)
                .ok_or(Error::Check("stale live entry"))?
                .value();
            require(
                observed.digest() == value_digest(*value)
                    && observed.body_bytes() == value.body_bytes,
                "lookup value",
            )?;
            stored_bytes += value.body_bytes + EXPECTED_ENVELOPE_BYTES;
            observed_digest = value_digest(*value);
        }
        for byte in observed_digest {
            *signature = (*signature ^ u64::from(byte)).wrapping_mul(SIGNATURE_PRIME);
        }
    }

    for (index, reader) in pinned.iter().enumerate() {
        let Some(pin) = reader else {
            continue;
        };
        let actual = state
            .reader(pin.reader)
            .ok_or(Error::Check("missing pinned reader"))?;
        require(actual.entry() == pin.entry, "pinned read identity")?;
        let value = state
            .entry(actual.entry())
            .ok_or(Error::Check("missing pinned entry"))?
            .value();
        require(
            value.key() == key_for(pin.key_index)
                && value.digest() == value_digest(pin.value)
                && value.body_bytes() == pin.value.body_bytes,
            "pinned value",
        )?;

        let is_still_linked =
            disk[pin.key_index as usize].is_some_and(|value| value.version == pin.value.version);
        let is_already_counted = pinned[..index]
            .iter()
            .flatten()
            .any(|other| other.value.version == pin.value.version);
        if !is_still_linked && !is_already_counted {
            stored_bytes += pin.value.body_bytes + EXPECTED_ENVELOPE_BYTES;
        }
    }

    let capture = state.inspect(0);
    require(
        reserved_bytes == capture.reserved_bytes,
        "model reservation sum",
    )?;
    require(stored_bytes == capture.stored_bytes, "model storage sum")
}

#[cfg(test)]
mod tests {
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
        assert_eq!(
            std::str::from_utf8(actual).unwrap(),
            include_str!("snapshots/cancel_reuse.json").trim_end()
        );
    }

    #[test]
    fn sim_oracle_rejects_wrong_values_and_unowned_pins() {
        let mut state = Core::new(MODEL_CONFIG).unwrap();
        let expected = Value {
            version: 1,
            body_bytes: 3,
        };
        let wrong = Value {
            version: 2,
            body_bytes: 3,
        };
        let mut disk = [None; KEY_COUNT];
        disk[0] = Some(expected);
        let mut signature = 0;

        publish(&mut state, key_for(0), 3, value_digest(wrong)).unwrap();
        assert!(matches!(
            check_model(
                &state,
                &disk,
                &[None; PENDING_UPLOADS_MAX],
                &[None; PINNED_READS_MAX],
                &mut signature,
            ),
            Err(Error::Check("lookup value"))
        ));

        publish(&mut state, key_for(0), 3, value_digest(expected)).unwrap();
        let reader = state.begin_read(key_for(0)).unwrap().unwrap();
        assert!(matches!(
            check_model(
                &state,
                &disk,
                &[None; PENDING_UPLOADS_MAX],
                &[None; PINNED_READS_MAX],
                &mut signature,
            ),
            Err(Error::Check("reader/model bijection"))
        ));
        state.end_read(reader).unwrap();
        check_model(
            &state,
            &disk,
            &[None; PENDING_UPLOADS_MAX],
            &[None; PINNED_READS_MAX],
            &mut signature,
        )
        .unwrap();
    }

    #[test]
    fn sim_interleaved_faults_independent_values_and_ownership() {
        let mut coverage = 0;
        let mut healthy_published_count = 0;
        let mut fault_window_published_count = 0;
        let mut semantic = [0; 6];
        for seed in 0..32 {
            let initial = run(seed, 0).unwrap();
            assert_eq!(initial.healthy_published_count, 0);
            let first = run(seed, 1000).unwrap_or_else(|error| panic!("seed {seed}: {error}"));
            assert_eq!(first, run(seed, 1000).unwrap());
            coverage |= first.coverage;
            healthy_published_count += first.healthy_published_count;

            let fault_start = WORKLOAD_WINDOW_EVENTS;
            let fault_end = fault_start + FAULT_WINDOW_EVENTS;
            let before_fault = run(seed, fault_start).unwrap();
            let after_fault = run(seed, fault_end).unwrap();
            assert_eq!(
                before_fault.healthy_published_count, after_fault.healthy_published_count,
                "fault-window publications credited as healthy for seed {seed}",
            );
            fault_window_published_count +=
                after_fault.published_count - before_fault.published_count;

            let counters = first.semantic_coverage;
            for (sum, count) in semantic.iter_mut().zip([
                counters.cancel_with_pending_io,
                counters.stale_completion_after_reuse,
                counters.failed_publication,
                counters.replacement_with_pinned_reader,
                counters.metadata_exhaustion,
                counters.failed_write_after_partial,
            ]) {
                *sum += count;
            }
        }
        assert!(
            semantic.iter().all(|&count| count != 0),
            "missing semantic coverage: {semantic:?}"
        );
        // The literal protects scheduler version 3, even if the candidate operation list changes.
        assert_eq!(coverage, 0x1fff);
        assert!(
            healthy_published_count > 0,
            "healthy windows must publish new values"
        );
        assert!(
            fault_window_published_count > 0,
            "the fault-window control must include actual publications"
        );
    }

    #[test]
    fn sim_active_reader_pins_replaced_value_and_limits_admission() {
        for body_bytes in [0, 1, 50, kuna_core::OBJECT_BYTES_MAX] {
            let charge_bytes = body_bytes + EXPECTED_ENVELOPE_BYTES;
            let mut state = Core::new(Config {
                disk_bytes_max: 2 * charge_bytes + 24,
                entries_max: 4,
                uploads_max: 2,
                readers_max: 1,
            })
            .unwrap();
            publish(&mut state, key_for(0), body_bytes, digest_for(1)).unwrap();
            let reader = state.begin_read(key_for(0)).unwrap().unwrap();

            publish(&mut state, key_for(0), body_bytes, digest_for(2)).unwrap();
            assert_eq!(state.inspect(0).stored_bytes, 2 * charge_bytes);
            assert_eq!(
                state
                    .entry(state.reader(reader).unwrap().entry())
                    .unwrap()
                    .value()
                    .digest(),
                digest_for(1)
            );
            assert_eq!(state.begin_upload(key_for(1), 1), Err(Failure::Capacity));

            state.end_read(reader).unwrap();
            assert_eq!(state.inspect(0).stored_bytes, charge_bytes);
            let next = state.begin_upload(key_for(1), 1).unwrap();
            let garbage = state.cancel_upload(next).unwrap();
            state.reaped(garbage).unwrap();
            audit_core_records(&state).unwrap();
        }
    }

    #[test]
    fn sim_restart_between_publication_stages_admits_only_complete_values() {
        #[derive(Clone, Copy, Debug, Eq, PartialEq, Ord, PartialOrd)]
        enum CrashStage {
            Reserved,
            BodyWritten,
            Sealed,
            Renamed,
            MetadataApplied,
        }

        for (crash_stage, expected_version) in [
            (CrashStage::Reserved, 1),
            (CrashStage::BodyWritten, 1),
            (CrashStage::Sealed, 1),
            (CrashStage::Renamed, 2),
            (CrashStage::MetadataApplied, 2),
        ] {
            let mut state = Core::new(Config::standard(4096)).unwrap();
            let mut disk_value = 1;
            publish(&mut state, key_for(0), 32, digest_for(1)).unwrap();
            let upload = state.begin_upload(key_for(0), 32).unwrap();
            if crash_stage >= CrashStage::BodyWritten {
                state.wrote(upload, 0, 32).unwrap();
            }
            if crash_stage >= CrashStage::Sealed {
                state.seal(upload, digest_for(2)).unwrap();
            }
            if crash_stage >= CrashStage::Renamed {
                state.start_publish(upload).unwrap();
                disk_value = 2;
            }
            if crash_stage >= CrashStage::MetadataApplied {
                state.published(upload).unwrap();
            }

            state = Core::new(Config::standard(4096)).unwrap();
            publish(&mut state, key_for(0), 32, digest_for(disk_value)).unwrap();
            assert_eq!(
                state
                    .entry(state.lookup(key_for(0)).unwrap())
                    .unwrap()
                    .value()
                    .digest(),
                digest_for(expected_version),
                "crash after {crash_stage:?}",
            );
            audit_core_records(&state).unwrap();
        }
    }
}
