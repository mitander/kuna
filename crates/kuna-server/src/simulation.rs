//! Deterministic simulation of production Engine private writes and Core, with independent owners.
//!
//! The model stores complete values by key and pins their versions. It doesn't copy Core's pools or
//! eviction algorithm. It assumes atomic rename and eventual I/O completion. Native filesystem and
//! client tests check what the model cannot. Replay records the source and scheduler identities.

use std::io::{self, Write as _};

use kuna_core::{
    Config, Digest, EntryId, EntryState, Failure, Key, ReaderId, UploadId, inspection::CoreSnapshot,
};
use kuna_engine::{
    Engine, Limits, PrivateFile, Submission, WriteError, WriteJob, inspection::EngineSnapshot,
};
use serde::Serialize;

const KEY_COUNT: usize = 8;
const PINNED_READS_MAX: usize = MODEL_CONFIG.readers_max;

// Pending I/O still needs an owner after cancellation and reuse of its Core upload slot.
const PENDING_UPLOADS_MAX: usize = 4;

// Private file bytes have a real owned lifetime. Namespace values remain in the semantic oracle.
type ModelFile = io::Cursor<Vec<u8>>;
const MODEL_ENGINE_LIMITS: Limits = Limits {
    operations_max: PENDING_UPLOADS_MAX,
    buffers_max: PENDING_UPLOADS_MAX,
};

// These workload settings and the RNG draw order define scheduler version 3.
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
pub(super) const SCHEDULER_VERSION: u32 = 3;

/// Largest event prefix accepted by both exploration and its CLI adapter.
pub(super) const EVENT_COUNT_MAX: u32 = 1_000_000;

/// An unexpected coordination/Core rejection or a failed independent value/resource check.
#[derive(Debug)]
pub(super) enum Error {
    Core(Failure),
    Write(WriteError),
    Check(&'static str),
}

impl From<Failure> for Error {
    fn from(failure: Failure) -> Self {
        Self::Core(failure)
    }
}

impl From<WriteError> for Error {
    fn from(failure: WriteError) -> Self {
        Self::Write(failure)
    }
}

impl std::fmt::Display for Error {
    fn fmt(&self, output: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Core(failure) => write!(output, "core: {failure}"),
            Self::Write(failure) => write!(output, "write: {failure}"),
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

// Calculate expected charges and owners from records, not Core's accounting helpers.
fn audit_core_records(state: &Engine) -> Result<(), Error> {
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

// Expected owners come from the driver's pending jobs/completions, never Engine's counters.
fn check_credits(capture: &EngineSnapshot, expected: [usize; 4]) -> Result<(), Error> {
    let held = expected.iter().sum::<usize>();
    require(
        capture.schema_version == 1
            && capture.operations_max == PENDING_UPLOADS_MAX
            && [
                capture.preparing,
                capture.queued,
                capture.executing,
                capture.awaiting_application,
            ] == expected
            && capture.available == PENDING_UPLOADS_MAX - held,
        "operation credit owners",
    )?;
    require(
        capture.buffers_max == PENDING_UPLOADS_MAX
            && capture.buffers_available == PENDING_UPLOADS_MAX - held,
        "transfer buffer owners",
    )
}

fn issue_write(
    state: &mut Engine,
    upload: UploadId,
    private: PrivateFile<ModelFile>,
    bytes: &[u8],
    other_queued: usize,
) -> Result<WriteJob<ModelFile>, Error> {
    let job = state
        .prepare_write(upload, private, bytes)
        .map_err(|rejected| rejected.into_parts().0)?;
    check_credits(&state.operations(), [1, other_queued, 0, 0])?;
    let mut queued = None;
    state
        .submit(job, |job| {
            queued = Some(job);
            Submission::Accepted
        })
        .map_err(|rejected| rejected.into_parts().0)?;
    check_credits(&state.operations(), [0, other_queued + 1, 0, 0])?;
    queued.ok_or(Error::Check("accepted job has no executor owner"))
}

fn complete_write(
    state: &mut Engine,
    job: WriteJob<ModelFile>,
    should_fail: bool,
    other_queued: usize,
) -> Result<(PrivateFile<ModelFile>, bool), Error> {
    state.executing(job.id())?;
    check_credits(&state.operations(), [0, other_queued, 1, 0])?;
    let completion = job.execute(|file, bytes| {
        if should_fail {
            Err(io::ErrorKind::StorageFull.into())
        } else {
            file.write(bytes)
        }
    });
    let receipt = completion.receipt();
    require(state.finished(receipt)?, "completion notification accepted")?;
    check_credits(&state.operations(), [0, other_queued, 0, 1])?;
    let (private, outcome, delivered) = state
        .apply(completion)
        .map_err(|rejected| rejected.into_parts().0)?
        .into_parts();
    require(
        outcome.failure().is_some() == should_fail,
        "physical failure observation",
    )?;
    require(!state.finished(receipt)?, "duplicate completion accepted")?;
    check_credits(&state.operations(), [0, other_queued, 0, 0])?;
    Ok((private, delivered))
}

fn publish(state: &mut Engine, key: Key, body_bytes: u64, digest: Digest) -> Result<(), Error> {
    let upload = state.begin_upload(key, body_bytes)?;
    let mut private = PrivateFile::new(ModelFile::new(Vec::new()));
    let buffer = [0; kuna_engine::TRANSFER_BYTES];
    let mut written_bytes = 0;
    loop {
        let count_bytes = (body_bytes - written_bytes).min(buffer.len() as u64) as usize;
        let job = issue_write(state, upload, private, &buffer[..count_bytes], 0)?;
        let (returned, delivered) = complete_write(state, job, false, 0)?;
        require(delivered, "complete write accepted")?;
        private = returned;
        written_bytes += count_bytes as u64;
        if written_bytes == body_bytes {
            break;
        }
    }
    drop(private);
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

/// Runs the fixed cancellation history. Garbage stays charged through slot reuse and late I/O.
pub(super) fn debug_flow(stop_after: DebugStage) -> Result<DebugResult, Error> {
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
    let (private, delivered) = complete_write(&mut state, first, false, 0)?;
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

    let (settled, was_stale_accepted) = complete_write(&mut state, pending, false, 0)?;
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

    state.reaped(garbage)?; // modeled I/O settled and cleanup succeeded
    let job = issue_write(
        &mut state,
        reused,
        PrivateFile::new(ModelFile::new(Vec::new())),
        &[0; 20],
        0,
    )?;
    let (settled, delivered) = complete_write(&mut state, job, false, 0)?;
    require(delivered, "replacement write accepted")?;
    drop(settled);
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
    physical_bytes: u64,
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

/// Counts important operation overlaps in one event prefix. This is not an exhaustive safety proof.
#[derive(Debug, Default, Eq, PartialEq, Serialize)]
pub(super) struct SemanticCoverage {
    cancel_with_pending_io: u32,
    stale_completion_after_reuse: u32,
    failed_publication: u32,
    replacement_with_pinned_reader: u32,
    metadata_exhaustion: u32,
    failed_write_after_partial: u32,
}

/// Semantic signature, operation coverage and progress for one seeded event prefix.
/// Pair this with the source and configuration identities before using it as replay evidence.
#[derive(Debug, Eq, PartialEq, Serialize)]
pub(super) struct RunResult {
    signature: u64,
    events: u32,
    coverage: u16,
    published_count: u32,
    semantic_coverage: SemanticCoverage,

    #[serde(skip)]
    healthy_published_count: u32, // not included in the versioned replay output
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

/// Runs a bounded event prefix starting from two specified complete values. After every event,
/// compares independent value/resource observations with production Engine and Core. This does not check
/// progress under permanently stalled I/O.
pub(super) fn run(seed: u64, event_count: u32) -> Result<RunResult, Error> {
    require(event_count <= EVENT_COUNT_MAX, "event prefix exceeds bound")?;

    let mut state = Engine::new(MODEL_CONFIG, MODEL_ENGINE_LIMITS)?;
    let mut random = Random(seed);
    let mut disk: [Option<Value>; KEY_COUNT] = [None; KEY_COUNT];
    let mut pending: [Option<PendingUpload>; PENDING_UPLOADS_MAX] = [None; PENDING_UPLOADS_MAX];
    let mut private: [Option<PrivateFile<ModelFile>>; PENDING_UPLOADS_MAX] =
        std::array::from_fn(|_| None);
    let mut jobs: [Option<WriteJob<ModelFile>>; PENDING_UPLOADS_MAX] =
        std::array::from_fn(|_| None);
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
                            physical_bytes: 0,
                            phase: Phase::Writing,
                            pending_io: None,
                        });
                        private[transfer_index] =
                            Some(PrivateFile::new(ModelFile::new(Vec::new())));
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
                    let other_queued = jobs.iter().filter(|job| job.is_some()).count();
                    jobs[transfer_index] = Some(issue_write(
                        &mut state,
                        request.upload,
                        private[transfer_index]
                            .take()
                            .ok_or(Error::Check("missing private resource"))?,
                        &[0; WRITE_CHUNK_BYTES_MAX as usize][..count_bytes as usize],
                        other_queued,
                    )?);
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

                            // Apply rename and metadata together here. The separate crash tests
                            // stop between these steps.
                            disk[request.key_index as usize] = Some(request.value);
                            drop(private[transfer_index].take());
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

                            let job = jobs[transfer_index]
                                .take()
                                .ok_or(Error::Check("missing issued job"))?;
                            let other_queued = jobs.iter().filter(|job| job.is_some()).count();
                            let (returned, was_write_accepted) =
                                complete_write(&mut state, job, false, other_queued)?;
                            request.physical_bytes += count_bytes;
                            require(
                                returned.file().get_ref().len() as u64 == request.physical_bytes,
                                "physical prefix length",
                            )?;
                            private[transfer_index] = Some(returned);
                            require(
                                was_write_accepted == (request.phase != Phase::Cancelled),
                                "completion acceptance",
                            )?;
                            if was_write_accepted {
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
                        let job = jobs[transfer_index]
                            .take()
                            .ok_or(Error::Check("missing failed job"))?;
                        let other_queued = jobs.iter().filter(|job| job.is_some()).count();
                        let (returned, delivered) =
                            complete_write(&mut state, job, true, other_queued)?;
                        require(delivered, "failed prefix belongs to active upload")?;
                        private[transfer_index] = Some(returned);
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
                state = Engine::new(MODEL_CONFIG, MODEL_ENGINE_LIMITS)?;
                pending = [None; PENDING_UPLOADS_MAX];
                private = std::array::from_fn(|_| None);
                jobs = std::array::from_fn(|_| None);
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
                    drop(private[transfer_index].take());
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

        for index in 0..PENDING_UPLOADS_MAX {
            if let (Some(request), Some(file)) = (pending[index], &private[index]) {
                require(
                    file.file().get_ref().len() as u64 == request.physical_bytes
                        && file.file().get_ref().iter().all(|&byte| byte == 0),
                    "private file bytes",
                )?;
            }
            require(
                pending[index].is_some() == (private[index].is_some() || jobs[index].is_some())
                    && !(private[index].is_some() && jobs[index].is_some()),
                "private resource owners",
            )?;
        }
        let expected_queued = pending
            .iter()
            .flatten()
            .filter(|request| matches!(request.pending_io, Some(PendingIo::Write { .. })))
            .count();
        require(
            jobs.iter().filter(|job| job.is_some()).count() == expected_queued,
            "issued job owners",
        )?;
        check_credits(&state.operations(), [0, expected_queued, 0, 0])?;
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

// The oracle tracks complete values and owners of pending I/O. It doesn't copy pool allocation,
// generation assignment or Core's eviction choice.
fn check_model(
    state: &Engine,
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
        let mut state = Engine::new(MODEL_CONFIG, MODEL_ENGINE_LIMITS).unwrap();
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
    fn sim_owned_write_rejection_partial_error_and_unapplied_credit_control() {
        let mut state = Engine::new(MODEL_CONFIG, MODEL_ENGINE_LIMITS).unwrap();
        let upload = state.begin_upload(key_for(0), 4).unwrap();
        let private = PrivateFile::new(io::Cursor::new(Vec::new()));
        let job = state.prepare_write(upload, private, b"abcd").unwrap();
        check_credits(&state.operations(), [1, 0, 0, 0]).unwrap();
        let (error, returned) = state
            .submit(job, Submission::Rejected)
            .err()
            .unwrap()
            .into_parts();
        assert_eq!(error, WriteError::Submission);
        check_credits(&state.operations(), [1, 0, 0, 0]).unwrap();
        let private = state.rollback(returned).unwrap();
        assert!(private.file().get_ref().is_empty());
        check_credits(&state.operations(), [0; 4]).unwrap();

        let mut request_buffer = *b"abcd";
        let job = state
            .prepare_write(upload, private, &request_buffer)
            .unwrap();
        request_buffer.fill(b'x');
        let mut queued = None;
        let operation = state
            .submit(job, |job| {
                queued = Some(job);
                Submission::Accepted
            })
            .unwrap();
        check_credits(&state.operations(), [0, 1, 0, 0]).unwrap();
        state.executing(operation).unwrap();
        let mut calls = 0;
        let completion = queued.unwrap().execute(|file, bytes| {
            calls += 1;
            if calls == 1 {
                file.write(&bytes[..3])
            } else {
                Err(io::ErrorKind::StorageFull.into())
            }
        });
        assert_eq!(state.upload(upload).unwrap().written_bytes(), 0);
        assert_eq!(state.inspect(0).reserved_bytes, 52);
        let (error, completion) = state.apply(completion).err().unwrap().into_parts();
        assert_eq!(error, WriteError::State);
        check_credits(&state.operations(), [0, 0, 1, 0]).unwrap();
        let receipt = completion.receipt();
        assert!(state.finished(receipt).unwrap());
        assert!(!state.finished(receipt).unwrap());
        check_credits(&state.operations(), [0, 0, 0, 1]).unwrap();

        // This forged view conserves both totals, but contradicts the completion we still own.
        let mut premature = state.operations();
        premature.available += 1;
        premature.awaiting_application -= 1;
        premature.buffers_available += 1;
        assert!(matches!(
            check_credits(&premature, [0, 0, 0, 1]),
            Err(Error::Check("operation credit owners"))
        ));

        let (private, outcome, delivered) = state.apply(completion).unwrap().into_parts();
        assert!(delivered);
        assert_eq!(outcome.written_bytes(), 3);
        assert_eq!(outcome.failure(), Some(kuna_engine::WriteFailure::DiskFull));
        assert_eq!(private.file().get_ref(), b"abc");
        // Published SHA-256 test vector, independent of the executor's hashing procedure.
        assert_eq!(
            private.digest(),
            [
                0xba, 0x78, 0x16, 0xbf, 0x8f, 0x01, 0xcf, 0xea, 0x41, 0x41, 0x40, 0xde, 0x5d, 0xae,
                0x22, 0x23, 0xb0, 0x03, 0x61, 0xa3, 0x96, 0x17, 0x7a, 0x9c, 0xb4, 0x10, 0xff, 0x61,
                0xf2, 0x00, 0x15, 0xad,
            ]
        );
        assert_eq!(state.upload(upload).unwrap().written_bytes(), 3);
        assert!(!state.finished(receipt).unwrap());
        check_credits(&state.operations(), [0; 4]).unwrap();
        drop(private);
        let garbage = state.cancel_upload(upload).unwrap();
        assert_eq!(state.inspect(0).stored_bytes, 52);
        state.reaped(garbage).unwrap(); // modeled descriptor closure and observed cleanup
        publish(&mut state, key_for(0), 4, digest_for(1)).unwrap();
        assert_eq!(state.inspect(0).stored_bytes, 52);
        check_credits(&state.operations(), [0; 4]).unwrap();
        audit_core_records(&state).unwrap();
    }

    #[test]
    fn sim_cancelled_write_keeps_cleanup_blocked_through_late_result_and_slot_reuse() {
        let mut config = MODEL_CONFIG;
        config.uploads_max = 1;
        let mut state = Engine::new(config, MODEL_ENGINE_LIMITS).unwrap();
        let old = state.begin_upload(key_for(0), 4).unwrap();
        let pending = issue_write(
            &mut state,
            old,
            PrivateFile::new(ModelFile::new(Vec::new())),
            b"body",
            0,
        )
        .unwrap();
        let entry = state.cancel_upload(old).unwrap();
        let replacement = state.begin_upload(key_for(1), 4).unwrap();
        assert_eq!(old.slot(), replacement.slot());
        assert_ne!(old.generation(), replacement.generation());
        assert!(!state.can_cleanup(entry));
        assert_eq!(state.reaped(entry), Err(Failure::Busy));
        let (returned, delivered) = complete_write(&mut state, pending, false, 0).unwrap();
        assert!(!delivered);
        assert_eq!(state.upload(replacement).unwrap().written_bytes(), 0);
        assert_eq!(state.inspect(0).stored_bytes, 52);
        drop(returned);
        state.reaped(entry).unwrap();
        let next = issue_write(
            &mut state,
            replacement,
            PrivateFile::new(ModelFile::new(Vec::new())),
            b"next",
            0,
        )
        .unwrap();
        let (returned, delivered) = complete_write(&mut state, next, false, 0).unwrap();
        assert!(delivered);
        drop(returned);
        state.seal(replacement, digest_for(2)).unwrap();
        state.start_publish(replacement).unwrap();
        state.published(replacement).unwrap();
        assert_eq!(state.inspect(0).reserved_bytes, 0);
        assert_eq!(state.inspect(0).stored_bytes, 52);
        check_credits(&state.operations(), [0; 4]).unwrap();
    }

    #[test]
    fn sim_private_write_credit_and_buffer_exhaustion_return_resources() {
        for (limits, expected) in [
            (
                Limits {
                    operations_max: 1,
                    buffers_max: 1,
                },
                WriteError::OperationsFull,
            ),
            (
                Limits {
                    operations_max: 2,
                    buffers_max: 1,
                },
                WriteError::BuffersFull,
            ),
        ] {
            let mut state = Engine::new(MODEL_CONFIG, limits).unwrap();
            let first = state.begin_upload(key_for(0), 1).unwrap();
            let second = state.begin_upload(key_for(1), 1).unwrap();
            let job = state
                .prepare_write(first, PrivateFile::new(11_u32), b"a")
                .unwrap();
            let (error, returned) = state
                .prepare_write(second, PrivateFile::new(22_u32), b"b")
                .err()
                .unwrap()
                .into_parts();
            assert_eq!(error, expected);
            assert_eq!(*returned.file(), 22);
            assert_eq!(state.upload(second).unwrap().written_bytes(), 0);
            assert_eq!(state.operations().preparing, 1);
            assert_eq!(state.operations().buffers_available, 0);
            let first = state.rollback(job).unwrap();
            assert_eq!(*first.file(), 11);
            let job = state.prepare_write(second, returned, b"b").unwrap();
            let returned = state.rollback(job).unwrap();
            assert_eq!(*returned.file(), 22);
            assert_eq!(state.operations().available, limits.operations_max);
            assert_eq!(state.operations().buffers_available, 1);
        }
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

        // Keep the expected version 3 coverage independent of the operation list under test.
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
            let mut state = Engine::new(
                Config {
                    disk_bytes_max: 2 * charge_bytes + 24,
                    entries_max: 4,
                    uploads_max: 2,
                    readers_max: 1,
                },
                MODEL_ENGINE_LIMITS,
            )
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
            let mut state = Engine::new(Config::standard(4096), MODEL_ENGINE_LIMITS).unwrap();
            let mut disk_value = 1;
            publish(&mut state, key_for(0), 32, digest_for(1)).unwrap();
            let upload = state.begin_upload(key_for(0), 32).unwrap();
            if crash_stage >= CrashStage::BodyWritten {
                let job = issue_write(
                    &mut state,
                    upload,
                    PrivateFile::new(ModelFile::new(Vec::new())),
                    &[0; 32],
                    0,
                )
                .unwrap();
                let (returned, delivered) = complete_write(&mut state, job, false, 0).unwrap();
                assert!(delivered);
                drop(returned);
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

            state = Engine::new(Config::standard(4096), MODEL_ENGINE_LIMITS).unwrap();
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
