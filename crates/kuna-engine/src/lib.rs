//! Single-owner coordination of Core metadata and bounded owned disk operations.
//!
//! Credits and buffers remain unavailable through preparation, submission, execution and unapplied
//! completion. Cancellation frees the request, not its physical work. Pending read-open,
//! publication and eviction operations fence only their own key through physical result and
//! metadata application. Their retained entry identities supply the keys, with at most one conflict
//! per operation credit. This workspace API is not a cache SDK. There is no mutable Core escape
//! hatch.
//!
//! Construct [`Engine`] before storage recovery or admission. Prepare an owned [`Job`], offer it
//! through [`Engine::submit`]. Executors report start before returning the result. Apply that start
//! with [`Engine::executing`] before passing the completion's [`Receipt`] to [`Engine::finished`].
//! Workers may physically finish before either notification is applied. The operation-specific
//! apply method settles metadata and returns resources. A rejected submission instead returns the
//! unissued job for retry or rollback. Dropping a job or completion does not roll back its credit
//! or settle its charge.
//!
//! Keep jobs, completions, identities, private files and pinned reads with the Engine that created
//! or admitted them. Identities are local to an Engine, not globally unique. Executors supply known
//! physical outcomes. They must not turn a lost or ambiguous result into an observed failure.
//!
//! For example, rejection before execution leaves the upload's progress unchanged and allows the
//! caller to recover its in-memory file without consuming a credit:
//!
//! ```
//! use kuna_core::{Config, Key};
//! use kuna_engine::{Engine, Limits, PrivateFile, Submission};
//!
//! let mut engine = Engine::new(Config::standard(1024), Limits::default())?;
//! let upload = engine.begin_upload(Key::Probe, 3)?;
//! let private = PrivateFile::new(Vec::<u8>::new());
//! let job = engine.prepare_write(upload, private, b"abc").unwrap();
//! let (_, job) = engine.submit(job, Submission::Rejected).unwrap_err().into_parts();
//! let private = engine.rollback(job).unwrap();
//!
//! // No executor wrote to this modeled file.
//! assert!(private.file().is_empty());
//! assert_eq!(engine.upload(upload).unwrap().written_bytes(), 0);
//! assert_eq!(engine.operations().available, 8);
//! # Ok::<(), Box<dyn std::error::Error>>(())
//! ```

#![deny(unsafe_code)]

mod admission;
mod close;
mod eviction;
pub mod inspection;
mod lifecycle;
mod metadata;
mod operation;
mod read;
mod write;

use kuna_core::{Config, Core, EntryId, Failure, RequestId, UploadId, UploadState};
use serde::Serialize;

use self::operation::{Outcome, Phase, Work};
pub use self::{
    admission::{AdmissionId, AdmissionProgress},
    close::{CloseCompletion, CloseJob, Closing},
    eviction::{EvictionCompletion, EvictionJob, EvictionOperation},
    lifecycle::{
        AppliedLifecycle, LifecycleCompletion, LifecycleJob, SetupResult, UploadLifecycle,
    },
    operation::{Completion, Job, Receipt, Submission},
    read::{
        AppliedRead, OpenResult, PinnedRead, ReadCompletion, ReadFailure, ReadJob, ReadOperation,
        ReadOutcome,
    },
    write::{
        AppliedWrite, PrivateFile, PrivateWrite, Rejected, WriteCompletion, WriteFailure, WriteJob,
        WriteOutcome,
    },
};

/// Maximum supported operation-credit pool size. The starting profile uses eight credits.
pub const OPERATIONS_MAX: usize = 16;

/// Fixed capacity of an operation transfer buffer, excluding the storage envelope.
pub const TRANSFER_BYTES: usize = 64 * 1024;

/// Startup operation and buffer capacities. Buffers are a separately owned subset of credits.
#[derive(Clone, Copy, Debug)]
pub struct Limits {
    /// Preparing, queued, executing and unapplied operation limit: 1 through OPERATIONS_MAX.
    pub operations_max: usize,
    /// Bounds fixed transfer buffers. Must be positive and no greater than operations_max.
    pub buffers_max: usize,
}

impl Default for Limits {
    fn default() -> Self {
        Self { operations_max: 8, buffers_max: 8 }
    }
}

/// One use of an operation slot. Copies do not own its file, buffer or credit.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
pub struct OperationId {
    slot: usize,
    generation: u64,
}

/// Why owned disk work could not transition. Rejection returns the owned input unchanged.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum OperationError {
    /// The Core identity or phase no longer admits this operation.
    Core(Failure),
    /// All operation records are occupied or retired.
    OperationsFull,
    /// Every transfer buffer is owned by an unfinished operation.
    BuffersFull,
    /// Offered or reported progress exceeds its bound, or application output is too small.
    Length,
    /// The operation identity or expected phase differs.
    State,
    /// The bounded executor rejected submission and returned its job.
    Submission,
}

impl std::fmt::Display for OperationError {
    fn fmt(&self, output: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(output, "{self:?}")
    }
}
impl std::error::Error for OperationError {}

/// Private-write facts needed to apply physical progress, without borrowing executor resources.
#[derive(Clone, Copy)]
pub(crate) struct Write {
    upload: UploadId,
    request: RequestId,
    entry: EntryId,
    offset_bytes: u64,
    count_bytes: usize,
    buffer_slot: usize,
}

#[derive(Default)]
struct Operation {
    generation: u64,
    phase: Phase,
}

/// The sole authoritative Core and the credits that protect issued physical work.
/// Construct all pools before recovering storage or admitting requests. Methods require one owner.
pub struct Engine {
    core: Core,
    operations: Box<[Operation]>,
    buffers: Box<[Option<Box<[u8]>>]>,
    limits: Limits,
    admission: Option<admission::PressureAdmission>,
    admission_generation: u64,
}

impl Engine {
    /// Validates capacities and allocates Core, operation records and transfer buffers at startup.
    /// Invalid capacities or allocation failure return before disk work or admission.
    pub fn new(config: Config, limits: Limits) -> Result<Self, Failure> {
        let has_valid_operation_count = (1..=OPERATIONS_MAX).contains(&limits.operations_max);
        let has_valid_buffer_count = (1..=limits.operations_max).contains(&limits.buffers_max);
        if !has_valid_operation_count || !has_valid_buffer_count {
            return Err(Failure::InvalidConfig);
        }

        let core = Core::new(config)?;

        let mut operations = Vec::new();
        operations
            .try_reserve_exact(limits.operations_max)
            .map_err(|_| Failure::Allocation)?;
        operations.resize_with(limits.operations_max, Operation::default);

        let mut buffers = Vec::new();
        buffers
            .try_reserve_exact(limits.buffers_max)
            .map_err(|_| Failure::Allocation)?;
        for _ in 0..limits.buffers_max {
            let mut buffer = Vec::new();
            buffer
                .try_reserve_exact(TRANSFER_BYTES)
                .map_err(|_| Failure::Allocation)?;
            buffer.resize(TRANSFER_BYTES, 0);
            buffers.push(Some(buffer.into_boxed_slice()));
        }
        Ok(Self {
            core,
            operations: operations.into_boxed_slice(),
            buffers: buffers.into_boxed_slice(),
            limits,
            admission: None,
            admission_generation: 0,
        })
    }

    /// Copies offered bytes into a fixed buffer and returns a job owning that buffer and a credit.
    /// Supply this upload's initialized private file and no more than [`TRANSFER_BYTES`] or its
    /// remaining body length. Overlapping work, wrong phases, excessive lengths and pool exhaustion
    /// reject the offer without changing metadata. Rejection returns the private file unchanged.
    /// Even an empty body holds a credit until rollback or completion application.
    pub fn prepare_write<F>(
        &mut self,
        upload: UploadId,
        private: PrivateFile<F>,
        bytes: &[u8],
    ) -> Result<WriteJob<F>, Rejected<PrivateFile<F>>> {
        match self.prepare_write_resources(upload, bytes) {
            Ok((id, buffer)) => Ok(Job {
                id,
                payload: PrivateWrite {
                    private,
                    buffer,
                    count_bytes: bytes.len(),
                },
            }),
            Err(error) => Err(Rejected { error, owned: private }),
        }
    }

    fn prepare_write_resources(
        &mut self,
        upload: UploadId,
        bytes: &[u8],
    ) -> Result<(OperationId, Box<[u8]>), OperationError> {
        let description = self
            .core
            .upload(upload)
            .ok_or(OperationError::Core(Failure::Stale))?;
        if description.state() != UploadState::Receiving {
            return Err(OperationError::Core(Failure::State));
        }
        if self.has_pending_entry(description.entry()) {
            return Err(OperationError::State);
        }
        let value = self
            .core
            .entry(description.entry())
            .ok_or(OperationError::State)?
            .value();
        if bytes.len() > TRANSFER_BYTES {
            return Err(OperationError::Length);
        }
        let remaining_body_bytes = value.body_bytes() - description.written_bytes();
        if bytes.len() as u64 > remaining_body_bytes {
            return Err(OperationError::Length);
        }

        let slot = self.available_operation()?;
        let buffer_slot = self
            .buffers
            .iter()
            .position(Option::is_some)
            .ok_or(OperationError::BuffersFull)?;
        let mut buffer = self.buffers[buffer_slot]
            .take()
            .expect("selected an available buffer");
        buffer[..bytes.len()].copy_from_slice(bytes);
        let id = self.prepare_operation(
            slot,
            Work::Write(Write {
                upload,
                request: description.request_id(),
                entry: description.entry(),
                offset_bytes: description.written_bytes(),
                count_bytes: bytes.len(),
                buffer_slot,
            }),
        );
        Ok((id, buffer))
    }

    /// Retires an unsubmitted/rejected write, returning its file and digest without applying bytes.
    /// Only a Preparing job from this Engine can roll back. Rejection returns the job unchanged.
    #[expect(
        clippy::result_large_err,
        reason = "Rollback returns inline resources without allocation"
    )]
    pub fn rollback<F>(
        &mut self,
        job: WriteJob<F>,
    ) -> Result<PrivateFile<F>, Rejected<WriteJob<F>>> {
        let Ok(Work::Write(write)) = self.preparing(job.id) else {
            return Err(Rejected { error: OperationError::State, owned: job });
        };

        self.return_buffer(write.buffer_slot, job.payload.buffer);
        self.release_operation(job.id);
        Ok(job.payload.private)
    }

    /// Applies matching physical results exactly once, including prefixes completed before failure.
    /// Cancellation suppresses delivery, not settlement. Invalid outcomes retain owned resources.
    #[expect(
        clippy::result_large_err,
        reason = "Rejected outcomes retain resources without allocation"
    )]
    pub fn apply<F>(
        &mut self,
        completion: WriteCompletion<F>,
    ) -> Result<AppliedWrite<F>, Rejected<WriteCompletion<F>>> {
        let (Ok(Work::Write(write)), Outcome::Write(outcome)) =
            (self.awaiting(&completion), completion.outcome)
        else {
            return Err(Rejected {
                error: OperationError::State,
                owned: completion,
            });
        };

        let delivered = match self.core.wrote(
            write.upload,
            write.offset_bytes,
            outcome.written_bytes as u64,
        ) {
            Ok(delivered) => delivered,
            Err(error) => {
                return Err(Rejected {
                    error: OperationError::Core(error),
                    owned: completion,
                });
            }
        };

        self.return_buffer(write.buffer_slot, completion.job.payload.buffer);
        self.release_operation(completion.job.id);
        Ok(AppliedWrite {
            private: completion.job.payload.private,
            outcome,
            delivered,
        })
    }

    // The job owns the only buffer assigned to this destination until rollback/application.
    fn return_buffer(&mut self, slot: usize, buffer: Box<[u8]>) {
        assert!(
            self.buffers[slot].is_none(),
            "returned buffer destination is occupied"
        );
        self.buffers[slot] = Some(buffer);
    }

    fn operation_mut(&mut self, id: OperationId) -> Option<&mut Operation> {
        self.operations
            .get_mut(id.slot)
            .filter(|operation| operation.generation == id.generation)
    }

    fn has_pending_entry(&self, entry: EntryId) -> bool {
        self.operations.iter().any(|operation| {
            operation
                .phase
                .work()
                .is_some_and(|work| work.entry() == entry)
        })
    }
}

#[cfg(test)]
#[allow(
    clippy::unwrap_used,
    reason = "Test setup and assertions fail by panicking"
)]
mod tests {
    use super::*;

    fn queue_job<P>(engine: &mut Engine, job: Job<P>) -> Job<P> {
        let mut queued = None;
        engine
            .submit(job, |job| {
                queued = Some(job);
                Submission::Accepted
            })
            .unwrap();
        queued.unwrap()
    }

    #[test]
    fn unit_guard_operation_claim_and_release_preconditions() {
        use std::panic::{AssertUnwindSafe, catch_unwind};

        let mut engine = Engine::new(Config::standard(1024), Limits::default()).unwrap();
        let upload = engine.begin_upload(kuna_core::Key::Probe, 1).unwrap();
        let job = engine
            .prepare_write(upload, PrivateFile::new(()), b"x")
            .unwrap();
        let id = job.id();
        let work = engine.operations[id.slot].phase.work().unwrap();
        let before = engine.operations();
        assert!(
            catch_unwind(AssertUnwindSafe(|| engine.prepare_operation(id.slot, work))).is_err()
        );
        assert_eq!(engine.operations(), before);

        engine.rollback(job).unwrap();
        let before = engine.operations();
        assert!(catch_unwind(AssertUnwindSafe(|| engine.release_operation(id))).is_err());
        assert_eq!(engine.operations(), before);
        let job = engine
            .prepare_write(upload, PrivateFile::new(()), b"x")
            .unwrap();
        assert_eq!(job.id().slot, id.slot);
        assert_ne!(job.id(), id);
        let before = engine.operations();
        assert!(catch_unwind(AssertUnwindSafe(|| engine.release_operation(id))).is_err());
        assert_eq!(engine.operations(), before);

        let current = job.id();
        let _queued = queue_job(&mut engine, job);
        for executing in [false, true] {
            if executing {
                engine.executing(current).unwrap();
            }
            let before = engine.operations();
            assert!(catch_unwind(AssertUnwindSafe(|| engine.release_operation(current))).is_err());
            assert_eq!(engine.operations(), before);
        }

        // Exhausted free slots must fail at claim, not wrap or overwrite their next owner.
        engine.operations[1].generation = u64::MAX;
        let before = engine.operations();
        assert!(catch_unwind(AssertUnwindSafe(|| engine.prepare_operation(1, work))).is_err());
        assert_eq!(engine.operations(), before);
    }

    #[test]
    fn unit_guard_buffer_double_return_on_write_and_read_paths() {
        use std::panic::{AssertUnwindSafe, catch_unwind};

        for apply in [false, true] {
            let mut engine = Engine::new(Config::standard(1024), Limits::default()).unwrap();
            let upload = engine.begin_upload(kuna_core::Key::Probe, 1).unwrap();
            let job = engine
                .prepare_write(upload, PrivateFile::new(()), b"x")
                .unwrap();
            // Inject the broken return destination, not a duplicate owned job.
            engine.buffers[0] = Some(vec![0; TRANSFER_BYTES].into_boxed_slice());
            let result = catch_unwind(AssertUnwindSafe(|| {
                if apply {
                    let id = job.id();
                    let job = queue_job(&mut engine, job);
                    engine.executing(id).unwrap();
                    let completion = job.execute(|_, bytes| Ok(bytes.len()));
                    engine.finished(completion.receipt()).unwrap();
                    engine.apply(completion).unwrap();
                } else {
                    engine.rollback(job).unwrap();
                }
            }));
            assert!(result.is_err(), "write apply={apply}");
            assert!(!matches!(engine.operations[0].phase, Phase::Free));

            let mut engine = Engine::new(Config::standard(1024), Limits::default()).unwrap();
            engine
                .recover_value(kuna_core::Key::Probe, 1, [0; 32])
                .unwrap();
            let job = engine
                .prepare_read::<()>(kuna_core::Key::Probe)
                .unwrap()
                .unwrap();
            let id = job.id();
            let job = queue_job(&mut engine, job);
            engine.executing(id).unwrap();
            let completion = job.open(|_| OpenResult::Opened(()));
            engine.finished(completion.receipt()).unwrap();
            let read = engine
                .apply_read(completion, &mut [])
                .unwrap()
                .read
                .unwrap();
            let job = engine.prepare_verification(read).unwrap();
            engine.buffers[0] = Some(vec![0; TRANSFER_BYTES].into_boxed_slice());
            let result = catch_unwind(AssertUnwindSafe(|| {
                if apply {
                    let id = job.id();
                    let job = queue_job(&mut engine, job);
                    engine.executing(id).unwrap();
                    let completion = job.read(|_, bytes, _| {
                        bytes.fill(0);
                        Ok(bytes.len())
                    });
                    engine.finished(completion.receipt()).unwrap();
                    engine.apply_read(completion, &mut []).unwrap();
                } else {
                    engine.rollback_read(job).unwrap();
                }
            }));
            assert!(result.is_err(), "read apply={apply}");
            assert!(!matches!(engine.operations[0].phase, Phase::Free));
        }
    }

    #[test]
    fn unit_retired_operations_reject_reads_and_eviction_without_claiming_pins_or_fences() {
        let mut engine = Engine::new(
            Config::standard(1024),
            Limits { operations_max: 1, buffers_max: 1 },
        )
        .unwrap();
        engine
            .recover_value(kuna_core::Key::Probe, 3, [7; 32])
            .unwrap();
        engine.operations[0].generation = u64::MAX;
        let before = engine.inspect(0);
        assert_eq!(
            engine.prepare_read::<()>(kuna_core::Key::Probe).err(),
            Some(OperationError::OperationsFull)
        );
        assert_eq!(
            engine.prepare_eviction(256).err(),
            Some(OperationError::OperationsFull)
        );
        assert_eq!(engine.inspect(0), before);
        let capture = engine.operations();
        assert_eq!(
            (
                capture.available,
                capture.retired,
                capture.buffers_available
            ),
            (0, 1, 1)
        );
        assert_eq!(capture.namespace_owners, [None; OPERATIONS_MAX]);
    }

    #[test]
    fn unit_limits_reject_invalid_relationships_and_bound_startup_allocations() {
        for limits in [
            Limits { operations_max: 0, buffers_max: 1 },
            Limits { operations_max: 1, buffers_max: 0 },
            Limits { operations_max: 1, buffers_max: 2 },
            Limits {
                operations_max: OPERATIONS_MAX + 1,
                buffers_max: 1,
            },
        ] {
            assert_eq!(
                Engine::new(Config::standard(1024), limits).err(),
                Some(Failure::InvalidConfig)
            );
        }

        let engine = Engine::new(Config::standard(1024), Limits::default()).unwrap();
        let snapshot = engine.operations();
        assert_eq!((snapshot.available, snapshot.buffers_available), (8, 8));
    }

    #[test]
    fn unit_rejected_write_returns_resources_without_claiming_or_wrapping_identity() {
        let mut engine = Engine::new(
            Config::standard(1024),
            Limits { operations_max: 1, buffers_max: 1 },
        )
        .unwrap();
        let upload = engine.begin_upload(kuna_core::Key::Probe, 1).unwrap();
        let (error, private) = engine
            .prepare_write(upload, PrivateFile::new(123_u32), b"xx")
            .err()
            .unwrap()
            .into_parts();
        assert_eq!(error, OperationError::Length);
        assert_eq!(*private.file(), 123);
        assert_eq!(engine.operations().available, 1);

        engine.operations[0].generation = u64::MAX;
        let (error, private) = engine
            .prepare_write(upload, private, b"x")
            .err()
            .unwrap()
            .into_parts();
        assert_eq!(error, OperationError::OperationsFull);
        assert_eq!(*private.file(), 123);
        assert_eq!(engine.operations[0].generation, u64::MAX);
        assert_eq!(engine.operations().buffers_available, 1);
        assert_eq!(engine.upload(upload).unwrap().written_bytes(), 0);
    }
}
