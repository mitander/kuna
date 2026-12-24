//! Replay a sequence of cache operations from a seed. `Selection` makes the random draws common
//! to every event. `History` makes any additional draws inside the selected branch and runs the
//! operation through Engine. Changing the draw order changes the replay.
//!
//! For publication, read close and eviction under pressure, the scheduler can run a job, report
//! its result and apply it in separate turns. `Model` tracks expected values and resource owners
//! independently of those jobs and checks them after every event. After each explored prefix,
//! pending work gets round-robin turns to settle within a fixed event budget.
//!
//! The digests here identify versions. The fixed read tests use literal bytes and published
//! digest vectors to check body integrity.

mod oracle;
mod pressure;
mod scheduler;

use kuna_core::{Digest, EntryId, Failure, Key, ReaderId, RequestId, UploadId};
use kuna_engine::{
    AdmissionId, AppliedWrite, CloseCompletion, CloseJob, Closing, Engine, EvictionCompletion,
    EvictionJob, OpenResult, OperationError, OperationId, PinnedRead, PrivateFile,
    PublicationCompletion, PublicationJob, WriteJob, inspection::OperationPhase,
};

use super::{
    EVENT_COUNT_MAX, EXPECTED_ENVELOPE_BYTES, Error, MODEL_CONFIG, ModelFile, PENDING_UPLOADS_MAX,
    RunResult, SEEDED_ENGINE_LIMITS, SemanticCoverage,
    operations::{
        audit_core_records, cleanup_outcome, complete_write_with_lifecycles,
        issue_write_with_lifecycles, key_for, setup, submit_job,
    },
    reproduction, require,
};

use self::scheduler::{Operation, Random, Selection};

const KEY_COUNT: usize = 8;
const PINNED_READS_MAX: usize = MODEL_CONFIG.readers_max;

// Changing these fixture sizes changes histories even if the draw order is unchanged.
const INITIAL_VALUE_COUNT: usize = 2;
const INITIAL_BODY_BYTES: u64 = 32;
const WRITE_CHUNK_BYTES_MAX: usize = 17;
const UPLOAD_BODY_BYTES_MAX: u64 = 64;

// Two 80-byte values leave 352 bytes free, then 432 after one unlink. Only the competitor
// fits then. Both requests are individually possible in the empty 512-byte store.
const PRESSURE_BODY_BYTES: u64 = 400;
const COMPETITOR_BODY_BYTES: u64 = 320;

#[expect(
    clippy::cast_possible_truncation,
    reason = "The constant assertion checks the complete allowance before casting"
)]
const SETTLEMENT_EVENT_ALLOWANCE: u32 = {
    let write_chunks_max = UPLOAD_BODY_BYTES_MAX.div_ceil(WRITE_CHUNK_BYTES_MAX as u64);
    let write_events_per_chunk = 2; // Issue and return.
    let publication_events = 5; // Seal, prepare, execute, notify and apply.
    let cleanup_events = 1;
    let upload_events_max =
        write_chunks_max * write_events_per_chunk + publication_events + cleanup_events;
    let close_events_per_reader = 4; // Prepare, execute, notify and apply.

    // Each drain sweep visits every obligation without new arrivals or restarts. With returning,
    // successful I/O, a credit holder can advance without another credit; with no holders, no
    // credit pressure or fence can block the next step. So at least one step advances per sweep.
    // Only one of the two exceptional requests can become an upload. Each initial value
    // costs at most one visit/submission, execution, notification and application. A final
    // admission turn either reserves the upload or reports that pinned values prevented it.
    let extra_chunks =
        PRESSURE_BODY_BYTES.div_ceil(WRITE_CHUNK_BYTES_MAX as u64) - write_chunks_max;
    let pressure_events = INITIAL_VALUE_COUNT as u64 * 4 + 1;
    let drain_advances_max = PENDING_UPLOADS_MAX as u64 * upload_events_max
        + extra_chunks * write_events_per_chunk
        + pressure_events
        + PINNED_READS_MAX as u64 * close_events_per_reader;

    // Pressure and fence retries consume events too, so charge the full width for every sweep.
    let attempts_per_sweep_max = (PENDING_UPLOADS_MAX + PINNED_READS_MAX + 1) as u64;
    let drain_events_max = drain_advances_max * attempts_per_sweep_max;

    // After the drain, any live entry is an eligible victim. Budget an admission attempt and a
    // victim scan per entry, plus the final admission padded with a scan it won't need.
    let admission_and_eviction_events_max = 2 * (MODEL_CONFIG.entries_max as u64 + 1);
    let fresh_upload_events_max = upload_events_max;
    let fresh_read_and_close_events = 1 + close_events_per_reader;

    let events = drain_events_max
        + admission_and_eviction_events_max
        + fresh_upload_events_max
        + fresh_read_and_close_events;
    assert!(events <= u32::MAX as u64);
    events as u32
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
    // A cancelled write can extend the private file without advancing Core's accepted progress.
    written_bytes: u64,
    physical_bytes: u64,
    is_private_closed: bool,
    phase: Phase,
    pending_io: Option<PendingIo>,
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

#[derive(PartialEq, Eq)]
enum UploadOwner {
    None,
    PrivateFile,
    WriteJob,
    PublicationJob,
    PublicationCompletion,
}

#[derive(PartialEq, Eq)]
enum ReadOwner {
    None,
    PinnedRead,
    CloseJob,
    CloseCompletion,
}

// These are actual owned resources, kept apart from Model's expected upload/pin records. The
// after-event check must still detect missing or extra owners instead of trusting this grouping.
#[derive(Default)]
struct UploadExecution {
    private: Option<PrivateFile<ModelFile>>,
    write: Option<WriteJob<ModelFile>>,
    publication: Option<PublicationJob<ModelFile>>,
    completion: Option<PublicationCompletion>,
}

#[derive(Default)]
struct ReadExecution {
    read: Option<PinnedRead<ModelFile>>,
    close: Option<CloseJob<ModelFile>>,
    completion: Option<CloseCompletion>,
}

#[derive(Clone, Copy)]
struct PendingUnlink {
    operation: OperationId,
    entry: EntryId,
    key_index: u8,
    phase: OperationPhase,
}

#[derive(Clone, Copy)]
struct Admission {
    id: AdmissionId,
    visits: u8,
    unlink: Option<PendingUnlink>,
    cancelled: bool,
}

enum EvictionOwner {
    Job(EvictionJob),
    Completion(EvictionCompletion),
}

struct Execution {
    state: Engine,
    eviction: Option<EvictionOwner>,
    namespace: [Option<Value>; KEY_COUNT],
    uploads: [UploadExecution; PENDING_UPLOADS_MAX],
    reads: [ReadExecution; PINNED_READS_MAX],
}

impl Execution {
    fn new() -> Result<Self, Error> {
        Ok(Self {
            state: Engine::new(MODEL_CONFIG, SEEDED_ENGINE_LIMITS)?,
            eviction: None,
            namespace: [None; KEY_COUNT],
            uploads: std::array::from_fn(|_| UploadExecution::default()),
            reads: std::array::from_fn(|_| ReadExecution::default()),
        })
    }

    // The modeled namespace consumes executor-supplied facts, not the oracle's intended value.
    // Semantic digests encode a version here. They do not verify an artifact body's SHA-256.
    fn publish(&mut self, value: kuna_core::Value) -> Result<(), Error> {
        let key_index = (0..KEY_COUNT)
            .find(|&index| {
                value.key()
                    == key_for(u8::try_from(index).expect("model key indices are below eight"))
            })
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
    admission: Option<Admission>,
    disk: [Option<Value>; KEY_COUNT],
    live: [Option<Value>; KEY_COUNT],
    pending: [Option<PendingUpload>; PENDING_UPLOADS_MAX],
    pinned: [Option<PinnedValue>; PINNED_READS_MAX],
}

impl Model {
    fn empty() -> Self {
        Self {
            admission: None,
            disk: [None; KEY_COUNT],
            live: [None; KEY_COUNT],
            pending: [None; PENDING_UPLOADS_MAX],
            pinned: [None; PINNED_READS_MAX],
        }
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
    #[cfg(test)]
    suppressed_eviction_attempts: Option<u32>,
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

    // Snapshot before the tail so recovery cannot count toward exploration coverage.
    let prefix = history.result.clone();
    let settlement_events = history.settle()?;
    Ok(RunResult { settlement_events, ..prefix })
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
                key_for(u8::try_from(index).expect("model key indices are below eight")),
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
            #[cfg(test)]
            suppressed_eviction_attempts: None,
        })
    }

    fn advance(&mut self, random: &mut Random, event_index: u32) -> Result<(), Error> {
        let selection = Selection::choose(random, event_index, self.model.admission.is_some());
        let result = self.step(&selection, random).and_then(|()| self.check());
        if let Err(error) = &result {
            eprintln!("simulation event {event_index}: {error}");
        }
        result
    }

    fn step(&mut self, selection: &Selection, random: &mut Random) -> Result<(), Error> {
        // Sample overlap facts before dispatch can release an owner or consume a credit.
        let held_publication_key = self.model.pending.iter().flatten().find_map(|request| {
            matches!(
                request.pending_io,
                Some(PendingIo::Publish {
                    stage: PublicationStage::Executed { .. } | PublicationStage::Notified { .. },
                    ..
                })
            )
            .then_some(request.key_index)
        });
        let held_close_key = self.model.pinned.iter().flatten().find_map(|pin| {
            pin.close
                .and_then(CloseIntent::operation)
                .map(|_| pin.key_index)
        });
        let had_spare_credit = self.model.has_credit();
        let selected_key = match selection.operation {
            Operation::BeginUpload | Operation::BeginRead => Some(
                u8::try_from(selection.key_index).expect("selected key indices are below eight"),
            ),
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
            Operation::BeginPressure => self.begin_pressure()?,
            Operation::AdvanceAdmission => self.advance_admission()?,
            Operation::CancelAdmission => self.cancel_admission()?,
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

        // Exercised does not mean successful: a rejected publication start can count, while a
        // rejected read-open does not.
        if was_exercised {
            if had_spare_credit
                && held_close_key
                    .zip(selected_key)
                    .is_some_and(|(held, selected)| held != selected)
            {
                self.result
                    .semantic_coverage
                    .unrelated_work_while_close_held += 1;
            }
            self.result.coverage |= selection.operation.coverage_bit();
            if held_publication_key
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
        let key_index =
            u8::try_from(selection.key_index).expect("selected key indices are below eight");
        self.try_upload(index, key_index, value)
    }

    fn try_upload(&mut self, index: usize, key_index: u8, value: Value) -> Result<bool, Error> {
        let blockers = self.model.upload_blockers(key_index, value.body_bytes);
        match self
            .execution
            .state
            .begin_upload(key_for(key_index), value.body_bytes)
        {
            Ok(upload) => {
                require(
                    blockers.iter().all(Option::is_none),
                    "reservation bypassed blocker",
                )?;
                self.setup_upload(index, upload, key_index, value)?;
                Ok(true)
            }
            Err(cause) => {
                require(
                    blockers.contains(&Some(cause)),
                    "unjustified upload refusal",
                )?;
                if cause == Failure::MetadataFull {
                    self.result.semantic_coverage.metadata_exhaustion += 1;
                } else if self.model.admission.is_none()
                    && self.model.is_fenced(usize::from(key_index))
                {
                    self.result.semantic_coverage.fenced_admission += 1;
                }
                Ok(false)
            }
        }
    }

    fn setup_upload(
        &mut self,
        index: usize,
        upload: UploadId,
        key_index: u8,
        value: Value,
    ) -> Result<(), Error> {
        let entry = self
            .execution
            .state
            .upload(upload)
            .ok_or(Error::Check("admitted upload absent"))?
            .entry();
        self.model.pending[index] = Some(PendingUpload {
            upload,
            entry,
            key_index,
            value,
            written_bytes: 0,
            physical_bytes: 0,
            is_private_closed: false,
            phase: Phase::Writing,
            pending_io: None,
        });
        self.execution.uploads[index].private = Some(setup(&mut self.execution.state, upload)?);
        Ok(())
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
        let count_bytes = (WRITE_CHUNK_BYTES_MAX as u64).min(remaining_bytes);
        let write_bytes = usize::try_from(count_bytes)
            .expect("modeled write length is bounded by the usize chunk capacity");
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
            &[0; WRITE_CHUNK_BYTES_MAX][..write_bytes],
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
        let completion = job.publish(|file, entry, value| {
            physical_entry = Some(entry);
            physical_bytes = Some(file.get_ref().len() as u64);
            if succeeded {
                physical_result = self.execution.publish(value);
            }
            succeeded
        });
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
            .apply_publication(completion)
            .map_err(|rejected| rejected.into_parts().0)?;
        require(applied == succeeded, "publication outcome")?;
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
        }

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
                self.execution.uploads[index].private = Some(file);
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
        let key_index =
            u8::try_from(selection.key_index).expect("selected key indices are below eight");
        let has_credit = self.model.has_credit();
        let prepared = self
            .execution
            .state
            .prepare_read::<ModelFile>(key_for(key_index));
        if self.model.is_fenced(selection.key_index) {
            require(
                prepared.err() == Some(OperationError::Core(Failure::Busy)),
                "read crossed namespace fence",
            )?;
            if self.model.admission.is_none() {
                self.result.semantic_coverage.fenced_read += 1;
            }
            return Ok(false);
        }
        if !has_credit {
            require(
                matches!(prepared, Err(OperationError::OperationsFull)),
                "read bypassed credit exhaustion",
            )?;
            return Ok(false);
        }
        let job = prepared?;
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
            .read;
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
            key_index,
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
            Ok(Some(job)) => {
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
            Ok(None) => Err(Error::Check("opened descriptor lost its close job")),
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
        let completion = job.evict(|key| {
            selected = Some(key);
            if let Key::Object(key) = key {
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
        self.model.admission = None;
        self.model.pending = [None; PENDING_UPLOADS_MAX];
        self.model.pinned = [None; PINNED_READS_MAX];
        for (index, stored) in self.model.disk.iter().enumerate() {
            if let Some(value) = stored {
                self.execution.state.recover_value(
                    key_for(u8::try_from(index).expect("model key indices are below eight")),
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

    fn settle(&mut self) -> Result<u32, Error> {
        let mut events = 0;
        self.settle_pending(&mut events)?;
        self.check_settled()?;

        // Full metadata or byte pressure is legitimate after settlement. Supply bounded, successful
        // eviction until a fresh admission fits. This is progress evidence, not an eviction policy.
        let selection = Selection {
            event_index: self.result.events,
            key_index: KEY_COUNT - 1,
            upload_index: 0,
            read_index: 0,
            operation: Operation::BeginUpload,
            is_healthy_window: true,
        };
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

    fn settle_pending(&mut self, events: &mut u32) -> Result<(), Error> {
        // Round-robin over semantic obligations, not Engine's inspection or job inventory. Every
        // outstanding request gets a turn before another receives one. No arrival or restart can
        // erase a stuck obligation, and each attempted turn consumes the finite allowance.
        while self.model.pending.iter().any(Option::is_some)
            || self.model.pinned.iter().any(Option::is_some)
            || self.model.admission.is_some()
        {
            if self.model.admission.is_some() {
                self.settlement_event(
                    &Selection {
                        event_index: self.result.events,
                        key_index: 0,
                        upload_index: 0,
                        read_index: 0,
                        operation: Operation::AdvanceAdmission,
                        is_healthy_window: true,
                    },
                    events,
                )?;
            }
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
            self.model.admission.is_none()
                && self.model.pending.iter().all(Option::is_none)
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

    fn settlement_event(&mut self, selection: &Selection, events: &mut u32) -> Result<(), Error> {
        require(
            *events < SETTLEMENT_EVENT_ALLOWANCE,
            "settlement event allowance exhausted",
        )?;
        *events += 1;
        self.step(selection, &mut Random(0))?;
        self.check()
    }

    fn check(&mut self) -> Result<(), Error> {
        require(
            self.execution.namespace == self.model.disk,
            "physical namespace values",
        )?;
        self.check_eviction_owner()?;
        for (pin, resources) in self.model.pinned.iter().zip(&self.execution.reads) {
            let expected = match pin {
                None => ReadOwner::None,
                Some(pin) => match pin.close {
                    None | Some(CloseIntent::Waiting) => ReadOwner::PinnedRead,
                    Some(CloseIntent::Prepared(_)) => ReadOwner::CloseJob,
                    Some(CloseIntent::Executed(_) | CloseIntent::Notified(_)) => {
                        ReadOwner::CloseCompletion
                    }
                },
            };
            require(
                resources.read.is_some() == (expected == ReadOwner::PinnedRead)
                    && resources.close.is_some() == (expected == ReadOwner::CloseJob)
                    && resources.completion.is_some() == (expected == ReadOwner::CloseCompletion),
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
                None => UploadOwner::None,
                Some(request) => match request.pending_io {
                    None if request.is_private_closed => UploadOwner::None,
                    None => UploadOwner::PrivateFile,
                    Some(PendingIo::Write { .. }) => UploadOwner::WriteJob,
                    Some(PendingIo::Publish { stage: PublicationStage::Queued, .. }) => {
                        UploadOwner::PublicationJob
                    }
                    Some(PendingIo::Publish {
                        stage: PublicationStage::Executed { .. } | PublicationStage::Notified { .. },
                        ..
                    }) => UploadOwner::PublicationCompletion,
                },
            };
            require(
                resources.private.is_some() == (expected == UploadOwner::PrivateFile)
                    && resources.write.is_some() == (expected == UploadOwner::WriteJob)
                    && resources.publication.is_some() == (expected == UploadOwner::PublicationJob)
                    && resources.completion.is_some()
                        == (expected == UploadOwner::PublicationCompletion),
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

#[cfg(test)]
mod tests {
    use super::scheduler::{FAULT_WINDOW_EVENTS, WORKLOAD_WINDOW_EVENTS};
    use super::*;
    use crate::simulation::operations::{close_model_read, open_model_read, publish};
    use kuna_engine::inspection::NamespaceOwner;

    #[test]
    fn sim_cancelled_write_holds_entry_not_upload_slot() -> Result<(), Error> {
        let mut history = History::new(1, 100)?;
        assert!(history.try_upload(0, 2, Value { version: 3, body_bytes: 10 })?);
        assert!(history.issue_write(0)?);
        assert!(history.cancel_upload(0)?);
        history.check()?;

        // The two 80-byte values and 58 bytes of garbage leave one entry and both upload slots.
        assert!(history.try_upload(1, 3, Value { version: 4, body_bytes: 4 })?);
        let next = Value { version: 5, body_bytes: 4 };
        let check_full = |history: &mut History| -> Result<(), Error> {
            let refusals = history.result.semantic_coverage.metadata_exhaustion;
            assert!(!history.try_upload(2, 4, next)?);
            assert_eq!(
                history.result.semantic_coverage.metadata_exhaustion,
                refusals + 1
            );
            let snapshot = history.execution.state.inspect(0);
            assert_eq!((snapshot.stored_bytes, snapshot.reserved_bytes), (218, 52));
            history.check()
        };
        check_full(&mut history)?;
        history.complete_write(0, history.model.pending[0].unwrap(), 10)?;
        check_full(&mut history)?;
        assert!(history.reap_garbage(0, false)?);
        check_full(&mut history)?;
        assert!(history.reap_garbage(0, true)?);
        assert!(history.try_upload(2, 4, next)?);
        history.check()?;
        history.settle()?;
        Ok(())
    }

    #[test]
    fn sim_read_hit_and_miss_need_credit_before_open() -> Result<(), Error> {
        let mut history = History::new(1, 100)?;
        let choose = |key| Selection {
            event_index: 0,
            key_index: key,
            read_index: 1,
            upload_index: 0,
            operation: Operation::BeginRead,
            is_healthy_window: true,
        };
        let first = Selection { read_index: 0, ..choose(0) };
        assert!(history.begin_read(&first)?);
        assert!(history.end_read(&first)?);
        for (index, key) in [0, 3].into_iter().enumerate() {
            let value = Value { version: 3 + index as u64, body_bytes: 4 };
            assert!(history.try_upload(index, key, value)?);
            assert!(history.issue_write(index)?);
        }
        history.complete_write(0, history.model.pending[0].unwrap(), 4)?;
        assert!(history.seal_upload(0)?);
        assert!(history.start_publication(0)?);
        history.check()?;

        // Close, publication and write hold all three credits. The fence on 0 takes precedence.
        assert!(history.model.is_fenced(0));
        assert!(!history.model.has_credit());
        for key in [0, 1, 5] {
            assert!(!history.begin_read(&choose(key))?);
            history.check()?;
        }
        history.complete_write(1, history.model.pending[1].unwrap(), 4)?;
        assert!(history.model.has_credit());
        assert!(!history.begin_read(&choose(0))?);
        assert!(history.begin_read(&choose(5))?);
        assert!(history.model.pinned[1].is_none());
        assert!(history.begin_read(&choose(1))?);
        assert!(history.model.pinned[1].is_some());
        history.check()?;
        history.settle()?;
        Ok(())
    }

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
        close_model_read(&mut state, reader).unwrap();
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

        let idle_slot = read.read_index;
        let closing_slot = 1;
        let closing = Selection { read_index: closing_slot, ..read };
        assert!(history.begin_read(&closing).unwrap());
        assert!(history.end_read(&closing).unwrap());
        history.check().unwrap();
        assert!(history.execute_close(closing_slot).unwrap());
        history.check().unwrap();

        // The idle read must not hide an extra completion. Remove its donor intent too, so a
        // missing completion in the donor slot cannot cause the expected resource error.
        let closing_pin = history.model.pinned[closing_slot].take();
        history.execution.reads[idle_slot].completion =
            history.execution.reads[closing_slot].completion.take();
        assert!(matches!(
            history.check(),
            Err(Error::Check("read resource owners"))
        ));
        history.execution.reads[closing_slot].completion =
            history.execution.reads[idle_slot].completion.take();
        history.model.pinned[closing_slot] = closing_pin;
        history.check().unwrap();
    }

    fn publication_history() -> History {
        let mut history = History::new(0, 0).unwrap();
        for index in 0..2 {
            let selection = Selection {
                event_index: u32::try_from(index).unwrap(),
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

        // The extra job stays extra even alongside the other upload's expected idle file.
        history.execution.uploads[1].publication = history.execution.uploads[0].publication.take();
        assert!(matches!(
            history.check(),
            Err(Error::Check("private resource owners"))
        ));
        history.execution.uploads[0].publication = history.execution.uploads[1].publication.take();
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
    fn sim_publication_resource_checks_reject_an_unexpected_private_file() {
        let mut history = publication_history();
        let publication = history.execution.uploads[0].publication.take();
        let physical_bytes =
            usize::try_from(history.model.pending[0].unwrap().physical_bytes).unwrap();
        history.execution.uploads[0].private =
            Some(PrivateFile::new(ModelFile::new(vec![0; physical_bytes])));
        assert!(matches!(
            history.check(),
            Err(Error::Check("private resource owners"))
        ));
        history.execution.uploads[0].publication = publication;
        assert!(matches!(
            history.check(),
            Err(Error::Check("private resource owners"))
        ));
        drop(history.execution.uploads[0].private.take());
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
        let _ = Selection::choose(&mut random, 0, false);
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
        eprintln!("passed   publication controls  reached={reached:?}  rejected={rejected:?}");
    }

    #[test]
    fn sim_generated_close_observers_reject_early_release_and_wrong_incarnations() {
        const EARLY_PIN_RELEASE: usize = 0;
        const EARLY_CREDIT_RELEASE: usize = 1;
        const WRONG_CLOSE_OWNER: usize = 2;
        const STALE_READER: usize = 3;
        const SPURIOUS_BUFFER: usize = 4;

        // Counts are grouped by close phase and exclude the recovery tail.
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
                        reached[stage][EARLY_PIN_RELEASE] += 1;
                        assert!(
                            history.model.check_pins(&released_pin).is_err(),
                            "seed {seed}, event {event}, phase {phase:?}: early pin release accepted"
                        );
                        rejected[stage][EARLY_PIN_RELEASE] += 1;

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
                        reached[stage][EARLY_CREDIT_RELEASE] += 1;
                        assert!(
                            matches!(
                                history.model.check_credits(&released_credit),
                                Err(Error::Check("operation credit owners"))
                            ),
                            "seed {seed}, event {event}, phase {phase:?}: early credit release accepted"
                        );
                        rejected[stage][EARLY_CREDIT_RELEASE] += 1;

                        let mut wrong_owner = capture;
                        let view = wrong_owner
                            .operations
                            .iter_mut()
                            .flatten()
                            .find(|view| view.operation == operation)
                            .unwrap();
                        view.reader = None;
                        reached[stage][WRONG_CLOSE_OWNER] += 1;
                        assert!(
                            matches!(
                                history.model.check_operations(&wrong_owner),
                                Err(Error::Check("close operation identity"))
                            ),
                            "seed {seed}, event {event}, phase {phase:?}: wrong close owner accepted"
                        );
                        rejected[stage][WRONG_CLOSE_OWNER] += 1;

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
                            reached[stage][STALE_READER] += 1;
                            assert!(
                                matches!(
                                    history.model.check_operations(&wrong_incarnation),
                                    Err(Error::Check("close operation identity"))
                                ),
                                "seed {seed}, event {event}, phase {phase:?}: stale close incarnation accepted"
                            );
                            rejected[stage][STALE_READER] += 1;
                        }

                        let mut buffered = capture;
                        if buffered.buffers_available > 0 {
                            buffered.buffers_available -= 1;
                            reached[stage][SPURIOUS_BUFFER] += 1;
                            assert!(
                                matches!(
                                    history.model.check_credits(&buffered),
                                    Err(Error::Check("transfer buffer owners"))
                                ),
                                "seed {seed}, event {event}, phase {phase:?}: spurious close buffer accepted"
                            );
                            rejected[stage][SPURIOUS_BUFFER] += 1;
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
        eprintln!("passed   close controls  reached={reached:?}  rejected={rejected:?}");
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
        eprintln!("passed   close pressure recovery  reached={reached}  settled={reached}");
    }

    const FAULT_WINDOW_END: u32 = WORKLOAD_WINDOW_EVENTS + FAULT_WINDOW_EVENTS;

    fn at_fault_window_end(seed: u64) -> Result<History, Error> {
        let mut history = History::new(seed, FAULT_WINDOW_END)?;
        let mut random = Random(seed);
        for event in 0..FAULT_WINDOW_END {
            history.advance(&mut random, event)?;
        }
        Ok(history)
    }

    #[test]
    fn sim_generated_settlement_rejects_missing_close_application() {
        let mut reached = 0;
        let mut rejected = 0;
        for seed in 0..32 {
            reproduction::before(seed, FAULT_WINDOW_END, || -> Result<(), Error> {
                let mut history = at_fault_window_end(seed)?;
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
        eprintln!("passed   close settlement control  reached={reached}  rejected={rejected}");
    }

    #[test]
    fn sim_generated_settlement_rejects_suppressed_cleanup_after_credits_return() {
        let mut reached = 0;
        let mut rejected = 0;

        for seed in 0..32 {
            reproduction::before(seed, FAULT_WINDOW_END, || -> Result<(), Error> {
                let mut history = at_fault_window_end(seed)?;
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
        eprintln!("passed   cleanup control  reached={reached}  rejected={rejected}");
    }

    #[derive(Default)]
    struct CoverageWitness {
        count: u32,
        first_seed: Option<u64>,
    }

    impl CoverageWitness {
        fn record(&mut self, seed: u64, count: u32) {
            if count > 0 {
                self.count += count;
                self.first_seed.get_or_insert(seed);
            }
        }

        fn check(&self, name: &str) {
            let Some(seed) = self.first_seed else {
                panic!("missing semantic coverage in generated prefixes: {name}");
            };
            eprintln!(
                "passed   semantic coverage  {name}  count={}  first_seed={seed}",
                self.count
            );
        }
    }

    // Destructure every prefix exhaustively so a new counter requires a named expectation.
    macro_rules! required_coverage {
        ($($counter:ident,)+) => {
            #[derive(Default)]
            struct RequiredCoverage {
                $($counter: CoverageWitness,)+
            }

            impl RequiredCoverage {
                fn record(&mut self, seed: u64, prefix: SemanticCoverage) {
                    let SemanticCoverage { $($counter,)+ } = prefix;
                    $(self.$counter.record(seed, $counter);)+
                }

                fn check(&self) {
                    $(self.$counter.check(stringify!($counter));)+
                }
            }
        };
    }

    required_coverage! {
        cancel_with_pending_io,
        stale_completion_after_reuse,
        failed_publication,
        replacement_with_pinned_reader,
        metadata_exhaustion,
        failed_write_after_partial,
        publication_executed,
        publication_notified,
        fenced_read,
        fenced_admission,
        unrelated_work_while_result_held,
        publication_applied_while_other_held,
        failed_cleanup,
        close_prepared,
        close_executed,
        close_notified,
        close_credit_pressure,
        close_after_pressure,
        replacement_while_closing,
        unrelated_work_while_close_held,
        competitor_waited_for_cancelled_unlink,
    }

    #[test]
    fn sim_interleaved_faults_independent_values_and_ownership() {
        let mut coverage = 0;
        let mut healthy_published_count = 0;
        let mut fault_window_published_count = 0;
        let mut semantic = RequiredCoverage::default();
        for seed in 0..32 {
            let initial = run(seed, 0).unwrap();
            assert_eq!(initial.healthy_published_count, 0);
            let first = run(seed, 1000).unwrap_or_else(|error| panic!("seed {seed}: {error}"));
            assert_eq!(first, run(seed, 1000).unwrap());

            // Fixed regression ceiling, independent of the runtime guard.
            assert!(
                (1..=413).contains(&first.settlement_events),
                "seed {seed}: settlement budget"
            );
            coverage |= first.coverage;
            semantic.record(seed, first.semantic_coverage);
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
        }
        semantic.check();

        // Keep the expected coverage independent of the operation list under test.
        assert_eq!(coverage, 0x1f_ffff);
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
