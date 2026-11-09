//! Seeded scheduling, modeled execution and independent expectations for one bounded history.
//!
//! Selection keeps scheduler policy and its unconditional RNG draws together. History applies the
//! selected operation through production Engine jobs. Model retains expected values and owners
//! separately from those jobs, then checks them after every event. Conditional RNG draws stay in
//! selected operation branches. Publication execution, notification and application are separate
//! choices, as are read-close preparation, execution, notification and application in version 6.
//! Every explored prefix also has a bounded fair settlement tail.
//!
//! Semantic version digests do not claim body-integrity coverage. Fixed read histories use literal
//! bytes and published digest vectors instead.

use kuna_core::{
    Digest, EntryId, Failure, Key, ReaderId, RequestId, UploadId, inspection::CoreSnapshot,
};
use kuna_engine::{
    AppliedWrite, CloseCompletion, CloseJob, Closing, Engine, LifecycleCompletion, LifecycleJob,
    OpenResult, OperationError, OperationId, PinnedRead, PrivateFile, WriteJob,
    inspection::{EngineSnapshot, NamespaceOwner, OperationKind, OperationPhase},
};

use super::{
    EVENT_COUNT_MAX, EXPECTED_ENVELOPE_BYTES, Error, MODEL_CONFIG, ModelFile, PENDING_UPLOADS_MAX,
    RunResult, SEEDED_ENGINE_LIMITS, SemanticCoverage,
    operations::{
        audit_core_records, check_credits_with_lifecycles, cleanup_outcome,
        complete_write_with_lifecycles, issue_write_with_lifecycles, key_for, setup, submit_job,
    },
    reproduction, require,
};

const KEY_COUNT: usize = 8;
const PINNED_READS_MAX: usize = MODEL_CONFIG.readers_max;

// These workload settings and the RNG draw order define scheduler version 6.
const INITIAL_VALUE_COUNT: usize = 2;
const INITIAL_BODY_BYTES: u64 = 32;
const HOT_KEY_COUNT: usize = 2;
const WORKLOAD_WINDOW_EVENTS: u32 = 512;
const FAULT_WINDOW_EVENTS: u32 = 128;
const WRITE_CHUNK_BYTES_MAX: u64 = 17;
const UPLOAD_BODY_BYTES_MAX: u64 = 64;

// No arrivals, restart or failing I/O are allowed in the settlement tail. Each scheduled attempt
// consumes an event, including unsuccessful attempts, so a stuck obligation exhausts the budget.
const SETTLEMENT_EVENT_ALLOWANCE: u32 = {
    let write_chunks_max = UPLOAD_BODY_BYTES_MAX.div_ceil(WRITE_CHUNK_BYTES_MAX) as u32;
    // Issue and return each chunk.
    let write_events_max = 2 * write_chunks_max;
    // Seal, prepare, execute, notify and apply.
    let publication_events = 5;
    let cleanup_events = 1;
    let upload_events_max = write_events_max + publication_events + cleanup_events;

    // Each reader needs prepare, execute, notify and apply. A sweep visits each upload and
    // reader once. With returning successful I/O, at least one obligation advances per sweep:
    // a full pool has issued work to return, and a held close always advances without a new credit.
    // Count every unsuccessful pressure/fence retry too, using the full sweep width as the bound.
    let close_readers = 4 * PINNED_READS_MAX as u32;
    let drain_uploads = PENDING_UPLOADS_MAX as u32 * upload_events_max;
    let settle_sweeps =
        (PENDING_UPLOADS_MAX + PINNED_READS_MAX) as u32 * (drain_uploads + close_readers);
    // Allow an admission attempt and a victim scan for each entry, plus the successful retry.
    let admit_fresh_upload = 2 * (MODEL_CONFIG.entries_max as u32 + 1);
    let publish_fresh_upload = upload_events_max;
    let read_and_close_fresh_value = 5;

    settle_sweeps + admit_fresh_upload + publish_fresh_upload + read_and_close_fresh_value
};

const READ_RELEASE_INTERVAL_EVENTS: u32 = 16;
// Keep notified closes long enough for multi-event replacement, without blocking every credit.
// The recovery tail uses event position zero so this prefix-only spacing cannot delay settlement.
const CLOSE_APPLICATION_INTERVAL_EVENTS: u32 = 4;
const RESTART_INTERVAL_EVENTS: u32 = 127;
const EVICTION_SCAN_MAX: usize = 3;
const SIGNATURE_OFFSET_BASIS: u64 = 0xcbf29ce484222325;
const SIGNATURE_PRIME: u64 = 0x100000001b3;

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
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
enum PublicationStage {
    Queued,
    Executed { succeeded: bool },
    Notified { succeeded: bool },
}

impl PublicationStage {
    fn phase(self) -> OperationPhase {
        match self {
            Self::Queued => OperationPhase::Queued,
            Self::Executed { .. } => OperationPhase::Executing,
            Self::Notified { .. } => OperationPhase::AwaitingApplication,
        }
    }
}

#[derive(Clone, Copy)]
enum PendingIo {
    Write {
        operation: OperationId,
        count_bytes: u64,
    },
    Publish {
        operation: OperationId,
        stage: PublicationStage,
    },
}

#[derive(Clone, Copy)]
struct PendingUpload {
    upload: UploadId,
    entry: EntryId,
    key_index: u8,
    value: Value,
    written_bytes: u64,
    physical_bytes: u64,
    is_private_closed: bool,
    phase: Phase,
    pending_io: Option<PendingIo>,
}

// This order fixes both scheduler choices and coverage bits. Renaming an operation must not
// change the RNG draw count or the histories selected by scheduler version 6.
#[derive(Clone, Copy)]
enum Operation {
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

    fn coverage_bit(self) -> u32 {
        1 << self as u8
    }
}

#[derive(Clone, Copy)]
enum CloseIntent {
    Waiting,
    Prepared(OperationId),
    Executed(OperationId),
    Notified(OperationId),
}

impl CloseIntent {
    fn operation(self) -> Option<(OperationId, OperationPhase)> {
        match self {
            Self::Waiting => None,
            Self::Prepared(id) => Some((id, OperationPhase::Preparing)),
            Self::Executed(id) => Some((id, OperationPhase::Executing)),
            Self::Notified(id) => Some((id, OperationPhase::AwaitingApplication)),
        }
    }
}

#[derive(Clone, Copy)]
struct PinnedValue {
    reader: ReaderId,
    request: RequestId,
    entry: EntryId,
    key_index: u8,
    value: Value,
    close: Option<CloseIntent>,
    was_pressure_rejected: bool,
}

// Indices select fixture records, not Core pool slots. Operation-specific random inputs are not
// sampled here: an ineligible upload or a different operation must not consume those draws.
struct Selection {
    event_index: u32,
    key_index: usize,
    upload_index: usize,
    read_index: usize,
    operation: Operation,
    is_healthy_window: bool,
}

impl Selection {
    fn choose(random: &mut Random, event_index: u32) -> Self {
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

// These are actual owned resources, kept apart from Model's expected upload/pin records. The
// after-event check must still detect missing or extra owners instead of trusting this grouping.
#[derive(Default)]
struct UploadExecution {
    private: Option<PrivateFile<ModelFile>>,
    write: Option<WriteJob<ModelFile>>,
    publication: Option<LifecycleJob<ModelFile>>,
    completion: Option<LifecycleCompletion<ModelFile>>,
}

#[derive(Default)]
struct ReadExecution {
    read: Option<PinnedRead<ModelFile>>,
    close: Option<CloseJob<ModelFile>>,
    completion: Option<CloseCompletion>,
}

struct Execution {
    state: Engine,
    namespace: [Option<Value>; KEY_COUNT],
    uploads: [UploadExecution; PENDING_UPLOADS_MAX],
    reads: [ReadExecution; PINNED_READS_MAX],
}

impl Execution {
    fn new() -> Result<Self, Error> {
        Ok(Self {
            state: Engine::new(MODEL_CONFIG, SEEDED_ENGINE_LIMITS)?,
            namespace: [None; KEY_COUNT],
            uploads: std::array::from_fn(|_| UploadExecution::default()),
            reads: std::array::from_fn(|_| ReadExecution::default()),
        })
    }

    // The modeled namespace consumes executor-supplied facts, not the oracle's intended value.
    // Semantic digests encode a version here. They do not verify an artifact body's SHA-256.
    fn publish(&mut self, value: kuna_core::Value) -> Result<(), Error> {
        let key_index = (0..KEY_COUNT)
            .find(|&index| value.key() == key_for(index as u8))
            .ok_or(Error::Check("physical publication key"))?;
        let digest = value.digest();
        let mut version_bytes = [0; 8];
        version_bytes.copy_from_slice(&digest[..8]);
        let physical = Value {
            version: u64::from_le_bytes(version_bytes),
            body_bytes: value.body_bytes(),
        };
        require(value_digest(physical) == digest, "physical semantic digest")?;
        self.namespace[key_index] = Some(physical);
        Ok(())
    }
}

// Expected values, progress and pins come from the history, not Engine's counters or eviction
// choices. Physical jobs must not become the source of their own expected owner records.
struct Model {
    disk: [Option<Value>; KEY_COUNT],
    live: [Option<Value>; KEY_COUNT],
    pending: [Option<PendingUpload>; PENDING_UPLOADS_MAX],
    pinned: [Option<PinnedValue>; PINNED_READS_MAX],
}

impl Model {
    fn empty() -> Self {
        Self {
            disk: [None; KEY_COUNT],
            live: [None; KEY_COUNT],
            pending: [None; PENDING_UPLOADS_MAX],
            pinned: [None; PINNED_READS_MAX],
        }
    }

    fn check(&self, state: &Engine, signature: &mut u64) -> Result<(), Error> {
        let mut reserved_bytes = 0;
        let mut stored_bytes = 0;

        require(
            state.uploads().count()
                == self
                    .pending
                    .iter()
                    .flatten()
                    .filter(|request| request.phase != Phase::Cancelled)
                    .count(),
            "upload/model bijection",
        )?;
        for private in self.pending.iter().flatten() {
            let entry = state
                .entry(private.entry)
                .ok_or(Error::Check("missing owned entry"))?;
            let expected_state = if private.phase == Phase::Cancelled {
                kuna_core::EntryState::Garbage
            } else {
                kuna_core::EntryState::Private
            };
            require(
                entry.state() == expected_state
                    && entry.value().key() == key_for(private.key_index)
                    && entry.value().body_bytes() == private.value.body_bytes,
                "owned entry identity",
            )?;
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
                let expected_phase = match private.phase {
                    Phase::Writing => kuna_core::UploadState::Receiving,
                    Phase::Sealed => kuna_core::UploadState::Ready,
                    Phase::Publishing => kuna_core::UploadState::Publishing,
                    Phase::Cancelled => unreachable!("cancelled requests have no upload"),
                };
                require(
                    upload.entry() == private.entry
                        && upload.written_bytes() == private.written_bytes
                        && upload.state() == expected_phase,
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

        self.check_pins(&state.inspect(0))?;

        for (index, expected) in self.live.iter().enumerate() {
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

        for (index, reader) in self.pinned.iter().enumerate() {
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

            let is_still_linked = self.live[pin.key_index as usize]
                .is_some_and(|value| value.version == pin.value.version);
            let is_already_counted = self.pinned[..index]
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

    fn check_pins(&self, capture: &CoreSnapshot) -> Result<(), Error> {
        require(
            !capture.transfers_truncated && capture.next_slot.is_none(),
            "incomplete pin observation",
        )?;
        require(
            capture.readers.iter().flatten().count() == self.pinned.iter().flatten().count(),
            "reader/model bijection",
        )?;
        for pin in self.pinned.iter().flatten() {
            let reader = capture
                .readers
                .iter()
                .flatten()
                .find(|reader| reader.request_id == pin.request)
                .ok_or(Error::Check("missing pinned reader"))?;
            require(
                reader.active && reader.entry == pin.entry,
                "pinned read identity",
            )?;
            let entry =
                capture.entries[pin.entry.slot()].ok_or(Error::Check("missing pinned entry"))?;
            let linked = self.live[pin.key_index as usize] == Some(pin.value);
            let expected_state = if linked {
                kuna_core::EntryState::Live
            } else {
                kuna_core::EntryState::Retired
            };
            let expected_pins = self
                .pinned
                .iter()
                .flatten()
                .filter(|other| other.entry == pin.entry)
                .count();
            require(
                entry.generation == pin.entry.generation()
                    && entry.body_bytes == pin.value.body_bytes
                    && entry.state == expected_state
                    && entry.reader_count as usize == expected_pins,
                "pinned entry ownership",
            )?;
        }
        Ok(())
    }

    fn queued_writes(&self) -> usize {
        self.pending
            .iter()
            .flatten()
            .filter(|request| matches!(request.pending_io, Some(PendingIo::Write { .. })))
            .count()
    }

    fn publication_phases(&self) -> [usize; 4] {
        let mut phases = [0; 4];
        for request in self.pending.iter().flatten() {
            if let Some(PendingIo::Publish { stage, .. }) = request.pending_io {
                let index = match stage {
                    PublicationStage::Queued => 1,
                    PublicationStage::Executed { .. } => 2,
                    PublicationStage::Notified { .. } => 3,
                };
                phases[index] += 1;
            }
        }
        phases
    }

    fn lifecycle_phases(&self) -> [usize; 4] {
        let mut phases = self.publication_phases();
        for pin in self.pinned.iter().flatten() {
            if let Some((_, phase)) = pin.close.and_then(CloseIntent::operation) {
                phases[match phase {
                    OperationPhase::Preparing => 0,
                    OperationPhase::Queued => 1,
                    OperationPhase::Executing => 2,
                    OperationPhase::AwaitingApplication => 3,
                }] += 1;
            }
        }
        phases
    }

    fn has_credit(&self) -> bool {
        self.queued_writes() + self.lifecycle_phases().iter().sum::<usize>()
            < SEEDED_ENGINE_LIMITS.operations_max
    }

    fn is_fenced(&self, key_index: usize) -> bool {
        self.pending.iter().flatten().any(|request| {
            request.key_index as usize == key_index
                && matches!(request.pending_io, Some(PendingIo::Publish { .. }))
        })
    }

    fn check_credits(&self, capture: &EngineSnapshot) -> Result<(), Error> {
        // Intent and the scheduler's actions supply expectations, never execution inventory or
        // inspection counts. Physical completion still owns an Executing credit until notified.
        check_credits_with_lifecycles(
            capture,
            [0, self.queued_writes(), 0, 0],
            self.lifecycle_phases(),
            SEEDED_ENGINE_LIMITS,
        )?;
        require(
            capture.retired == 0 && capture.pressure_admission.is_none(),
            "unexpected credit owner",
        )?;
        Ok(())
    }

    fn check_namespace(&self, capture: &EngineSnapshot) -> Result<(), Error> {
        let mut expected = 0;
        for request in self.pending.iter().flatten() {
            if let Some(PendingIo::Publish { operation, .. }) = request.pending_io {
                expected += 1;
                require(
                    capture
                        .namespace_owners
                        .contains(&Some(NamespaceOwner::Publication(operation))),
                    "publication namespace owners",
                )?;
            }
        }
        require(
            capture.namespace_owners.iter().flatten().count() == expected,
            "publication namespace owners",
        )
    }

    fn check_operations(&self, capture: &EngineSnapshot) -> Result<(), Error> {
        self.check_credits(capture)?;
        self.check_namespace(capture)?;
        let mut count = 0;
        for request in self.pending.iter().flatten() {
            let Some(io) = request.pending_io else {
                continue;
            };
            count += 1;
            let (id, phase, kind, offset, bytes) = match io {
                PendingIo::Write { operation, count_bytes } => (
                    operation,
                    OperationPhase::Queued,
                    None,
                    request.written_bytes,
                    count_bytes as usize,
                ),
                PendingIo::Publish { operation, stage } => {
                    (operation, stage.phase(), Some(OperationKind::Publish), 0, 0)
                }
            };
            let view = capture
                .operations
                .iter()
                .flatten()
                .find(|view| view.operation == id)
                .ok_or(Error::Check("missing operation identity"))?;
            require(
                view.entry == request.entry
                    && view.upload == Some(request.upload)
                    && view.phase == phase
                    && view.kind == kind
                    && view.offset_bytes == offset
                    && view.count_bytes == bytes,
                "pending operation identity",
            )?;
        }
        for pin in self.pinned.iter().flatten() {
            let Some((operation, phase)) = pin.close.and_then(CloseIntent::operation) else {
                continue;
            };
            count += 1;
            let view = capture
                .operations
                .iter()
                .flatten()
                .find(|view| view.operation == operation)
                .ok_or(Error::Check("missing close operation"))?;
            require(
                view.entry == pin.entry
                    && view.reader == Some(pin.reader)
                    && view.upload.is_none()
                    && view.request.is_none()
                    && view.kind == Some(OperationKind::Close)
                    && view.phase == phase
                    && view.offset_bytes == 0
                    && view.count_bytes == 0,
                "close operation identity",
            )?;
        }
        require(
            capture.operations.iter().flatten().count() == count,
            "extra operation identity",
        )
    }
}

struct History {
    execution: Execution,
    model: Model,
    result: RunResult,
    #[cfg(test)]
    suppress_cleanup: bool,
    #[cfg(test)]
    suppressed_cleanup_attempts: u32,
    #[cfg(test)]
    suppress_close_application: bool,
    #[cfg(test)]
    suppressed_close_attempts: u32,
}

impl History {
    fn new(seed: u64, event_count: u32) -> Result<Self, Error> {
        let mut execution = Execution::new()?;
        let mut model = Model::empty();
        for (index, slot) in model.disk.iter_mut().enumerate().take(INITIAL_VALUE_COUNT) {
            let value = Value {
                version: index as u64 + 1,
                body_bytes: INITIAL_BODY_BYTES,
            };
            *slot = Some(value);
            execution.state.recover_value(
                key_for(index as u8),
                value.body_bytes,
                value_digest(value),
            )?;
        }
        model.live = model.disk;
        execution.namespace = model.disk;
        Ok(Self {
            execution,
            model,
            result: RunResult {
                signature: SIGNATURE_OFFSET_BASIS ^ seed,
                events: event_count,
                coverage: 0,
                published_count: 0,
                healthy_published_count: 0,
                settlement_events: 0,
                semantic_coverage: SemanticCoverage::default(),
            },
            #[cfg(test)]
            suppress_cleanup: false,
            #[cfg(test)]
            suppressed_cleanup_attempts: 0,
            #[cfg(test)]
            suppress_close_application: false,
            #[cfg(test)]
            suppressed_close_attempts: 0,
        })
    }

    fn advance(&mut self, random: &mut Random, event_index: u32) -> Result<(), Error> {
        let selection = Selection::choose(random, event_index);
        let result = self.step(&selection, random).and_then(|()| self.check());
        if let Err(error) = &result {
            eprintln!("simulation event {event_index}: {error}");
        }
        result
    }

    // Coverage records exercised branches, not just successful physical work. In particular, a
    // fenced publication attempt is covered while rejected read-open work is not.
    fn step(&mut self, selection: &Selection, random: &mut Random) -> Result<(), Error> {
        let held_key = self.model.pending.iter().flatten().find_map(|request| {
            matches!(
                request.pending_io,
                Some(PendingIo::Publish {
                    stage: PublicationStage::Executed { .. } | PublicationStage::Notified { .. },
                    ..
                })
            )
            .then_some(request.key_index)
        });
        let closing_key = self.model.pinned.iter().flatten().find_map(|pin| {
            pin.close
                .and_then(CloseIntent::operation)
                .map(|_| pin.key_index)
        });
        let had_spare_credit = self.model.has_credit();
        let selected_key = match selection.operation {
            Operation::BeginUpload | Operation::BeginRead => Some(selection.key_index as u8),
            Operation::IssueWrite
            | Operation::CompleteIo
            | Operation::NotifyPublication
            | Operation::ApplyPublication
            | Operation::SealUpload
            | Operation::StartPublication
            | Operation::ReapGarbage => {
                self.model.pending[selection.upload_index].map(|request| request.key_index)
            }
            _ => None,
        };
        let was_exercised = match selection.operation {
            Operation::BeginUpload => self.begin_upload(selection, random)?,
            Operation::IssueWrite => self.issue_write(selection.upload_index)?,
            Operation::CompleteIo => self.complete_io(selection)?,
            Operation::NotifyPublication => self.notify_publication(selection.upload_index)?,
            Operation::ApplyPublication => self.apply_publication(selection)?,
            Operation::FailIo => self.fail_io(selection.upload_index)?,
            Operation::SealUpload => self.seal_upload(selection.upload_index)?,
            Operation::StartPublication => self.start_publication(selection.upload_index)?,
            Operation::CancelUpload => self.cancel_upload(selection.upload_index)?,
            Operation::BeginRead => self.begin_read(selection)?,
            Operation::EndRead => self.end_read(selection)?,
            Operation::ExecuteClose => self.execute_close(selection.read_index)?,
            Operation::NotifyClose => self.notify_close(selection.read_index)?,
            Operation::ApplyClose => self.apply_close(selection)?,
            Operation::Evict => self.evict()?,
            Operation::Restart => self.restart(selection.event_index)?,
            Operation::ReapGarbage => self.reap_garbage(
                selection.upload_index,
                selection.is_healthy_window || random.below(2) == 1,
            )?,
            Operation::Inspect => {
                let before = self.execution.state.inspect(0);
                let capture = self.execution.state.inspect(random.below(16));
                require(
                    before.event_position == capture.event_position,
                    "inspection advances event",
                )?;
                true
            }
        };
        if was_exercised {
            if had_spare_credit
                && closing_key
                    .zip(selected_key)
                    .is_some_and(|(held, selected)| held != selected)
            {
                self.result
                    .semantic_coverage
                    .unrelated_work_while_close_held += 1;
            }
            self.result.coverage |= selection.operation.coverage_bit();
            if held_key
                .zip(selected_key)
                .is_some_and(|(held, selected)| held != selected)
            {
                self.result
                    .semantic_coverage
                    .unrelated_work_while_result_held += 1;
            }
        }
        Ok(())
    }

    fn begin_upload(&mut self, selection: &Selection, random: &mut Random) -> Result<bool, Error> {
        let index = selection.upload_index;
        if self.model.pending[index].is_some() || !self.model.has_credit() {
            return Ok(false);
        }
        let value = Value {
            version: u64::from(selection.event_index) + INITIAL_VALUE_COUNT as u64 + 1,
            body_bytes: 1 + random.below(UPLOAD_BODY_BYTES_MAX) as u64,
        };
        let admitted = self
            .execution
            .state
            .begin_upload(key_for(selection.key_index as u8), value.body_bytes);
        if self.model.is_fenced(selection.key_index) {
            require(
                admitted == Err(Failure::Busy),
                "admission crossed publication fence",
            )?;
            self.result.semantic_coverage.fenced_admission += 1;
            return Ok(false);
        }
        match admitted {
            Ok(upload) => {
                self.model.pending[index] = Some(PendingUpload {
                    upload,
                    entry: self
                        .execution
                        .state
                        .upload(upload)
                        .ok_or(Error::Check("admitted upload absent"))?
                        .entry(),
                    key_index: selection.key_index as u8,
                    value,
                    written_bytes: 0,
                    physical_bytes: 0,
                    is_private_closed: false,
                    phase: Phase::Writing,
                    pending_io: None,
                });
                self.execution.uploads[index].private =
                    Some(setup(&mut self.execution.state, upload)?);
                Ok(true)
            }
            Err(Failure::MetadataFull) => {
                self.result.semantic_coverage.metadata_exhaustion += 1;
                Ok(false)
            }
            Err(Failure::Busy | Failure::Capacity | Failure::UploadsFull) => Ok(false),
            Err(failure) => Err(failure.into()),
        }
    }

    fn issue_write(&mut self, index: usize) -> Result<bool, Error> {
        let Some(mut request) = self.model.pending[index] else {
            return Ok(false);
        };
        if request.phase != Phase::Writing
            || request.pending_io.is_some()
            || request.written_bytes >= request.value.body_bytes
            || !self.model.has_credit()
        {
            return Ok(false);
        }
        let remaining_bytes = request.value.body_bytes - request.written_bytes;
        let count_bytes = WRITE_CHUNK_BYTES_MAX.min(remaining_bytes);
        let other_queued = self.model.queued_writes();
        let lifecycles = self.model.lifecycle_phases();
        let private = self.execution.uploads[index]
            .private
            .take()
            .ok_or(Error::Check("missing private resource"))?;
        let job = issue_write_with_lifecycles(
            &mut self.execution.state,
            request.upload,
            private,
            &[0; WRITE_CHUNK_BYTES_MAX as usize][..count_bytes as usize],
            other_queued,
            lifecycles,
            SEEDED_ENGINE_LIMITS,
        )?;
        request.pending_io = Some(PendingIo::Write { operation: job.id(), count_bytes });
        self.execution.uploads[index].write = Some(job);
        self.model.pending[index] = Some(request);
        Ok(true)
    }

    fn complete_io(&mut self, selection: &Selection) -> Result<bool, Error> {
        let index = selection.upload_index;
        let Some(request) = self.model.pending[index] else {
            return Ok(false);
        };
        match request.pending_io {
            Some(PendingIo::Publish { stage: PublicationStage::Queued, .. }) => {
                self.execute_publication(index, true)?;
            }
            Some(PendingIo::Write { count_bytes, .. }) => {
                self.complete_write(index, request, count_bytes)?
            }
            _ => return Ok(false),
        }
        Ok(true)
    }

    fn execute_publication(&mut self, index: usize, succeeded: bool) -> Result<(), Error> {
        let mut request = self.model.pending[index].ok_or(Error::Check("publication intent"))?;
        let Some(PendingIo::Publish {
            operation,
            stage: PublicationStage::Queued,
        }) = request.pending_io
        else {
            return Err(Error::Check("publication execution stage"));
        };
        let job = self.execution.uploads[index]
            .publication
            .take()
            .ok_or(Error::Check("missing publication job"))?;
        self.execution.state.executing(job.id())?;
        let mut physical_result = Ok(());
        let mut physical_entry = None;
        let mut physical_bytes = None;
        let completion = job
            .publish(|file, entry, value| {
                physical_entry = Some(entry);
                physical_bytes = Some(file.get_ref().len() as u64);
                if succeeded {
                    physical_result = self.execution.publish(value);
                }
                succeeded
            })
            .close_publication_file();
        require(
            physical_entry == Some(request.entry),
            "publication physical entry",
        )?;
        require(
            physical_bytes == Some(request.physical_bytes),
            "publication physical file",
        )?;
        physical_result?;
        if succeeded {
            self.model.disk[request.key_index as usize] = Some(request.value);
        }
        request.is_private_closed = true;
        request.pending_io = Some(PendingIo::Publish {
            operation,
            stage: PublicationStage::Executed { succeeded },
        });
        self.execution.uploads[index].completion = Some(completion);
        self.model.pending[index] = Some(request);
        self.result.semantic_coverage.publication_executed += 1;
        Ok(())
    }

    fn notify_publication(&mut self, index: usize) -> Result<bool, Error> {
        let Some(mut request) = self.model.pending[index] else {
            return Ok(false);
        };
        let Some(PendingIo::Publish {
            operation,
            stage: PublicationStage::Executed { succeeded },
        }) = request.pending_io
        else {
            return Ok(false);
        };
        let receipt = self.execution.uploads[index]
            .completion
            .as_ref()
            .ok_or(Error::Check("missing publication result"))?
            .receipt();
        require(
            self.execution.state.finished(receipt)?,
            "publication notification",
        )?;
        require(
            !self.execution.state.finished(receipt)?,
            "duplicate publication notification",
        )?;
        request.pending_io = Some(PendingIo::Publish {
            operation,
            stage: PublicationStage::Notified { succeeded },
        });
        self.model.pending[index] = Some(request);
        self.result.semantic_coverage.publication_notified += 1;
        Ok(true)
    }

    fn apply_publication(&mut self, selection: &Selection) -> Result<bool, Error> {
        let index = selection.upload_index;
        let Some(mut request) = self.model.pending[index] else {
            return Ok(false);
        };
        let Some(PendingIo::Publish {
            stage: PublicationStage::Notified { succeeded },
            ..
        }) = request.pending_io
        else {
            return Ok(false);
        };
        let completion = self.execution.uploads[index]
            .completion
            .take()
            .ok_or(Error::Check("missing notified publication"))?;
        let receipt = completion.receipt();
        let applied = self
            .execution
            .state
            .apply_lifecycle(completion)
            .map_err(|rejected| rejected.into_parts().0)?;
        require(
            applied.succeeded == succeeded && applied.delivered,
            "publication outcome",
        )?;
        require(applied.private.is_none(), "publication descriptor closure")?;
        require(
            !self.execution.state.finished(receipt)?,
            "obsolete publication notification",
        )?;
        if succeeded {
            if self
                .model
                .pinned
                .iter()
                .flatten()
                .any(|pin| pin.key_index == request.key_index)
            {
                self.result.semantic_coverage.replacement_with_pinned_reader += 1;
            }
            if self.model.pending.iter().flatten().any(|other| {
                other.key_index != request.key_index
                    && matches!(
                        other.pending_io,
                        Some(PendingIo::Publish {
                            stage: PublicationStage::Executed { .. }
                                | PublicationStage::Notified { .. },
                            ..
                        })
                    )
            }) {
                self.result
                    .semantic_coverage
                    .publication_applied_while_other_held += 1;
            }
            if self.model.pinned.iter().flatten().any(|pin| {
                pin.key_index == request.key_index
                    && pin.close.and_then(CloseIntent::operation).is_some()
            }) {
                self.result.semantic_coverage.replacement_while_closing += 1;
            }
            self.model.live[request.key_index as usize] = Some(request.value);
            self.model.pending[index] = None;
            self.result.published_count += 1;
            if selection.is_healthy_window {
                self.result.healthy_published_count += 1;
            }
        } else {
            request.phase = Phase::Cancelled;
            request.pending_io = None;
            self.model.pending[index] = Some(request);
        }
        Ok(true)
    }

    fn complete_write(
        &mut self,
        index: usize,
        mut request: PendingUpload,
        count_bytes: u64,
    ) -> Result<(), Error> {
        if request.phase == Phase::Cancelled
            && self
                .execution
                .state
                .uploads()
                .any(|upload| upload.id().slot() == request.upload.slot())
            && self.execution.state.upload(request.upload).is_none()
        {
            self.result.semantic_coverage.stale_completion_after_reuse += 1;
        }
        let job = self.execution.uploads[index]
            .write
            .take()
            .ok_or(Error::Check("missing issued job"))?;
        let other_queued = self.model.queued_writes() - 1;
        let lifecycles = self.model.lifecycle_phases();
        let AppliedWrite {
            private: returned,
            delivered: was_write_accepted,
            ..
        } = complete_write_with_lifecycles(
            &mut self.execution.state,
            job,
            false,
            other_queued,
            lifecycles,
            SEEDED_ENGINE_LIMITS,
        )?;
        request.physical_bytes += count_bytes;
        require(
            returned.file().get_ref().len() as u64 == request.physical_bytes,
            "physical prefix length",
        )?;
        self.execution.uploads[index].private = Some(returned);
        require(
            was_write_accepted == (request.phase != Phase::Cancelled),
            "completion acceptance",
        )?;
        if was_write_accepted {
            request.written_bytes += count_bytes;
        }
        request.pending_io = None;
        self.model.pending[index] = Some(request);
        Ok(())
    }

    fn fail_io(&mut self, index: usize) -> Result<bool, Error> {
        let Some(mut request) = self.model.pending[index] else {
            return Ok(false);
        };
        if request.phase == Phase::Cancelled || request.pending_io.is_none() {
            return Ok(false);
        }
        if request.phase == Phase::Publishing {
            if !matches!(
                request.pending_io,
                Some(PendingIo::Publish { stage: PublicationStage::Queued, .. })
            ) {
                return Ok(false);
            }
            self.result.semantic_coverage.failed_publication += 1;
            self.execute_publication(index, false)?;
            return Ok(true);
        } else {
            if request.phase == Phase::Writing && request.written_bytes > 0 {
                self.result.semantic_coverage.failed_write_after_partial += 1;
            }
            let job = self.execution.uploads[index]
                .write
                .take()
                .ok_or(Error::Check("missing failed job"))?;
            let other_queued = self.model.queued_writes() - 1;
            let lifecycles = self.model.lifecycle_phases();
            let AppliedWrite { private: returned, delivered, .. } = complete_write_with_lifecycles(
                &mut self.execution.state,
                job,
                true,
                other_queued,
                lifecycles,
                SEEDED_ENGINE_LIMITS,
            )?;
            require(delivered, "failed prefix belongs to active upload")?;
            self.execution.uploads[index].private = Some(returned);
            self.execution.state.cancel_upload(request.upload)?;
        }
        request.phase = Phase::Cancelled;
        request.pending_io = None;
        self.model.pending[index] = Some(request);
        Ok(true)
    }

    fn seal_upload(&mut self, index: usize) -> Result<bool, Error> {
        let Some(request) = &mut self.model.pending[index] else {
            return Ok(false);
        };
        if request.phase != Phase::Writing
            || request.pending_io.is_some()
            || request.written_bytes != request.value.body_bytes
        {
            return Ok(false);
        }
        self.execution
            .state
            .seal(request.upload, value_digest(request.value))?;
        request.phase = Phase::Sealed;
        Ok(true)
    }

    fn start_publication(&mut self, index: usize) -> Result<bool, Error> {
        let Some(request) = &mut self.model.pending[index] else {
            return Ok(false);
        };
        if request.phase != Phase::Sealed {
            return Ok(false);
        }
        let file = self.execution.uploads[index]
            .private
            .take()
            .ok_or(Error::Check("publication needs file"))?;
        match self
            .execution
            .state
            .prepare_publication(request.upload, file)
        {
            Ok(job) => {
                let operation = job.id();
                self.execution.uploads[index].publication =
                    Some(submit_job(&mut self.execution.state, job)?);
                request.phase = Phase::Publishing;
                request.pending_io = Some(PendingIo::Publish {
                    operation,
                    stage: PublicationStage::Queued,
                });
            }
            Err(rejected) => {
                let (error, file) = rejected.into_parts();
                self.execution.uploads[index].private = file;
                if !matches!(
                    error,
                    OperationError::Core(Failure::Busy) | OperationError::OperationsFull
                ) {
                    return Err(error.into());
                }
            }
        }
        Ok(true)
    }

    fn cancel_upload(&mut self, index: usize) -> Result<bool, Error> {
        let Some(request) = &mut self.model.pending[index] else {
            return Ok(false);
        };
        if request.phase == Phase::Publishing {
            require(
                self.execution.state.cancel_upload(request.upload) == Err(Failure::State),
                "cancel publishing succeeded",
            )?;
            return Ok(false);
        }
        if request.phase == Phase::Cancelled {
            return Ok(false);
        }
        if request.pending_io.is_some() {
            self.result.semantic_coverage.cancel_with_pending_io += 1;
        }
        self.execution.state.cancel_upload(request.upload)?;
        request.phase = Phase::Cancelled;
        Ok(true)
    }

    fn begin_read(&mut self, selection: &Selection) -> Result<bool, Error> {
        let index = selection.read_index;
        if self.model.pinned[index].is_some() {
            return Ok(false);
        }
        let prepared = self
            .execution
            .state
            .prepare_read::<ModelFile>(key_for(selection.key_index as u8));
        if self.model.is_fenced(selection.key_index) {
            require(
                prepared.err() == Some(OperationError::Core(Failure::Busy)),
                "read crossed publication fence",
            )?;
            self.result.semantic_coverage.fenced_read += 1;
            return Ok(false);
        }
        let job = match prepared {
            Ok(job) => job,
            Err(OperationError::OperationsFull) => return Ok(false),
            Err(error) => return Err(error.into()),
        };
        require(
            self.model.live[selection.key_index].is_some() == job.is_some(),
            "read visibility",
        )?;
        let Some(job) = job else { return Ok(true) };
        let job = submit_job(&mut self.execution.state, job)?;
        self.execution.state.executing(job.id())?;
        let physical = self.execution.namespace[selection.key_index]
            .ok_or(Error::Check("open missing physical value"))?;
        let mut matches_metadata = false;
        let completion = job.open(|value| {
            matches_metadata = value.digest() == value_digest(physical)
                && value.body_bytes() == physical.body_bytes;
            // This descriptor carries a semantic version, not a verified artifact body.
            OpenResult::Opened(ModelFile::new(physical.version.to_le_bytes().to_vec()))
        });
        require(
            matches_metadata,
            "opened physical value mismatches metadata",
        )?;
        self.execution.state.finished(completion.receipt())?;
        let read = self
            .execution
            .state
            .apply_read(completion, &mut [])
            .map_err(|rejected| rejected.into_parts().0)?
            .read
            .ok_or(Error::Check("open lost read owner"))?;
        let reader = read.reader();
        self.execution.reads[index].read = Some(read);
        self.model.pinned[index] = Some(PinnedValue {
            reader,
            request: self
                .execution
                .state
                .reader(reader)
                .ok_or(Error::Check("missing admitted reader"))?
                .request_id(),
            entry: self
                .execution
                .state
                .reader(reader)
                .ok_or(Error::Check("missing reader"))?
                .entry(),
            key_index: selection.key_index as u8,
            value: self.model.live[selection.key_index]
                .ok_or(Error::Check("read missing model value"))?,
            close: None,
            was_pressure_rejected: false,
        });
        Ok(true)
    }

    fn end_read(&mut self, selection: &Selection) -> Result<bool, Error> {
        let index = selection.read_index;
        let Some(mut pin) = self.model.pinned[index] else {
            return Ok(false);
        };
        if pin.close.is_none() {
            if self.model.has_credit()
                && !selection
                    .event_index
                    .is_multiple_of(READ_RELEASE_INTERVAL_EVENTS)
            {
                return Ok(false);
            }
            pin.close = Some(CloseIntent::Waiting);
            self.model.pinned[index] = Some(pin);
        }
        if !matches!(pin.close, Some(CloseIntent::Waiting)) {
            return Ok(false);
        }
        let read = self.execution.reads[index]
            .read
            .take()
            .ok_or(Error::Check("missing read owner"))?;
        require(read.reader() == pin.reader, "read identity owner")?;
        let had_credit = self.model.has_credit();
        match self.execution.state.prepare_close(Closing::Read(read)) {
            Ok(job) => {
                require(had_credit, "close claimed unavailable credit")?;
                pin.close = Some(CloseIntent::Prepared(job.id()));
                self.execution.reads[index].close = Some(job);
                self.model.pinned[index] = Some(pin);
                self.result.semantic_coverage.close_prepared += 1;
                if pin.was_pressure_rejected {
                    self.result.semantic_coverage.close_after_pressure += 1;
                }
                Ok(true)
            }
            Err(rejected) => {
                let (error, owner) = rejected.into_parts();
                let Closing::Read(read) = owner else {
                    return Err(Error::Check("close rejection changed owner kind"));
                };
                self.execution.reads[index].read = Some(read);
                require(
                    !had_credit && error == OperationError::OperationsFull,
                    "close pressure rejection",
                )?;
                pin.was_pressure_rejected = true;
                self.model.pinned[index] = Some(pin);
                self.result.semantic_coverage.close_credit_pressure += 1;
                Ok(false)
            }
        }
    }

    fn execute_close(&mut self, index: usize) -> Result<bool, Error> {
        let Some(mut pin) = self.model.pinned[index] else {
            return Ok(false);
        };
        let Some(CloseIntent::Prepared(operation)) = pin.close else {
            return Ok(false);
        };
        let job = self.execution.reads[index]
            .close
            .take()
            .ok_or(Error::Check("missing close job"))?;
        require(job.id() == operation, "close job owner")?;
        let job = submit_job(&mut self.execution.state, job)?;
        self.execution.state.executing(job.id())?;
        self.execution.reads[index].completion = Some(job.close());
        pin.close = Some(CloseIntent::Executed(operation));
        self.model.pinned[index] = Some(pin);
        self.result.semantic_coverage.close_executed += 1;
        Ok(true)
    }

    fn notify_close(&mut self, index: usize) -> Result<bool, Error> {
        let Some(mut pin) = self.model.pinned[index] else {
            return Ok(false);
        };
        let Some(CloseIntent::Executed(operation)) = pin.close else {
            return Ok(false);
        };
        let receipt = self.execution.reads[index]
            .completion
            .as_ref()
            .ok_or(Error::Check("missing close result"))?
            .receipt();
        require(
            self.execution.state.finished(receipt)?,
            "close notification",
        )?;
        require(
            !self.execution.state.finished(receipt)?,
            "duplicate close notification",
        )?;
        pin.close = Some(CloseIntent::Notified(operation));
        self.model.pinned[index] = Some(pin);
        self.result.semantic_coverage.close_notified += 1;
        Ok(true)
    }

    fn apply_close(&mut self, selection: &Selection) -> Result<bool, Error> {
        let index = selection.read_index;
        if !selection
            .event_index
            .is_multiple_of(CLOSE_APPLICATION_INTERVAL_EVENTS)
        {
            return Ok(false);
        }
        if !self.model.pinned[index]
            .is_some_and(|pin| matches!(pin.close, Some(CloseIntent::Notified(_))))
        {
            return Ok(false);
        }
        #[cfg(test)]
        if self.suppress_close_application {
            self.suppressed_close_attempts += 1;
            return Ok(false);
        }
        let completion = self.execution.reads[index]
            .completion
            .take()
            .ok_or(Error::Check("missing notified close"))?;
        let receipt = completion.receipt();
        self.execution
            .state
            .apply_close(completion)
            .map_err(|rejected| rejected.into_parts().0)?;
        require(
            !self.execution.state.finished(receipt)?,
            "obsolete close notification",
        )?;
        self.model.pinned[index] = None;
        Ok(true)
    }

    fn evict(&mut self) -> Result<bool, Error> {
        let job = match self.execution.state.prepare_eviction(EVICTION_SCAN_MAX) {
            Ok(job) => job,
            Err(OperationError::Core(Failure::Busy) | OperationError::OperationsFull) => None,
            Err(error) => return Err(error.into()),
        };
        let Some(job) = job else {
            return Ok(false);
        };
        let job = submit_job(&mut self.execution.state, job)?;
        self.execution.state.executing(job.id())?;
        let mut selected = None;
        let completion = job.evict(|value| {
            selected = Some(value.key());
            if let Key::Object(key) = value.key() {
                self.execution.namespace[(key.bytes()[0] - b'0') as usize] = None;
            }
            true
        });

        let Some(Key::Object(key)) = selected else {
            return Err(Error::Check("unexpected probe eviction"));
        };
        let index = (key.bytes()[0] - b'0') as usize;
        require(
            !self.model.is_fenced(index),
            "eviction crossed publication fence",
        )?;
        let value = self.model.live[index].ok_or(Error::Check("evicted missing value"))?;
        for pin in self.model.pinned.iter().flatten() {
            require(pin.value.version != value.version, "evicted pinned version")?;
        }
        self.model.disk[index] = None;
        self.model.live[index] = None;

        self.execution.state.finished(completion.receipt())?;
        self.execution
            .state
            .apply_eviction(completion)
            .map_err(|rejected| rejected.into_parts().0)?;
        Ok(true)
    }

    fn restart(&mut self, event_index: u32) -> Result<bool, Error> {
        if !event_index.is_multiple_of(RESTART_INTERVAL_EVENTS) {
            return Ok(false);
        }
        let namespace = self.execution.namespace;
        self.execution = Execution::new()?;
        self.execution.namespace = namespace;
        self.model.live = self.model.disk;
        self.model.pending = [None; PENDING_UPLOADS_MAX];
        self.model.pinned = [None; PINNED_READS_MAX];
        for (index, stored) in self.model.disk.iter().enumerate() {
            if let Some(value) = stored {
                self.execution.state.recover_value(
                    key_for(index as u8),
                    value.body_bytes,
                    value_digest(*value),
                )?;
            }
        }
        Ok(true)
    }

    fn reap_garbage(&mut self, index: usize, succeeds: bool) -> Result<bool, Error> {
        let Some(mut request) = self.model.pending[index] else {
            return Ok(false);
        };
        if request.phase != Phase::Cancelled
            || request.pending_io.is_some()
            || !self.model.has_credit()
        {
            return Ok(false);
        }
        #[cfg(test)]
        if self.suppress_cleanup {
            self.suppressed_cleanup_attempts += 1;
            return Ok(false);
        }
        drop(self.execution.uploads[index].private.take());
        request.is_private_closed = true;
        cleanup_outcome(&mut self.execution.state, request.entry, succeeds)?;
        if succeeds {
            self.model.pending[index] = None;
        } else {
            self.model.pending[index] = Some(request);
            self.result.semantic_coverage.failed_cleanup += 1;
        }
        Ok(true)
    }

    fn settlement_event(&mut self, selection: &Selection, events: &mut u32) -> Result<(), Error> {
        require(
            *events < SETTLEMENT_EVENT_ALLOWANCE,
            "settlement event allowance exhausted",
        )?;
        *events += 1;
        self.step(selection, &mut Random(0))?;
        self.check()
    }

    fn settle_pending(&mut self, events: &mut u32) -> Result<(), Error> {
        // Round-robin over semantic obligations, not Engine's inspection or job inventory. Every
        // outstanding request gets a turn before another receives one. No arrival or restart can
        // erase a stuck obligation, and each attempted turn consumes the finite allowance.
        while self.model.pending.iter().any(Option::is_some)
            || self.model.pinned.iter().any(Option::is_some)
        {
            for index in 0..PENDING_UPLOADS_MAX {
                let Some(request) = self.model.pending[index] else {
                    continue;
                };
                let operation = match request.pending_io {
                    Some(PendingIo::Write { .. }) => Operation::CompleteIo,
                    Some(PendingIo::Publish { stage: PublicationStage::Queued, .. }) => {
                        Operation::CompleteIo
                    }
                    Some(PendingIo::Publish {
                        stage: PublicationStage::Executed { .. }, ..
                    }) => Operation::NotifyPublication,
                    Some(PendingIo::Publish {
                        stage: PublicationStage::Notified { .. }, ..
                    }) => Operation::ApplyPublication,
                    None => match request.phase {
                        Phase::Writing if request.written_bytes < request.value.body_bytes => {
                            Operation::IssueWrite
                        }
                        Phase::Writing => Operation::SealUpload,
                        Phase::Sealed => Operation::StartPublication,
                        Phase::Cancelled => Operation::ReapGarbage,
                        Phase::Publishing => {
                            return Err(Error::Check("publication missing intent"));
                        }
                    },
                };
                self.settlement_event(
                    &Selection {
                        event_index: self.result.events,
                        key_index: request.key_index as usize,
                        upload_index: index,
                        read_index: 0,
                        operation,
                        is_healthy_window: true,
                    },
                    events,
                )?;
            }
            for index in 0..PINNED_READS_MAX {
                let Some(pin) = self.model.pinned[index] else {
                    continue;
                };
                let operation = match pin.close {
                    None | Some(CloseIntent::Waiting) => Operation::EndRead,
                    Some(CloseIntent::Prepared(_)) => Operation::ExecuteClose,
                    Some(CloseIntent::Executed(_)) => Operation::NotifyClose,
                    Some(CloseIntent::Notified(_)) => Operation::ApplyClose,
                };
                self.settlement_event(
                    &Selection {
                        event_index: 0,
                        key_index: pin.key_index as usize,
                        upload_index: 0,
                        read_index: index,
                        operation,
                        is_healthy_window: true,
                    },
                    events,
                )?;
            }
        }
        Ok(())
    }

    fn check_settled(&mut self) -> Result<(), Error> {
        self.check()?;
        require(
            self.model.pending.iter().all(Option::is_none)
                && self.model.pinned.iter().all(Option::is_none),
            "temporary model obligations",
        )?;
        require(
            self.execution.state.uploads().count() == 0
                && self.execution.state.readers().count() == 0
                && self.execution.state.entries().all(|entry| {
                    matches!(
                        entry.state(),
                        kuna_core::EntryState::Free | kuna_core::EntryState::Live
                    )
                }),
            "temporary storage obligations",
        )?;
        require(
            self.model.live == self.model.disk,
            "settled namespace visibility",
        )
    }

    fn settle(&mut self) -> Result<u32, Error> {
        let mut events = 0;
        let mut selection = Selection {
            event_index: self.result.events,
            key_index: KEY_COUNT - 1,
            upload_index: 0,
            read_index: 0,
            operation: Operation::EndRead,
            is_healthy_window: true,
        };
        self.settle_pending(&mut events)?;
        self.check_settled()?;

        // Full metadata or byte pressure is legitimate after settlement. Supply bounded, successful
        // eviction until a fresh admission fits. This is progress evidence, not an eviction policy.
        selection.operation = Operation::BeginUpload;
        while self.model.pending[0].is_none() {
            self.settlement_event(&selection, &mut events)?;
            if self.model.pending[0].is_none() {
                self.settlement_event(
                    &Selection { operation: Operation::Evict, ..selection },
                    &mut events,
                )?;
            }
        }
        self.settle_pending(&mut events)?;
        self.check_settled()?;
        self.settlement_event(
            &Selection {
                operation: Operation::BeginRead,
                ..selection
            },
            &mut events,
        )?;
        require(
            self.model.pinned[0].is_some(),
            "fresh published value unreadable",
        )?;
        self.settle_pending(&mut events)?;
        self.check_settled()?;
        Ok(events)
    }

    fn check(&mut self) -> Result<(), Error> {
        require(
            self.execution.namespace == self.model.disk,
            "physical namespace values",
        )?;
        for (pin, resources) in self.model.pinned.iter().zip(&self.execution.reads) {
            let expected = match pin {
                None => [false; 3],
                Some(pin) => match pin.close {
                    None | Some(CloseIntent::Waiting) => [true, false, false],
                    Some(CloseIntent::Prepared(_)) => [false, true, false],
                    Some(CloseIntent::Executed(_) | CloseIntent::Notified(_)) => {
                        [false, false, true]
                    }
                },
            };
            require(
                [
                    resources.read.is_some(),
                    resources.close.is_some(),
                    resources.completion.is_some(),
                ] == expected,
                "read resource owners",
            )?;
            if let (Some(pin), Some(read)) = (pin, &resources.read) {
                require(
                    read.reader() == pin.reader
                        && read
                            .file()
                            .is_some_and(|file| file.get_ref() == &pin.value.version.to_le_bytes()),
                    "pinned descriptor value",
                )?;
            }
        }
        for (request, resources) in self.model.pending.iter().zip(&self.execution.uploads) {
            let expected = match request {
                None => [false; 4],
                Some(request) => match request.pending_io {
                    None => [!request.is_private_closed, false, false, false],
                    Some(PendingIo::Write { .. }) => [false, true, false, false],
                    Some(PendingIo::Publish { stage: PublicationStage::Queued, .. }) => {
                        [false, false, true, false]
                    }
                    Some(PendingIo::Publish { .. }) => [false, false, false, true],
                },
            };
            require(
                [
                    resources.private.is_some(),
                    resources.write.is_some(),
                    resources.publication.is_some(),
                    resources.completion.is_some(),
                ] == expected,
                "private resource owners",
            )?;
            if let (Some(request), Some(file)) = (request, &resources.private) {
                require(
                    file.file().get_ref().len() as u64 == request.physical_bytes
                        && file.file().get_ref().iter().all(|&byte| byte == 0),
                    "private file bytes",
                )?;
            }
        }
        self.model
            .check_operations(&self.execution.state.operations())?;
        audit_core_records(&self.execution.state)?;
        self.model
            .check(&self.execution.state, &mut self.result.signature)
    }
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

/// Runs a bounded event prefix from two specified complete values, checking independent value and
/// resource observations against production Engine and Core after each event. Flushes a
/// reproduction record to stderr before execution, including in tests. Requires a bounded fair
/// settlement tail and fresh admission/read after the prefix. Prefix signature and coverage exclude
/// that tail. Does not establish progress under permanently stalled or unknown I/O.
pub(crate) fn run(seed: u64, event_count: u32) -> Result<RunResult, Error> {
    require(event_count <= EVENT_COUNT_MAX, "event prefix exceeds bound")?;
    reproduction::before(seed, event_count, || run_events(seed, event_count))
        .map_err(Error::Reproduction)?
}

fn run_events(seed: u64, event_count: u32) -> Result<RunResult, Error> {
    let mut history = History::new(seed, event_count)?;
    let mut random = Random(seed);
    for event_index in 0..event_count {
        history.advance(&mut random, event_index)?;
    }
    // Prefix signatures and exploration coverage exclude the fair tail. Report its work separately,
    // so a successful recovery cannot masquerade as random fault-window or overlap coverage.
    let prefix = history.result.clone();
    let settlement_events = history.settle()?;
    Ok(RunResult { settlement_events, ..prefix })
}

#[cfg(test)]
#[allow(
    clippy::unwrap_used,
    reason = "Test setup and assertions fail by panicking"
)]
mod tests {
    use super::*;
    use crate::simulation::operations::{open_model_read, publish};

    #[test]
    fn sim_oracle_rejects_wrong_values_and_unowned_pins() {
        let mut state = Engine::new(MODEL_CONFIG, super::super::MODEL_ENGINE_LIMITS).unwrap();
        let expected = Value { version: 1, body_bytes: 3 };
        let wrong = Value { version: 2, body_bytes: 3 };
        let mut model = Model::empty();
        model.live[0] = Some(expected);
        let mut signature = 0;

        publish(&mut state, key_for(0), 3, value_digest(wrong)).unwrap();
        assert!(matches!(
            model.check(&state, &mut signature),
            Err(Error::Check("lookup value"))
        ));

        publish(&mut state, key_for(0), 3, value_digest(expected)).unwrap();
        let reader = open_model_read(&mut state, key_for(0)).unwrap().unwrap();
        assert!(matches!(
            model.check(&state, &mut signature),
            Err(Error::Check("reader/model bijection"))
        ));
        state.close_read(reader).unwrap();
        model.check(&state, &mut signature).unwrap();
    }

    #[test]
    fn sim_resource_checks_reject_missing_and_unmodeled_owners() {
        let mut history = History::new(0, 0).unwrap();
        history.check().unwrap();
        history.execution.uploads[0].private = Some(PrivateFile::new(ModelFile::new(Vec::new())));
        assert!(matches!(
            history.check(),
            Err(Error::Check("private resource owners"))
        ));
        drop(history.execution.uploads[0].private.take());

        let upload = Selection {
            event_index: 0,
            key_index: 2,
            upload_index: 0,
            read_index: 0,
            operation: Operation::BeginUpload,
            is_healthy_window: false,
        };
        assert!(history.begin_upload(&upload, &mut Random(0)).unwrap());
        history.check().unwrap();
        let private = history.execution.uploads[0].private.take();
        assert!(matches!(
            history.check(),
            Err(Error::Check("private resource owners"))
        ));
        history.execution.uploads[0].private = private;
        history.check().unwrap();

        let read = Selection {
            key_index: 0,
            operation: Operation::BeginRead,
            ..upload
        };
        assert!(history.begin_read(&read).unwrap());
        history.check().unwrap();
        let file = history.execution.reads[0].read.take();
        assert!(matches!(
            history.check(),
            Err(Error::Check("read resource owners"))
        ));
        history.execution.reads[0].read = file;
        history.check().unwrap();
    }

    fn publication_history() -> History {
        let mut history = History::new(0, 0).unwrap();
        for index in 0..2 {
            let selection = Selection {
                event_index: index as u32,
                key_index: index + 2,
                upload_index: index,
                read_index: 0,
                operation: Operation::BeginUpload,
                is_healthy_window: false,
            };
            // Equal bodies let a resource swap conserve both owner totals and private bytes.
            assert!(history.begin_upload(&selection, &mut Random(0)).unwrap());
            history.check().unwrap();
            while history.issue_write(index).unwrap() {
                history.check().unwrap();
                assert!(history.complete_io(&selection).unwrap());
                history.check().unwrap();
            }
            assert!(history.seal_upload(index).unwrap());
            history.check().unwrap();
        }
        assert!(history.start_publication(0).unwrap());
        history.check().unwrap();
        history
    }

    #[test]
    fn sim_publication_observes_executor_values_and_rejects_swapped_jobs() {
        let mut execution = Execution::new().unwrap();
        let mut digest = [0; 32];
        digest[0] = 42;
        execution
            .state
            .recover_value(key_for(3), 7, digest)
            .unwrap();
        let value = execution
            .state
            .entry(execution.state.lookup(key_for(3)).unwrap())
            .unwrap()
            .value();
        execution.publish(value).unwrap();
        assert_eq!(
            execution.namespace[3],
            Some(Value { version: 42, body_bytes: 7 })
        );
        assert!(
            execution
                .namespace
                .iter()
                .enumerate()
                .all(|(key, value)| key == 3 || value.is_none())
        );

        let mut history = publication_history();
        assert!(history.start_publication(1).unwrap());
        history.check().unwrap();
        history.execution.uploads.swap(0, 1);
        // Equal-length files cannot identify this mistake. The callback's actual entry must match
        // the independently retained intent, even when both jobs are otherwise legal.
        assert!(matches!(
            history.execute_publication(0, true),
            Err(Error::Check("publication physical entry"))
        ));
    }

    #[test]
    fn sim_publication_resource_checks_reject_missing_and_extra_owners() {
        let mut history = publication_history();
        let publication = history.execution.uploads[0].publication.take();
        assert!(matches!(
            history.check(),
            Err(Error::Check("private resource owners"))
        ));
        history.execution.uploads[0].publication = publication;
        history.check().unwrap();

        let intent = history.model.pending[0].take();
        assert!(matches!(
            history.check(),
            Err(Error::Check("private resource owners"))
        ));
        history.model.pending[0] = intent;
        history.check().unwrap();
    }

    #[test]
    fn sim_publication_resource_checks_reject_idle_intent_and_balanced_swaps() {
        let mut history = publication_history();
        let intent = history.model.pending[0].unwrap();
        history.model.pending[0] = Some(PendingUpload {
            phase: Phase::Sealed,
            pending_io: None,
            ..intent
        });
        // A queued publication cannot supply its own expectation when intent is an idle file.
        assert!(matches!(
            history.check(),
            Err(Error::Check("private resource owners"))
        ));
        history.model.pending[0] = Some(intent);
        history.check().unwrap();

        history.execution.uploads.swap(0, 1);
        // Totals and bytes match, but the publication belongs to the idle record.
        assert!(matches!(
            history.check(),
            Err(Error::Check("private resource owners"))
        ));
        history.execution.uploads.swap(0, 1);
        history.check().unwrap();
    }

    #[test]
    fn sim_publication_resource_checks_reject_a_private_file_in_place_of_a_job() {
        let mut history = publication_history();
        let publication = history.execution.uploads[0].publication.take();
        let physical_bytes = history.model.pending[0].unwrap().physical_bytes as usize;
        history.execution.uploads[0].private =
            Some(PrivateFile::new(ModelFile::new(vec![0; physical_bytes])));
        assert!(matches!(
            history.check(),
            Err(Error::Check("private resource owners"))
        ));
        drop(history.execution.uploads[0].private.take());
        history.execution.uploads[0].publication = publication;
        history.check().unwrap();
    }

    #[test]
    fn sim_publication_credit_checks_derive_owners_from_pending_intent() {
        let mut history = publication_history();
        let capture = history.execution.state.operations();
        history.model.check_credits(&capture).unwrap();

        // Both forged views conserve the credit total. Publication owns no transfer buffer.
        let mut released = capture;
        released.available += 1;
        released.queued -= 1;
        assert!(matches!(
            history.model.check_credits(&released),
            Err(Error::Check("operation credit owners"))
        ));
        let mut extra = capture;
        extra.available -= 1;
        extra.queued += 1;
        assert!(matches!(
            history.model.check_credits(&extra),
            Err(Error::Check("operation credit owners"))
        ));
        let mut buffered = capture;
        buffered.buffers_available -= 1;
        assert!(matches!(
            history.model.check_credits(&buffered),
            Err(Error::Check("transfer buffer owners"))
        ));

        // The real queued credit is also extra when independent intent expects an idle file.
        let intent = history.model.pending[0].unwrap();
        history.model.pending[0] = Some(PendingUpload {
            phase: Phase::Sealed,
            pending_io: None,
            ..intent
        });
        assert!(matches!(
            history.model.check_credits(&capture),
            Err(Error::Check("operation credit owners"))
        ));
        history.model.check_credits(&released).unwrap();
        history.model.pending[0] = Some(intent);
        history.check().unwrap();
    }

    #[test]
    fn sim_scheduler_keeps_conditional_draws_in_the_selected_operation() {
        let mut random = Random(7);
        let mut expected = Random(7);
        let _ = Selection::choose(&mut random, 0);
        for _ in 0..5 {
            expected.next();
        }
        assert_eq!(random.0, expected.0);

        let mut history = History::new(7, 0).unwrap();
        let upload = Selection {
            event_index: 0,
            key_index: 2,
            upload_index: 0,
            read_index: 0,
            operation: Operation::BeginUpload,
            is_healthy_window: false,
        };
        history.step(&upload, &mut random).unwrap();
        expected.next();
        assert_eq!(random.0, expected.0);
        history.step(&upload, &mut random).unwrap();
        assert_eq!(random.0, expected.0);

        let inspection = Selection { operation: Operation::Inspect, ..upload };
        history.step(&inspection, &mut random).unwrap();
        expected.next();
        assert_eq!(random.0, expected.0);
        history.check().unwrap();
    }

    #[test]
    fn sim_generated_results_reject_early_fences_and_credits() {
        let mut reached = [0; 2];
        let mut rejected = [0; 2];
        for seed in 0..32 {
            reproduction::before(seed, 1000, || -> Result<(), Error> {
                let mut history = History::new(seed, 1000)?;
                let mut random = Random(seed);
                for event in 0..1000 {
                    history.advance(&mut random, event)?;
                    for request in history.model.pending.iter().flatten() {
                        let Some(PendingIo::Publish { operation, stage }) = request.pending_io
                        else {
                            continue;
                        };
                        let phase = match stage {
                            PublicationStage::Queued => continue,
                            PublicationStage::Executed { .. } => 0,
                            PublicationStage::Notified { .. } => 1,
                        };
                        reached[phase] += 1;
                        let capture = history.execution.state.operations();
                        let mut unfenced = capture;
                        let owner = unfenced
                            .namespace_owners
                            .iter_mut()
                            .find(|owner| **owner == Some(NamespaceOwner::Publication(operation)))
                            .expect("baseline independently checked the expected owner");
                        *owner = None;
                        assert!(
                            matches!(
                                history.model.check_namespace(&unfenced),
                                Err(Error::Check("publication namespace owners"))
                            ),
                            "seed {seed}, event {event}"
                        );
                        // Same total, wrong lifetime. A publication result does not return a buffer.
                        let mut released = capture;
                        released.available += 1;
                        if phase == 0 {
                            released.executing -= 1;
                        } else {
                            released.awaiting_application -= 1;
                        }
                        assert!(
                            matches!(
                                history.model.check_credits(&released),
                                Err(Error::Check("operation credit owners"))
                            ),
                            "seed {seed}, event {event}"
                        );
                        rejected[phase] += 1;
                    }
                }
                history.settle()?;
                Ok(())
            })
            .unwrap()
            .unwrap();
        }
        assert!(
            reached.iter().all(|&count| count > 0),
            "unexercised control: {reached:?}"
        );
        assert_eq!(
            reached, rejected,
            "exercised mistake accepted by the oracle"
        );
        eprintln!("generated publication controls: reached={reached:?}, rejected={rejected:?}");
    }

    #[test]
    fn sim_generated_close_observers_reject_early_release_and_wrong_incarnations() {
        // Rows are prepared, physically closed, and notified. Columns are early pin, early credit,
        // wrong owner, stale incarnation and spurious buffer. Counts exclude the recovery tail.
        let mut reached = [[0; 5]; 3];
        let mut rejected = [[0; 5]; 3];
        for seed in 0..32 {
            reproduction::before(seed, 1000, || -> Result<(), Error> {
                let mut history = History::new(seed, 1000)?;
                let mut random = Random(seed);
                let mut earlier_readers = Vec::new();
                for event in 0..1000 {
                    history.advance(&mut random, event)?;
                    for pin in history.model.pinned.iter().flatten() {
                        let Some((operation, phase)) = pin.close.and_then(CloseIntent::operation)
                        else {
                            continue;
                        };
                        let stage = match phase {
                            OperationPhase::Preparing => 0,
                            OperationPhase::Executing => 1,
                            OperationPhase::AwaitingApplication => 2,
                            OperationPhase::Queued => unreachable!(),
                        };
                        let core = history.execution.state.inspect(0);
                        let capture = history.execution.state.operations();
                        let mut released_pin = core;
                        let reader = released_pin
                            .readers
                            .iter_mut()
                            .find(|reader| {
                                reader.is_some_and(|reader| reader.request_id == pin.request)
                            })
                            .unwrap();
                        *reader = None;
                        reached[stage][0] += 1;
                        assert!(
                            history.model.check_pins(&released_pin).is_err(),
                            "seed {seed}, event {event}, phase {phase:?}: early pin release accepted"
                        );
                        rejected[stage][0] += 1;

                        let mut released_credit = capture;
                        released_credit.available += 1;
                        match phase {
                            OperationPhase::Preparing => released_credit.preparing -= 1,
                            OperationPhase::Executing => released_credit.executing -= 1,
                            OperationPhase::AwaitingApplication => {
                                released_credit.awaiting_application -= 1
                            }
                            OperationPhase::Queued => unreachable!(),
                        }
                        reached[stage][1] += 1;
                        assert!(
                            matches!(
                                history.model.check_credits(&released_credit),
                                Err(Error::Check("operation credit owners"))
                            ),
                            "seed {seed}, event {event}, phase {phase:?}: early credit release accepted"
                        );
                        rejected[stage][1] += 1;

                        let mut wrong_owner = capture;
                        let view = wrong_owner
                            .operations
                            .iter_mut()
                            .flatten()
                            .find(|view| view.operation == operation)
                            .unwrap();
                        view.reader = None;
                        reached[stage][2] += 1;
                        assert!(
                            matches!(
                                history.model.check_operations(&wrong_owner),
                                Err(Error::Check("close operation identity"))
                            ),
                            "seed {seed}, event {event}, phase {phase:?}: wrong close owner accepted"
                        );
                        rejected[stage][2] += 1;

                        if let Some(&stale) = earlier_readers
                            .iter()
                            .find(|&&reader| history.execution.state.reader(reader).is_none())
                        {
                            let mut wrong_incarnation = capture;
                            let view = wrong_incarnation
                                .operations
                                .iter_mut()
                                .flatten()
                                .find(|view| view.operation == operation)
                                .unwrap();
                            view.reader = Some(stale);
                            reached[stage][3] += 1;
                            assert!(
                                matches!(
                                    history.model.check_operations(&wrong_incarnation),
                                    Err(Error::Check("close operation identity"))
                                ),
                                "seed {seed}, event {event}, phase {phase:?}: stale close incarnation accepted"
                            );
                            rejected[stage][3] += 1;
                        }
                        let mut buffered = capture;
                        if buffered.buffers_available > 0 {
                            buffered.buffers_available -= 1;
                            reached[stage][4] += 1;
                            assert!(
                                matches!(
                                    history.model.check_credits(&buffered),
                                    Err(Error::Check("transfer buffer owners"))
                                ),
                                "seed {seed}, event {event}, phase {phase:?}: spurious close buffer accepted"
                            );
                            rejected[stage][4] += 1;
                        }
                    }
                    for pin in history.model.pinned.iter().flatten() {
                        if !earlier_readers.contains(&pin.reader) {
                            earlier_readers.push(pin.reader);
                        }
                    }
                }
                history.settle()?;
                Ok(())
            })
            .unwrap()
            .unwrap();
        }
        assert!(
            reached.iter().flatten().all(|&count| count > 0),
            "unexercised close control: {reached:?}"
        );
        assert_eq!(
            reached, rejected,
            "exercised close mistake accepted by oracle"
        );
        eprintln!("generated close controls: reached={reached:?}, rejected={rejected:?}");
    }

    #[test]
    fn sim_generated_credit_pressure_retains_idle_owner_for_interleaved_recovery() {
        let mut reached = 0;
        for seed in 0..32 {
            reproduction::before(seed, 1000, || -> Result<(), Error> {
                let mut history = History::new(seed, 1000)?;
                let mut random = Random(seed);
                for event in 0..1000 {
                    history.advance(&mut random, event)?;
                    if history.result.semantic_coverage.close_credit_pressure > 0 {
                        reached += 1;
                        assert!(
                            history
                                .model
                                .pinned
                                .iter()
                                .flatten()
                                .any(|pin| pin.was_pressure_rejected
                                    && matches!(pin.close, Some(CloseIntent::Waiting)))
                        );
                        assert!(!history.model.has_credit());
                        assert!(history.model.pending.iter().any(Option::is_some));
                        let closed_after_pressure =
                            history.result.semantic_coverage.close_after_pressure;
                        history.settle()?;
                        assert!(
                            history.result.semantic_coverage.close_after_pressure
                                > closed_after_pressure
                        );
                        history.check_settled()?;
                        break;
                    }
                }
                Ok(())
            })
            .unwrap()
            .unwrap();
        }
        assert!(reached > 0, "unexercised close pressure recovery");
        eprintln!("generated close pressure recovery: reached={reached}, settled={reached}");
    }

    #[test]
    fn sim_generated_settlement_rejects_missing_close_application() {
        let mut reached = 0;
        let mut rejected = 0;
        let event_count = WORKLOAD_WINDOW_EVENTS + FAULT_WINDOW_EVENTS;
        for seed in 0..32 {
            reproduction::before(seed, event_count, || -> Result<(), Error> {
                let mut history = History::new(seed, event_count)?;
                let mut random = Random(seed);
                for event in 0..event_count {
                    history.advance(&mut random, event)?;
                }
                if history.model.pinned.iter().any(Option::is_some) {
                    reached += 1;
                    history.suppress_close_application = true;
                    assert!(
                        matches!(
                            history.settle(),
                            Err(Error::Check("settlement event allowance exhausted"))
                        ),
                        "seed {seed}"
                    );
                    assert!(
                        history.suppressed_close_attempts > 0,
                        "unexercised close suppression"
                    );
                    assert!(history.execution.state.readers().count() > 0);
                    assert!(history.execution.state.operations().awaiting_application > 0);
                    history.check()?;
                    rejected += 1;
                    history.suppress_close_application = false;
                }
                history.settle()?;
                Ok(())
            })
            .unwrap()
            .unwrap();
        }
        assert!(reached > 0, "unexercised close settlement control");
        assert_eq!(reached, rejected, "exercised missing closure accepted");
        eprintln!("generated close settlement control: reached={reached}, rejected={rejected}");
    }

    #[test]
    fn sim_generated_settlement_rejects_suppressed_cleanup_after_credits_return() {
        let mut reached = 0;
        let mut rejected = 0;
        // Observe the existing fault-window boundary, not a hand-authored cancellation schedule.
        let event_count = WORKLOAD_WINDOW_EVENTS + FAULT_WINDOW_EVENTS;
        for seed in 0..32 {
            reproduction::before(seed, event_count, || -> Result<(), Error> {
                let mut history = History::new(seed, event_count)?;
                let mut random = Random(seed);
                for event in 0..event_count {
                    history.advance(&mut random, event)?;
                }
                if history.model.pending.iter().flatten().any(|request| {
                    request.phase == Phase::Cancelled && request.pending_io.is_none()
                }) {
                    reached += 1;
                    history.suppress_cleanup = true;
                    assert!(
                        matches!(
                            history.settle(),
                            Err(Error::Check("settlement event allowance exhausted"))
                        ),
                        "seed {seed}: cleanup suppression accepted"
                    );
                    assert!(
                        history.suppressed_cleanup_attempts > 0,
                        "unexercised suppression"
                    );
                    let credits = history.execution.state.operations();
                    assert_eq!(credits.available, 3, "seed {seed}: I/O did not return");
                    assert_eq!(credits.buffers_available, 3);
                    assert!(
                        history
                            .model
                            .pending
                            .iter()
                            .flatten()
                            .any(|request| request.phase == Phase::Cancelled)
                    );
                    assert!(
                        history
                            .execution
                            .state
                            .entries()
                            .any(|entry| entry.state() == kuna_core::EntryState::Garbage)
                    );
                    rejected += 1;
                    // Retire the challenged history too. Restoring fair cleanup must settle it.
                    history.suppress_cleanup = false;
                }
                history.settle()?;
                Ok(())
            })
            .unwrap()
            .unwrap();
        }
        assert!(reached > 0, "unexercised cleanup control");
        assert_eq!(reached, rejected, "exercised cleanup suppression accepted");
        eprintln!("generated cleanup control: reached={reached}, rejected={rejected}");
    }

    #[test]
    fn sim_interleaved_faults_independent_values_and_ownership() {
        let mut coverage = 0;
        let mut healthy_published_count = 0;
        let mut fault_window_published_count = 0;
        let mut semantic = [0; 20];
        for seed in 0..32 {
            let initial = run(seed, 0).unwrap();
            assert_eq!(initial.healthy_published_count, 0);
            let first = run(seed, 1000).unwrap_or_else(|error| panic!("seed {seed}: {error}"));
            assert_eq!(first, run(seed, 1000).unwrap());
            assert!(
                (1..=413).contains(&first.settlement_events),
                "seed {seed}: settlement budget"
            );
            coverage |= first.coverage;
            healthy_published_count += first.healthy_published_count;

            let fault_start = WORKLOAD_WINDOW_EVENTS;
            let fault_end = fault_start + FAULT_WINDOW_EVENTS;
            let before_fault = run(seed, fault_start).unwrap();
            let after_fault = run(seed, fault_end).unwrap();
            assert_eq!(
                before_fault.healthy_published_count, after_fault.healthy_published_count,
                "fault-window publications credited as healthy for seed {seed}"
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
                counters.publication_executed,
                counters.publication_notified,
                counters.fenced_read,
                counters.fenced_admission,
                counters.unrelated_work_while_result_held,
                counters.publication_applied_while_other_held,
                counters.failed_cleanup,
                counters.close_prepared,
                counters.close_executed,
                counters.close_notified,
                counters.close_credit_pressure,
                counters.close_after_pressure,
                counters.replacement_while_closing,
                counters.unrelated_work_while_close_held,
            ]) {
                *sum += count;
            }
        }
        assert!(
            semantic.iter().all(|&count| count != 0),
            "missing semantic coverage: {semantic:?}"
        );
        // Keep the expected coverage independent of the operation list under test.
        assert_eq!(coverage, 0x3ffff);
        eprintln!("generated semantic coverage: {semantic:?}");
        assert!(
            healthy_published_count > 0,
            "healthy windows must publish new values"
        );
        assert!(
            fault_window_published_count > 0,
            "the fault-window control must include actual publications"
        );
    }
}
