//! Every disk job has an operation ID and holds a credit from preparation until rollback or
//! application of its result. Neither dequeuing the job nor reporting completion frees the credit.
//!
//! This module checks identities and tracks submission and notifications. Each kind of job defines
//! how to perform its I/O and apply the result to metadata.

use kuna_core::{EntryId, Key};

use crate::{
    Engine, OperationError, OperationId, WriteOutcome,
    lifecycle::{Lifecycle, UploadKind},
    write::Write,
};

/// Resources returned when preparation, submission, rollback or application is rejected.
/// The caller retains the value and must not infer that a pending operation was settled.
///
/// Extract and handle the returned owner even when only the rejection was expected:
///
/// ```compile_fail
/// #![deny(unused_must_use)]
/// use kuna_core::UploadId;
/// use kuna_engine::{Engine, PrivateFile};
/// fn discard(engine: &mut Engine, upload: UploadId, private: PrivateFile<()>) {
///     engine.prepare_write(upload, private, b"x").err().unwrap();
/// }
/// ```
#[must_use = "recover the returned owner for retry or retirement, dropping a rejection does not settle it"]
pub struct Rejected<T> {
    /// Reason the transition could not accept the owner.
    pub(crate) error: OperationError,
    /// Ownership returned without transferring it to the attempted transition.
    pub(crate) owned: T,
}

impl<T> std::fmt::Debug for Rejected<T> {
    fn fmt(&self, output: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        // Errors may be logged. Owned files, buffers and payloads must stay out of diagnostics.
        std::fmt::Debug::fmt(&self.error, output)
    }
}

impl<T> Rejected<T> {
    /// Returns the rejection and the unchanged owned input for explicit retry or retirement.
    pub fn into_parts(self) -> (OperationError, T) {
        (self.error, self.owned)
    }
}

/// An operation identity and its exclusively owned execution payload. Jobs cannot be cloned.
/// Submit, notify, roll back and apply only through the Engine that prepared this job. Dropping it
/// does not release the Engine's credit, buffer accounting, pin or namespace fence.
///
/// Handling the outer Result is not enough. Successful unwrap and `?` still return an owned job:
///
/// ```compile_fail
/// #![deny(unused_must_use)]
/// use kuna_core::UploadId;
/// use kuna_engine::Engine;
/// fn discard(engine: &mut Engine, upload: UploadId) {
///     engine.prepare_setup::<()>(upload).unwrap();
/// }
/// ```
///
/// ```compile_fail
/// #![deny(unused_must_use)]
/// use kuna_core::UploadId;
/// use kuna_engine::{Engine, OperationError};
/// fn discard(engine: &mut Engine, upload: UploadId) -> Result<(), OperationError> {
///     engine.prepare_setup::<()>(upload)?;
///     Ok(())
/// }
/// ```
#[must_use = "submit or roll back the job through its Engine, dropping it does not release its Engine credit"]
pub struct Job<P> {
    /// Operation incarnation used for submission and notification.
    pub(crate) id: OperationId,
    /// Resources and inputs consumed by execution or returned by rollback.
    pub(crate) payload: P,
}

impl<P> Job<P> {
    /// Identifies disk work independently of reusable request and upload slots.
    pub fn id(&self) -> OperationId {
        self.id
    }
}

/// Executor acceptance or rejection. Rejection must return the exact offered job without I/O.
///
/// ```compile_fail
/// #![deny(unused_must_use)]
/// use kuna_engine::{SetupJob, Submission};
/// fn discard(job: SetupJob<()>) {
///     Submission::Rejected(job);
/// }
/// ```
#[must_use = "handle submission rejection by retaining or rolling back the job, dropping it does not settle it"]
pub enum Submission<J> {
    /// The executor retained the job.
    Accepted,
    /// The caller retains the unchanged job for retry. For jobs other than close, the caller
    /// can also roll back.
    Rejected(J),
}

/// A copyable notification for the originating Engine, not authority to release an operation.
/// Applying the result requires the owned completion, not a receipt.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct Receipt {
    /// Operation incarnation the worker reports.
    pub(crate) id: OperationId,
    /// Copyable outcome checked again against the owned completion.
    pub(crate) outcome: Outcome,
}

/// Returned resources and a known physical outcome. Delivery alone does not release a credit.
///
/// Execution returns an owner that must reach metadata application:
///
/// ```compile_fail
/// #![deny(unused_must_use)]
/// use kuna_engine::CleanupJob;
/// fn discard(job: CleanupJob) {
///     job.cleanup(|_| true);
/// }
/// ```
///
/// Even closing a publication descriptor leaves its completion awaiting application:
///
/// ```compile_fail
/// #![deny(unused_must_use)]
/// use kuna_engine::PublicationCompletion;
/// fn discard(completion: PublicationCompletion<()>) {
///     completion.close_publication_file();
/// }
/// ```
#[must_use = "notify and apply the completion through its Engine, dropping it does not settle the operation"]
pub struct Completion<P> {
    /// Issued operation and any resources it still owns.
    pub(crate) job: Job<P>,
    /// Observed physical result awaiting application.
    pub(crate) outcome: Outcome,
}

impl<P> Completion<P> {
    /// Copies the notification without duplicating resources or settlement authority.
    pub fn receipt(&self) -> Receipt {
        Receipt { id: self.job.id, outcome: self.outcome }
    }
}

/// Coordinator state kept apart from the executor's payload so the owner can still cancel
/// read delivery while the job runs.
#[derive(Clone, Copy)]
pub(crate) enum Work {
    /// Private write with a claimed transfer buffer.
    Write(Write),
    /// Upload setup, publication, or private cleanup.
    Lifecycle(Lifecycle),
    /// Pinned open or chunk read.
    Read(crate::read::ReadWork),
    /// Exact victim entry whose key stays fenced until rollback or application.
    Eviction(EntryId),
    /// Descriptor retirement before pin or fence release.
    Close(crate::close::CloseWork),
}

impl Work {
    /// The pending operation itself owns same-key exclusion through rollback or application.
    /// Setup, private writes, private unlink and already-open read chunks do not fence the key.
    /// Private descriptor close fences it. Read close retains only its pin.
    pub(crate) fn fences_namespace(self) -> bool {
        matches!(self, Self::Lifecycle(record) if record.kind == UploadKind::Publish)
            || matches!(self, Self::Read(record) if matches!(record.kind, crate::read::ReadKind::Open))
            || matches!(self, Self::Eviction(_))
            || matches!(self, Self::Close(record) if record.reader.is_none())
    }

    /// Identifies the charge protected by this work, even after cancellation and upload-slot reuse.
    pub(crate) fn entry(self) -> EntryId {
        match self {
            Self::Write(write) => write.entry,
            Self::Lifecycle(record) => record.entry,
            Self::Read(record) => record.entry,
            Self::Eviction(entry) => entry,
            Self::Close(record) => record.entry,
        }
    }
}

/// Known physical result. A missing or ambiguous outcome cannot be represented as a failure here.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(crate) enum Outcome {
    /// Successful write prefix and any terminal write failure.
    Write(WriteOutcome),
    /// Known result of setup, publication, or cleanup.
    Lifecycle(bool),
    /// Read progress and any terminal read failure.
    Read(crate::ReadOutcome),
    /// Whether the selected victim was successfully removed.
    Eviction(bool),
    /// Descriptor closure completed.
    Close,
}

/// The single credit state machine shared by writes, reads and namespace lifecycles.
#[derive(Clone, Copy, Default)]
pub(crate) enum Phase {
    #[default]
    /// No work owned. An exhausted generation may still prevent reuse.
    Free,
    /// Prepared but not accepted by an executor.
    Preparing(Work),
    /// Accepted by the executor, with no start recorded yet.
    Queued(Work),
    /// Start recorded, with no known completion recorded yet.
    Executing(Work),
    /// Result recorded, with its credit and resources still held.
    AwaitingApplication(Work, Outcome),
}

impl Phase {
    /// Updates pending delivery facts without transferring physical ownership or releasing credits.
    pub(crate) fn work_mut(&mut self) -> Option<&mut Work> {
        match self {
            Self::Free => None,
            Self::Preparing(work)
            | Self::Queued(work)
            | Self::Executing(work)
            | Self::AwaitingApplication(work, _) => Some(work),
        }
    }

    /// Copies pending facts without granting physical-resource ownership.
    pub(crate) fn work(self) -> Option<Work> {
        match self {
            Self::Free => None,
            Self::Preparing(work)
            | Self::Queued(work)
            | Self::Executing(work)
            | Self::AwaitingApplication(work, _) => Some(work),
        }
    }
}

impl Engine {
    /// Offers an owned job without releasing its credit. If the executor returns the offered job,
    /// its credit goes back to Preparing. Validation errors return the job without changing the
    /// operation record or calling the executor.
    /// The callback must retain the job or return that same job without executing it inline.
    /// Accepted publication becomes noncancellable before this method returns. A worker can start
    /// before the callback returns, but preparation already fences its key and the exclusive Engine
    /// borrow prevents cancellation or result application until acceptance is fully recorded.
    pub fn submit<P>(
        &mut self,
        job: Job<P>,
        submit: impl FnOnce(Job<P>) -> Submission<Job<P>>,
    ) -> Result<OperationId, Rejected<Job<P>>> {
        let id = job.id;
        let Some(Phase::Preparing(work)) = self.operation_mut(id).map(|operation| operation.phase)
        else {
            return Err(Rejected { error: OperationError::State, owned: job });
        };
        let publication = match work {
            Work::Lifecycle(record) if record.kind == UploadKind::Publish => record.upload,
            _ => None,
        };
        if publication.is_some_and(|upload| {
            !self
                .core
                .upload(upload)
                .is_some_and(|upload| upload.state() == kuna_core::UploadState::Ready)
        }) {
            return Err(Rejected {
                error: OperationError::Core(kuna_core::Failure::Stale),
                owned: job,
            });
        }

        self.operations[id.slot].phase = Phase::Queued(work);
        if let Submission::Rejected(job) = submit(job) {
            if job.id == id {
                self.operations[id.slot].phase = Phase::Preparing(work);
            }
            return Err(Rejected {
                error: OperationError::Submission,
                owned: job,
            });
        }
        if let Some(upload) = publication {
            self.core
                .start_publish(upload)
                .expect("prepared publication remains ready under the namespace fence");
        }
        Ok(id)
    }

    /// Applies a start notification. Dequeue returns neither the credit nor any transfer buffer.
    pub fn executing(&mut self, id: OperationId) -> Result<(), OperationError> {
        let operation = self.operation_mut(id).ok_or(OperationError::State)?;
        let Phase::Queued(work) = operation.phase else {
            return Err(OperationError::State);
        };

        operation.phase = Phase::Executing(work);
        Ok(())
    }

    /// Records a known result without releasing its resources, credit or namespace fence.
    /// Duplicate or obsolete notifications return false. Invalid progress leaves the owner intact.
    pub fn finished(&mut self, receipt: Receipt) -> Result<bool, OperationError> {
        let Some(operation) = self.operation_mut(receipt.id) else {
            return Ok(false);
        };
        let work = match operation.phase {
            Phase::Executing(work) => work,
            Phase::Free | Phase::AwaitingApplication(_, _) => return Ok(false),
            Phase::Preparing(_) | Phase::Queued(_) => return Err(OperationError::State),
        };

        match (work, receipt.outcome) {
            (Work::Write(write), Outcome::Write(outcome)) => {
                let exceeds_offered = outcome.written_bytes > write.count_bytes;
                let incomplete_success =
                    outcome.failure.is_none() && outcome.written_bytes != write.count_bytes;
                if exceeds_offered || incomplete_success {
                    return Err(OperationError::Length);
                }
            }
            (Work::Lifecycle(_), Outcome::Lifecycle(_)) => {}
            (Work::Eviction(_), Outcome::Eviction(_)) => {}
            (Work::Close(_), Outcome::Close) => {}
            (Work::Read(read), Outcome::Read(outcome)) => {
                let count_bytes = match read.kind {
                    crate::read::ReadKind::Open => 0,
                    crate::read::ReadKind::Chunk { count_bytes, .. } => count_bytes,
                };
                if outcome.read_bytes > count_bytes
                    || (outcome.failure.is_none() && outcome.read_bytes != count_bytes)
                {
                    return Err(OperationError::Length);
                }
            }
            _ => return Err(OperationError::State),
        }

        operation.phase = Phase::AwaitingApplication(work, receipt.outcome);
        Ok(true)
    }

    /// Reports whether a pending operation fences this key. Polling can defer an open or
    /// publication while fenced, but preparation must still check for conflicts. Scans at most
    /// `operations_max` records, each retaining its entry incarnation until settlement.
    pub fn has_namespace_conflict(&self, key: Key) -> bool {
        self.operations.iter().any(|operation| {
            let Some(work) = operation
                .phase
                .work()
                .filter(|work| work.fences_namespace())
            else {
                return false;
            };
            self.core
                .entry(work.entry())
                .expect("pending namespace owner retains its entry")
                .value()
                .key()
                == key
        })
    }

    /// Reports whether a nonretired operation credit is free, without reserving it or building
    /// an inspection snapshot. Scans at most `operations_max` records. Buffer availability is
    /// independent, and every preparation must still claim its own resources.
    pub fn has_operation_credit(&self) -> bool {
        self.available_operation().is_ok()
    }

    /// Finds an available nonretired credit without mutating the pool.
    pub(super) fn available_operation(&self) -> Result<usize, OperationError> {
        self.operations
            .iter()
            .position(|operation| {
                matches!(operation.phase, Phase::Free) && operation.generation < u64::MAX
            })
            .ok_or(OperationError::OperationsFull)
    }

    /// Claims a slot returned by `available_operation`, with no intervening claim of that slot.
    /// The free slot must have a generation below u64::MAX. Transfers its credit to the new job.
    pub(super) fn prepare_operation(&mut self, slot: usize, work: Work) -> OperationId {
        let operation = &mut self.operations[slot];
        assert!(
            matches!(operation.phase, Phase::Free),
            "claimed operation slot is not free"
        );
        assert!(
            operation.generation < u64::MAX,
            "claimed operation generation is exhausted"
        );
        operation.generation += 1;
        operation.phase = Phase::Preparing(work);
        OperationId { slot, generation: operation.generation }
    }

    /// Checks unissued ownership. The operation-specific owner restores resources before release.
    pub(super) fn preparing(&mut self, id: OperationId) -> Result<Work, OperationError> {
        match self.operation_mut(id).map(|operation| operation.phase) {
            Some(Phase::Preparing(work)) => Ok(work),
            _ => Err(OperationError::State),
        }
    }

    /// Checks that this completion's exact physical outcome is awaiting metadata application.
    pub(super) fn awaiting<P>(
        &mut self,
        completion: &Completion<P>,
    ) -> Result<Work, OperationError> {
        match self
            .operation_mut(completion.job.id)
            .map(|operation| operation.phase)
        {
            Some(Phase::AwaitingApplication(work, outcome)) if outcome == completion.outcome => {
                Ok(work)
            }
            _ => Err(OperationError::State),
        }
    }

    /// Releases a validated, rolled-back or fully applied operation and its namespace fence.
    /// Call only from a validated rollback/application path, after restoring any transfer buffer.
    /// This does not close descriptors or release read pins. The caller must finish that settlement
    /// before returning control to the adapter. A physical result alone is not enough to call this.
    pub(super) fn release_operation(&mut self, id: OperationId) {
        let operation = &mut self.operations[id.slot];
        assert_eq!(
            operation.generation, id.generation,
            "released operation generation differs"
        );
        assert!(
            matches!(
                operation.phase,
                Phase::Preparing(_) | Phase::AwaitingApplication(_, _)
            ),
            "released operation is not rolled back or applied"
        );
        operation.phase = Phase::Free;
    }
}
