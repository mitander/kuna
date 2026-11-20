//! Single-owner coordination of Core metadata and bounded owned disk operations.
//!
//! Credits and buffers remain unavailable through preparation, submission, execution and unapplied
//! completion. Cancellation frees the request, not its physical work. Pending read-open,
//! publication and eviction operations fence only their own key until rollback or application.
//! Private descriptor close also fences its key, subject to the ordering in [`Engine::prepare_close`].
//! A read close retains its pin, not a namespace fence. There is at most one conflict per operation
//! credit. This workspace API is not a cache SDK. There is no mutable Core escape hatch.
//!
//! Construct [`Engine`] before storage recovery or admission. Prepare an owned [`Job`], offer it
//! through [`Engine::submit`]. Executors report start before returning the result. Apply that start
//! with [`Engine::executing`] before passing the completion's [`Receipt`] to [`Engine::finished`].
//! Workers may physically finish before either notification is applied. Upload setup, publication
//! and cleanup have distinct payloads with only their valid execution method. Publication owns its
//! sealed file, while cleanup has no descriptor or file type. See [`Engine::prepare_setup`] for
//! the complete upload usage model. The operation-specific apply method settles metadata and
//! returns resources. If the executor declines the offer, retain the returned job for retry or,
//! where supported, rollback. Close jobs have no rollback path. Validation errors also return the
//! job but do not make it valid to retry. Dropping a job or completion does not roll back its credit
//! or settle its charge.
//!
//! Lifecycle owners carry targeted `#[must_use]` warnings for accidental discard, including after
//! successful unwrap or `?`. These are warnings, not linear types or proof of eventual settlement.
//! Binding a value, explicitly dropping it or hiding it in an unannotated wrapper can bypass the
//! warning. In particular, `Option` does not propagate an inner owner's annotation, so inspect
//! optional jobs and reads explicitly. Tuple results can warn for annotated elements, but ignoring
//! an element during destructuring still bypasses that warning. The caller contracts above remain
//! authoritative. Copyable identities and receipts carry no resource obligation. Payloads and raw
//! private files are not independently annotated because their job, completion or applied-result
//! envelope owns the lifecycle boundary.
//!
//! Keep jobs, completions, identities, private files and pinned reads with the Engine that created
//! or admitted them. Identities are local to an Engine, not globally unique. Executors supply known
//! physical outcomes. They must not turn a lost or ambiguous result into an observed failure.
//!
//! In this example, preparation claims a credit. Rejected submission returns the unissued job
//! without changing upload progress. Rollback releases the credit and returns the modeled file:
//!
//! ```
//! #![deny(unused_must_use)]
//! use kuna_core::{Config, Key};
//! use kuna_engine::{Engine, Limits, PrivateFile, Submission};
//!
//! let mut engine = Engine::new(Config::standard(1024), Limits::default())?;
//! let upload = engine.begin_upload(Key::Probe, 3)?;
//! let private = PrivateFile::new(Vec::<u8>::new());
//! let job = engine.prepare_write(upload, private, b"abc").unwrap();
//! let (_, job) = engine.submit(job, Submission::Rejected).unwrap_err().into_parts();
//! let private = engine.rollback_write(job).unwrap();
//!
//! // No executor wrote to this modeled file.
//! assert!(private.file().is_empty());
//! assert_eq!(engine.upload(upload).unwrap().written_bytes(), 0);
//! assert_eq!(engine.operations().available, 8);
//! # Ok::<(), Box<dyn std::error::Error>>(())
//! ```

mod admission;
mod close;
mod eviction;
pub mod inspection;
mod lifecycle;
mod metadata;
mod operation;
mod read;
mod write;

use kuna_core::{Config, Core, EntryId, Failure};
use serde::Serialize;

use self::operation::Phase;
pub use self::{
    admission::{AdmissionId, AdmissionProgress, AdmissionStart},
    close::{CloseCompletion, CloseJob, Closing},
    eviction::{EvictionCompletion, EvictionJob, EvictionOperation},
    lifecycle::{
        AppliedUpload, Cleanup, CleanupCompletion, CleanupJob, Publication, PublicationCompletion,
        PublicationJob, Published, SetupCompletion, SetupJob, SetupResult, UploadSetup,
    },
    operation::{Completion, Job, Receipt, Rejected, Submission},
    read::{
        AppliedRead, OpenResult, PinnedRead, ReadCompletion, ReadFailure, ReadJob, ReadOperation,
        ReadOutcome,
    },
    write::{
        AppliedWrite, PrivateFile, PrivateWrite, WriteCompletion, WriteFailure, WriteJob,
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
    fn unit_read_finished_rejects_impossible_progress_without_releasing_owners() {
        use crate::operation::Outcome;

        for is_open in [true, false] {
            let mut engine = Engine::new(Config::standard(1024), Limits::default()).unwrap();
            engine
                .recover_value(kuna_core::Key::Probe, 3, [0; 32])
                .unwrap();
            let job = engine
                .prepare_read::<()>(kuna_core::Key::Probe)
                .unwrap()
                .unwrap();
            let job = queue_job(&mut engine, job);
            engine.executing(job.id()).unwrap();
            let completion = job.open(|_| OpenResult::Opened(()));
            let completion = if is_open {
                completion
            } else {
                engine.finished(completion.receipt()).unwrap();
                let read = engine.apply_read(completion, &mut []).unwrap().read;
                let job = engine.prepare_verification(read).unwrap();
                let job = queue_job(&mut engine, job);
                engine.executing(job.id()).unwrap();
                job.read(|_, bytes, _| {
                    bytes.fill(0);
                    Ok(bytes.len())
                })
            };
            let before = engine.operations();
            let core_before = engine.inspect(0);
            let receipt = completion.receipt();
            let offered_bytes = if is_open { 0 } else { 3 };

            for failure in [None, Some(ReadFailure::Io)] {
                let invalid = Receipt {
                    id: receipt.id,
                    outcome: Outcome::Read(ReadOutcome { read_bytes: offered_bytes + 1, failure }),
                };
                assert_eq!(engine.finished(invalid), Err(OperationError::Length));
                assert_eq!(engine.operations(), before);
                assert_eq!(engine.inspect(0), core_before);
            }
            if !is_open {
                let incomplete = Receipt {
                    id: receipt.id,
                    outcome: Outcome::Read(ReadOutcome { read_bytes: 2, failure: None }),
                };
                assert_eq!(engine.finished(incomplete), Err(OperationError::Length));
                assert_eq!(engine.operations(), before);
                assert_eq!(engine.inspect(0), core_before);
            }

            assert!(engine.finished(receipt).unwrap());
            let read = engine.apply_read(completion, &mut []).unwrap().read;
            let job = engine.prepare_close(Closing::Read(read)).unwrap().unwrap();
            let job = queue_job(&mut engine, job);
            engine.executing(job.id()).unwrap();
            let completion = job.close();
            engine.finished(completion.receipt()).unwrap();
            engine.apply_close(completion).unwrap();
            assert_eq!(engine.operations().available, 8);
            assert_eq!(engine.operations().buffers_available, 8);
            assert_eq!(engine.readers().count(), 0);
        }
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

        engine.rollback_write(job).unwrap();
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

        // Retain issued work while challenging early release. No outcome is supplied in this test.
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
                    engine.apply_write(completion).unwrap().private
                } else {
                    engine.rollback_write(job).unwrap()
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
            let read = engine.apply_read(completion, &mut []).unwrap().read;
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
                    Some(engine.apply_read(completion, &mut []).unwrap().read)
                } else {
                    engine.rollback_read(job).unwrap()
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
    fn unit_operation_credit_query_waits_for_rollback_or_application() {
        let mut engine = Engine::new(
            Config::standard(1024),
            Limits { operations_max: 2, buffers_max: 1 },
        )
        .unwrap();

        // A retired slot before the usable one must neither count nor hide the later credit.
        engine.operations[0].generation = u64::MAX;
        let upload = engine.begin_upload(kuna_core::Key::Probe, 1).unwrap();
        assert!(engine.has_operation_credit());

        let job = engine.prepare_setup::<()>(upload).unwrap();
        assert!(!engine.has_operation_credit());
        engine.rollback_setup(job).unwrap();
        assert!(engine.has_operation_credit());

        let job = engine.prepare_setup::<()>(upload).unwrap();
        assert!(!engine.has_operation_credit());
        let job = queue_job(&mut engine, job);
        assert!(!engine.has_operation_credit());
        engine.executing(job.id()).unwrap();
        assert!(!engine.has_operation_credit());
        let completion = job.setup(|_| SetupResult::Created(PrivateFile::new(())));
        assert!(!engine.has_operation_credit());
        engine.finished(completion.receipt()).unwrap();
        assert!(!engine.has_operation_credit());
        let applied = engine.apply_setup(completion).unwrap();
        assert!(engine.has_operation_credit());

        let core_before = engine.inspect(0);
        let operations_before = engine.operations();
        assert!(engine.has_operation_credit());
        assert_eq!(engine.inspect(0), core_before);
        assert_eq!(engine.operations(), operations_before);

        let close = engine
            .prepare_close(Closing::Private(
                engine.upload(upload).unwrap().entry(),
                applied.private.unwrap(),
            ))
            .unwrap()
            .unwrap();
        let close = queue_job(&mut engine, close);
        engine.executing(close.id()).unwrap();
        let completion = close.close();
        engine.finished(completion.receipt()).unwrap();
        engine.apply_close(completion).unwrap();
        assert!(engine.has_operation_credit());
    }

    #[test]
    fn unit_operation_credit_query_excludes_retirement_not_buffer_pressure() {
        let mut engine = Engine::new(
            Config::standard(1024),
            Limits { operations_max: 2, buffers_max: 1 },
        )
        .unwrap();
        let upload = engine.begin_upload(kuna_core::Key::Probe, 1).unwrap();
        let job = engine
            .prepare_write(upload, PrivateFile::new(()), b"x")
            .unwrap();
        assert_eq!(engine.operations().buffers_available, 0);
        assert!(engine.has_operation_credit());
        engine.rollback_write(job).unwrap();

        // The last generation can be claimed once, but rollback cannot make it reusable.
        engine.operations[0].generation = u64::MAX;
        engine.operations[1].generation = u64::MAX - 1;
        assert!(engine.has_operation_credit());
        let job = engine.prepare_setup::<()>(upload).unwrap();
        assert!(!engine.has_operation_credit());
        engine.rollback_setup(job).unwrap();
        assert!(!engine.has_operation_credit());
        assert_eq!(engine.operations().retired, 2);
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
    fn unit_publication_rejection_returns_private_owner_without_claiming_credit_or_fence() {
        let mut engine = Engine::new(
            Config::standard(1024),
            Limits { operations_max: 1, buffers_max: 1 },
        )
        .unwrap();
        let incomplete = engine.begin_upload(kuna_core::Key::Probe, 1).unwrap();
        let private = PrivateFile::new(Box::new(123_u32));
        let owner = &**private.file() as *const u32;
        let (error, private) = engine
            .prepare_publication(incomplete, private)
            .err()
            .unwrap()
            .into_parts();
        assert_eq!(error, OperationError::Core(Failure::Length));
        assert_eq!(&**private.file() as *const u32, owner);
        assert_eq!(engine.operations().available, 1);
        assert_eq!(engine.operations().namespace_owners, [None; OPERATIONS_MAX]);

        let other = engine
            .begin_upload(kuna_core::Key::object(&[b'a'; 64]).unwrap(), 0)
            .unwrap();
        let occupied = engine.prepare_write(incomplete, private, b"x").unwrap();
        let private = PrivateFile::new(Box::new(456_u32));
        let owner = &**private.file() as *const u32;
        let (error, private) = engine
            .prepare_publication(other, private)
            .err()
            .unwrap()
            .into_parts();
        assert_eq!(error, OperationError::OperationsFull);
        assert_eq!(&**private.file() as *const u32, owner);
        assert_eq!(
            engine.upload(other).unwrap().state(),
            kuna_core::UploadState::Ready
        );
        assert_eq!(engine.operations().available, 0);
        assert_eq!(engine.operations().namespace_owners, [None; OPERATIONS_MAX]);

        let _ = engine.rollback_write(occupied).unwrap();
        let job = engine.prepare_publication(other, private).unwrap();
        assert_eq!(engine.operations().available, 0);
        assert!(engine.operations().namespace_owners[0].is_some());
        let private = engine.rollback_publication(job).unwrap();
        assert_eq!(&**private.file() as *const u32, owner);
        assert_eq!(engine.operations().available, 1);
        assert_eq!(engine.operations().namespace_owners, [None; OPERATIONS_MAX]);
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
