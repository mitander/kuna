//! Shared owned-job envelope and credit lifecycle for all disk work.
//!
//! Operation-specific payloads execute I/O and apply metadata. This owner handles identity,
//! submission, notification and release without freeing credits at dequeue or completion delivery.

use kuna_core::EntryId;

use crate::{
    Engine, Namespace, OperationId, Rejected, Write, WriteError, WriteOutcome, lifecycle::Lifecycle,
};

/// An operation identity and its exclusively owned execution payload. Jobs cannot be cloned.
pub struct Job<P> {
    pub(crate) id: OperationId,
    pub(crate) payload: P,
}

impl<P> Job<P> {
    /// Identifies disk work independently of reusable request and upload slots.
    pub fn id(&self) -> OperationId {
        self.id
    }
}

/// An executor's ownership decision. Rejection must return the exact offered job without issuing I/O.
pub enum Submission<J> {
    /// The executor retained the job.
    Accepted,
    /// The caller still owns this unchanged job for rollback or retry.
    Rejected(J),
}

/// A copyable physical notification, not ownership or authority to release an operation.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct Receipt {
    pub(crate) id: OperationId,
    pub(crate) outcome: Outcome,
}

/// Returned resources and a known physical outcome. Delivery alone does not release a credit.
pub struct Completion<P> {
    pub(crate) job: Job<P>,
    pub(crate) outcome: Outcome,
}

impl<P> Completion<P> {
    /// Copies the notification without duplicating resources or settlement authority.
    pub fn receipt(&self) -> Receipt {
        Receipt {
            id: self.job.id,
            outcome: self.outcome,
        }
    }
}

/// Operation-specific immutable coordination facts, separate from the executor-owned payload.
#[derive(Clone, Copy)]
pub(crate) enum Work {
    Write(Write),
    Lifecycle(Lifecycle),
}

impl Work {
    /// Identifies the charge protected by this work, even after cancellation and upload-slot reuse.
    pub(crate) fn entry(self) -> EntryId {
        match self {
            Self::Write(write) => write.entry,
            Self::Lifecycle(record) => record.entry,
        }
    }
}

/// Known physical result. A missing or ambiguous outcome cannot be represented as a failure here.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(crate) enum Outcome {
    Write(WriteOutcome),
    Lifecycle(bool),
}

/// The single credit state machine shared by write and upload-lifecycle operations.
#[derive(Clone, Copy, Default)]
pub(crate) enum Phase {
    #[default]
    Free,
    Preparing(Work),
    Queued(Work),
    Executing(Work),
    AwaitingApplication(Work, Outcome),
}

impl Phase {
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
    /// Offers an owned job without releasing its credit. Rejection restores Preparing for rollback.
    /// The callback must retain the job or return that same job without executing it inline.
    /// Accepted publication becomes noncancellable before this method returns.
    pub fn submit<P>(
        &mut self,
        job: Job<P>,
        submit: impl FnOnce(Job<P>) -> Submission<Job<P>>,
    ) -> Result<OperationId, Rejected<Job<P>>> {
        let id = job.id;
        let Some(Phase::Preparing(work)) = self.operation_mut(id).map(|operation| operation.phase)
        else {
            return Err(Rejected {
                error: WriteError::State,
                owned: job,
            });
        };
        let publication = match work {
            Work::Lifecycle(record) if record.kind == crate::LifecycleKind::Publish => {
                record.upload
            }
            _ => None,
        };
        if publication.is_some_and(|upload| {
            !self
                .core
                .upload(upload)
                .is_some_and(|upload| upload.state() == kuna_core::UploadState::Ready)
        }) {
            return Err(Rejected {
                error: WriteError::Core(kuna_core::Failure::Stale),
                owned: job,
            });
        }

        self.operations[id.slot].phase = Phase::Queued(work);
        if let Submission::Rejected(job) = submit(job) {
            if job.id == id {
                self.operations[id.slot].phase = Phase::Preparing(work);
            }
            return Err(Rejected {
                error: WriteError::Submission,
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
    pub fn executing(&mut self, id: OperationId) -> Result<(), WriteError> {
        let operation = self.operation_mut(id).ok_or(WriteError::State)?;
        let Phase::Queued(work) = operation.phase else {
            return Err(WriteError::State);
        };
        operation.phase = Phase::Executing(work);
        Ok(())
    }

    /// Records a known result without releasing its resources, credit or namespace fence.
    /// Duplicate and obsolete notifications return false. Invalid progress leaves the owner unchanged.
    pub fn finished(&mut self, receipt: Receipt) -> Result<bool, WriteError> {
        let Some(operation) = self.operation_mut(receipt.id) else {
            return Ok(false);
        };
        match operation.phase {
            Phase::Executing(work) => {
                match (work, receipt.outcome) {
                    (Work::Write(write), Outcome::Write(outcome)) => {
                        let exceeds_offered = outcome.written_bytes > write.count_bytes;
                        let incomplete_success =
                            outcome.failure.is_none() && outcome.written_bytes != write.count_bytes;
                        if exceeds_offered || incomplete_success {
                            return Err(WriteError::Length);
                        }
                    }
                    (Work::Lifecycle(_), Outcome::Lifecycle(_)) => {}
                    _ => return Err(WriteError::State),
                }
                operation.phase = Phase::AwaitingApplication(work, receipt.outcome);
                Ok(true)
            }
            Phase::Free | Phase::AwaitingApplication(_, _) => Ok(false),
            Phase::Preparing(_) | Phase::Queued(_) => Err(WriteError::State),
        }
    }

    /// Finds an available nonretired credit without mutating the pool.
    pub(super) fn available_operation(&self) -> Result<usize, WriteError> {
        self.operations
            .iter()
            .position(|operation| {
                matches!(operation.phase, Phase::Free) && operation.generation < u64::MAX
            })
            .ok_or(WriteError::OperationsFull)
    }

    /// Claims the previously checked free slot before transferring a payload to its job.
    pub(super) fn prepare_operation(&mut self, slot: usize, work: Work) -> OperationId {
        let operation = &mut self.operations[slot];
        operation.generation += 1;
        operation.phase = Phase::Preparing(work);
        OperationId {
            slot,
            generation: operation.generation,
        }
    }

    /// Checks unissued ownership. The operation-specific owner restores resources before release.
    pub(super) fn preparing(&mut self, id: OperationId) -> Result<Work, WriteError> {
        match self.operation_mut(id).map(|operation| operation.phase) {
            Some(Phase::Preparing(work)) => Ok(work),
            _ => Err(WriteError::State),
        }
    }

    /// Checks that this completion's exact physical outcome is awaiting metadata application.
    pub(super) fn awaiting<P>(&mut self, completion: &Completion<P>) -> Result<Work, WriteError> {
        match self
            .operation_mut(completion.job.id)
            .map(|operation| operation.phase)
        {
            Some(Phase::AwaitingApplication(work, outcome)) if outcome == completion.outcome => {
                Ok(work)
            }
            _ => Err(WriteError::State),
        }
    }

    /// Releases a validated, rolled-back or fully applied operation and its namespace fence.
    pub(super) fn release_operation(&mut self, id: OperationId) {
        self.operations[id.slot].phase = Phase::Free;
        if self.namespace == Some(Namespace::Publication(id)) {
            self.namespace = None;
        }
    }
}
