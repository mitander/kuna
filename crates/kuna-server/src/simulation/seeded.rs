//! Seeded scheduling, modeled execution and independent expectations for one bounded history.
//!
//! Selection keeps scheduler policy and its unconditional RNG draws together. History applies the
//! selected operation through production Engine jobs. Model retains expected values and owners
//! separately from those jobs, then checks them after every event. Conditional RNG draws stay in
//! their original operation branches. These boundaries define scheduler version 4.
//!
//! Semantic version digests do not claim body-integrity coverage. Fixed read histories use literal
//! bytes and published digest vectors instead.

use kuna_core::{Digest, EntryId, Failure, Key, ReaderId, UploadId};
use kuna_engine::{
    AppliedWrite, Engine, LifecycleJob, OperationError, PinnedRead, PrivateFile, WriteJob,
    inspection::EngineSnapshot,
};

use super::{
    EVENT_COUNT_MAX, EXPECTED_ENVELOPE_BYTES, Error, MODEL_CONFIG, MODEL_ENGINE_LIMITS, ModelFile,
    PENDING_UPLOADS_MAX, RunResult, SemanticCoverage,
    operations::{
        apply_lifecycle, audit_core_records, check_credits_with_publications, cleanup,
        complete_write_with_publications, issue_write_with_publications, key_for, open_model_read,
        publish, setup, submit_job,
    },
    reproduction, require,
};

const KEY_COUNT: usize = 8;
const PINNED_READS_MAX: usize = MODEL_CONFIG.readers_max;

// These workload settings and the RNG draw order define scheduler version 4.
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
// change the RNG draw count or the histories selected by scheduler version 4.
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
}

struct Execution {
    state: Engine,
    uploads: [UploadExecution; PENDING_UPLOADS_MAX],
    reads: [Option<PinnedRead<ModelFile>>; PINNED_READS_MAX],
}

impl Execution {
    fn new() -> Result<Self, Error> {
        Ok(Self {
            state: Engine::new(MODEL_CONFIG, MODEL_ENGINE_LIMITS)?,
            uploads: std::array::from_fn(|_| UploadExecution::default()),
            reads: std::array::from_fn(|_| None),
        })
    }

    fn queued_writes(&self) -> usize {
        self.uploads
            .iter()
            .filter(|upload| upload.write.is_some())
            .count()
    }

    fn queued_publications(&self) -> usize {
        self.uploads
            .iter()
            .filter(|upload| upload.publication.is_some())
            .count()
    }
}

// Expected values, progress and pins come from the history, not Engine's counters or eviction
// choices. Physical jobs must not become the source of their own expected owner records.
struct Model {
    disk: [Option<Value>; KEY_COUNT],
    pending: [Option<PendingUpload>; PENDING_UPLOADS_MAX],
    pinned: [Option<PinnedValue>; PINNED_READS_MAX],
}

impl Model {
    fn empty() -> Self {
        Self {
            disk: [None; KEY_COUNT],
            pending: [None; PENDING_UPLOADS_MAX],
            pinned: [None; PINNED_READS_MAX],
        }
    }

    fn check(&self, state: &Engine, signature: &mut u64) -> Result<(), Error> {
        let mut reserved_bytes = 0;
        let mut stored_bytes = 0;

        for private in self.pending.iter().flatten() {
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
                    upload.entry() == private.entry
                        && upload.written_bytes() == private.written_bytes,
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
            let owner_count = self
                .pinned
                .iter()
                .flatten()
                .filter(|owner| owner.reader == reader.id())
                .count();
            require(owner_count == 1, "reader/model bijection")?;
        }

        for (index, expected) in self.disk.iter().enumerate() {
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

            let is_still_linked = self.disk[pin.key_index as usize]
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

    fn check_credits(&self, capture: &EngineSnapshot) -> Result<(), Error> {
        // Pending intent supplies both expectations. Execution's job inventory is an observation,
        // not an authority for how many credits or buffers should remain held.
        let mut writes = 0;
        let mut publications = 0;
        for request in self.pending.iter().flatten() {
            match request.pending_io {
                Some(PendingIo::Write { .. }) => writes += 1,
                Some(PendingIo::Publish) => publications += 1,
                None => {}
            }
        }
        check_credits_with_publications(capture, [0, writes, 0, 0], publications)
    }
}

struct History {
    execution: Execution,
    model: Model,
    result: RunResult,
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
            publish(
                &mut execution.state,
                key_for(index as u8),
                value.body_bytes,
                value_digest(value),
            )?;
        }
        Ok(Self {
            execution,
            model,
            result: RunResult {
                signature: SIGNATURE_OFFSET_BASIS ^ seed,
                events: event_count,
                coverage: 0,
                published_count: 0,
                healthy_published_count: 0,
                semantic_coverage: SemanticCoverage::default(),
            },
        })
    }

    // Coverage records exercised branches, not just successful physical work. In particular, a
    // fenced publication attempt is covered while rejected read-open work is not.
    fn step(&mut self, selection: &Selection, random: &mut Random) -> Result<(), Error> {
        let was_exercised = match selection.operation {
            Operation::BeginUpload => self.begin_upload(selection, random)?,
            Operation::IssueWrite => self.issue_write(selection.upload_index)?,
            Operation::CompleteIo => self.complete_io(selection)?,
            Operation::FailIo => self.fail_io(selection.upload_index)?,
            Operation::SealUpload => self.seal_upload(selection.upload_index)?,
            Operation::StartPublication => self.start_publication(selection.upload_index)?,
            Operation::CancelUpload => self.cancel_upload(selection.upload_index)?,
            Operation::BeginRead => self.begin_read(selection)?,
            Operation::EndRead => self.end_read(selection)?,
            Operation::Evict => self.evict()?,
            Operation::Restart => self.restart(selection.event_index)?,
            Operation::ReapGarbage => self.reap_garbage(selection.upload_index)?,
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
            self.result.coverage |= selection.operation.coverage_bit();
        }
        Ok(())
    }

    fn begin_upload(&mut self, selection: &Selection, random: &mut Random) -> Result<bool, Error> {
        let index = selection.upload_index;
        if self.model.pending[index].is_some() {
            return Ok(false);
        }
        let value = Value {
            version: u64::from(selection.event_index) + INITIAL_VALUE_COUNT as u64 + 1,
            body_bytes: 1 + random.below(64) as u64,
        };
        match self
            .execution
            .state
            .begin_upload(key_for(selection.key_index as u8), value.body_bytes)
        {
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
        let Some(request) = &mut self.model.pending[index] else {
            return Ok(false);
        };
        if request.phase != Phase::Writing
            || request.pending_io.is_some()
            || request.written_bytes >= request.value.body_bytes
        {
            return Ok(false);
        }
        let remaining_bytes = request.value.body_bytes - request.written_bytes;
        let count_bytes = WRITE_CHUNK_BYTES_MAX.min(remaining_bytes);
        let other_queued = self.execution.queued_writes();
        let publications = self.execution.queued_publications();
        let private = self.execution.uploads[index]
            .private
            .take()
            .ok_or(Error::Check("missing private resource"))?;
        self.execution.uploads[index].write = Some(issue_write_with_publications(
            &mut self.execution.state,
            request.upload,
            private,
            &[0; WRITE_CHUNK_BYTES_MAX as usize][..count_bytes as usize],
            other_queued,
            publications,
        )?);
        request.pending_io = Some(PendingIo::Write { count_bytes });
        Ok(true)
    }

    fn complete_io(&mut self, selection: &Selection) -> Result<bool, Error> {
        let index = selection.upload_index;
        let Some(request) = self.model.pending[index] else {
            return Ok(false);
        };
        match request.pending_io {
            Some(PendingIo::Publish) => {
                self.complete_publication(index, request, selection.is_healthy_window)?
            }
            Some(PendingIo::Write { count_bytes }) => {
                self.complete_write(index, request, count_bytes)?
            }
            None => return Ok(false),
        }
        Ok(true)
    }

    fn complete_publication(
        &mut self,
        index: usize,
        request: PendingUpload,
        is_healthy_window: bool,
    ) -> Result<(), Error> {
        for pin in self.model.pinned.iter().flatten() {
            if pin.key_index == request.key_index {
                self.result.semantic_coverage.replacement_with_pinned_reader += 1;
            }
        }
        // Rename and metadata application stay atomic in this scheduler. Fixed crash histories
        // separately stop between those effects.
        self.model.disk[request.key_index as usize] = Some(request.value);
        let job = self.execution.uploads[index]
            .publication
            .take()
            .ok_or(Error::Check("missing publication job"))?;
        self.execution.state.executing(job.id())?;
        let completion = job.publish(|_, _, _| true);
        drop(apply_lifecycle(&mut self.execution.state, completion)?.private);
        self.model.pending[index] = None;
        self.result.published_count += 1;
        if is_healthy_window {
            self.result.healthy_published_count += 1;
        }
        Ok(())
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
        let other_queued = self.execution.queued_writes();
        let publications = self.execution.queued_publications();
        let AppliedWrite {
            private: returned,
            delivered: was_write_accepted,
            ..
        } = complete_write_with_publications(
            &mut self.execution.state,
            job,
            false,
            other_queued,
            publications,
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
            self.result.semantic_coverage.failed_publication += 1;
            let job = self.execution.uploads[index]
                .publication
                .take()
                .ok_or(Error::Check("missing failed publication"))?;
            self.execution.state.executing(job.id())?;
            let completion = job.publish(|_, _, _| false);
            self.execution.uploads[index].private =
                apply_lifecycle(&mut self.execution.state, completion)?.private;
        } else {
            if request.phase == Phase::Writing && request.written_bytes > 0 {
                self.result.semantic_coverage.failed_write_after_partial += 1;
            }
            let job = self.execution.uploads[index]
                .write
                .take()
                .ok_or(Error::Check("missing failed job"))?;
            let other_queued = self.execution.queued_writes();
            let publications = self.execution.queued_publications();
            let AppliedWrite { private: returned, delivered, .. } =
                complete_write_with_publications(
                    &mut self.execution.state,
                    job,
                    true,
                    other_queued,
                    publications,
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
                self.execution.uploads[index].publication =
                    Some(submit_job(&mut self.execution.state, job)?);
                request.phase = Phase::Publishing;
                request.pending_io = Some(PendingIo::Publish);
            }
            Err(rejected) => {
                let (error, file) = rejected.into_parts();
                self.execution.uploads[index].private = file;
                if error != OperationError::Core(Failure::Busy) {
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
        match open_model_read(
            &mut self.execution.state,
            key_for(selection.key_index as u8),
        ) {
            Ok(reader) => {
                require(
                    self.model.disk[selection.key_index].is_some() == reader.is_some(),
                    "read visibility",
                )?;
                if let Some(read) = reader {
                    let reader = read.reader();
                    self.execution.reads[index] = Some(read);
                    self.model.pinned[index] = Some(PinnedValue {
                        reader,
                        entry: self
                            .execution
                            .state
                            .reader(reader)
                            .ok_or(Error::Check("missing reader"))?
                            .entry(),
                        key_index: selection.key_index as u8,
                        value: self.model.disk[selection.key_index]
                            .ok_or(Error::Check("read missing model value"))?,
                    });
                }
                Ok(true)
            }
            // Rejection still reaches the independent after-event ownership checks.
            Err(Error::Operation(
                OperationError::Core(Failure::Busy) | OperationError::OperationsFull,
            )) => Ok(false),
            Err(error) => Err(error),
        }
    }

    fn end_read(&mut self, selection: &Selection) -> Result<bool, Error> {
        let index = selection.read_index;
        let Some(reader) = self.model.pinned[index] else {
            return Ok(false);
        };
        if !selection
            .event_index
            .is_multiple_of(READ_RELEASE_INTERVAL_EVENTS)
        {
            return Ok(false);
        }
        let read = self.execution.reads[index]
            .take()
            .ok_or(Error::Check("missing read owner"))?;
        require(read.reader() == reader.reader, "read identity owner")?;
        self.execution
            .state
            .close_read(read)
            .map_err(|rejected| rejected.into_parts().0)?;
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
            true
        });

        let Some(Key::Object(key)) = selected else {
            return Err(Error::Check("unexpected probe eviction"));
        };
        let index = (key.bytes()[0] - b'0') as usize;
        let value = self.model.disk[index].ok_or(Error::Check("evicted missing value"))?;
        for pin in self.model.pinned.iter().flatten() {
            require(pin.value.version != value.version, "evicted pinned version")?;
        }
        self.model.disk[index] = None;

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
        self.execution = Execution::new()?;
        self.model.pending = [None; PENDING_UPLOADS_MAX];
        self.model.pinned = [None; PINNED_READS_MAX];
        for (index, stored) in self.model.disk.iter().enumerate() {
            if let Some(value) = stored {
                publish(
                    &mut self.execution.state,
                    key_for(index as u8),
                    value.body_bytes,
                    value_digest(*value),
                )?;
            }
        }
        Ok(true)
    }

    fn reap_garbage(&mut self, index: usize) -> Result<bool, Error> {
        let Some(request) = self.model.pending[index] else {
            return Ok(false);
        };
        if request.phase != Phase::Cancelled || request.pending_io.is_some() {
            return Ok(false);
        }
        drop(self.execution.uploads[index].private.take());
        cleanup(&mut self.execution.state, request.entry)?;
        self.model.pending[index] = None;
        Ok(true)
    }

    fn check(&mut self) -> Result<(), Error> {
        require(
            self.execution.reads.iter().flatten().count()
                == self.model.pinned.iter().flatten().count(),
            "read resource owners",
        )?;
        for (request, resources) in self.model.pending.iter().zip(&self.execution.uploads) {
            let expected = match request.map(|request| request.pending_io) {
                None => [false; 3],
                Some(None) => [true, false, false],
                Some(Some(PendingIo::Write { .. })) => [false, true, false],
                Some(Some(PendingIo::Publish)) => [false, false, true],
            };
            require(
                [
                    resources.private.is_some(),
                    resources.write.is_some(),
                    resources.publication.is_some(),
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
            .check_credits(&self.execution.state.operations())?;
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
/// reproduction record to stderr before execution, including in tests. Does not establish progress
/// under permanently stalled I/O.
pub(crate) fn run(seed: u64, event_count: u32) -> Result<RunResult, Error> {
    require(event_count <= EVENT_COUNT_MAX, "event prefix exceeds bound")?;
    reproduction::before(seed, event_count, || run_events(seed, event_count))
        .map_err(Error::Reproduction)?
}

fn run_events(seed: u64, event_count: u32) -> Result<RunResult, Error> {
    let mut history = History::new(seed, event_count)?;
    let mut random = Random(seed);
    for event_index in 0..event_count {
        let selection = Selection::choose(&mut random, event_index);
        history.step(&selection, &mut random)?;
        history.check()?;
    }
    Ok(history.result)
}

#[cfg(test)]
#[allow(
    clippy::unwrap_used,
    reason = "Test setup and assertions fail by panicking"
)]
mod tests {
    use super::*;

    #[test]
    fn sim_oracle_rejects_wrong_values_and_unowned_pins() {
        let mut state = Engine::new(MODEL_CONFIG, MODEL_ENGINE_LIMITS).unwrap();
        let expected = Value { version: 1, body_bytes: 3 };
        let wrong = Value { version: 2, body_bytes: 3 };
        let mut model = Model::empty();
        model.disk[0] = Some(expected);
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
        let file = history.execution.reads[0].take();
        assert!(matches!(
            history.check(),
            Err(Error::Check("read resource owners"))
        ));
        history.execution.reads[0] = file;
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
            ]) {
                *sum += count;
            }
        }
        assert!(
            semantic.iter().all(|&count| count != 0),
            "missing semantic coverage: {semantic:?}"
        );
        // Keep the expected coverage independent of the operation list under test.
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
}
