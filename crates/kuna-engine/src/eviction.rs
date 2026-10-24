//! Bounded victim selection and owned unlink settlement on the shared operation lifecycle.
//!
//! Selection pins the namespace, not a reader. Successful unlink retains its stored charge until
//! application. Failed or unissued unlink retains the value. Lost outcomes retain credit and fence.

use kuna_core::{EntryId, Failure, Value};

use crate::{
    Engine, Namespace, OperationError, Rejected,
    operation::{Completion, Job, Outcome, Work},
};

/// Selected unpinned victim facts retained until unlink and metadata application settle.
#[derive(Clone, Copy)]
pub(crate) struct Eviction {
    pub(crate) entry: EntryId,
    pub(crate) value: Value,
}

/// Immutable victim facts owned through unlink and metadata application.
pub struct EvictionOperation {
    record: Eviction,
}

/// A victim unlink job sharing the ordinary submission and notification lifecycle.
pub type EvictionJob = Job<EvictionOperation>;

/// A known unlink result retaining the namespace fence until application.
pub type EvictionCompletion = Completion<EvictionOperation>;

impl Job<EvictionOperation> {
    /// Executes unlink against the selected victim. False means observed failure, never ambiguity.
    pub fn evict(self, unlink: impl FnOnce(Value) -> bool) -> EvictionCompletion {
        let succeeded = unlink(self.payload.record.value);
        Completion {
            job: self,
            outcome: Outcome::Eviction(succeeded),
        }
    }
}

impl Engine {
    /// Checks credit availability, then scans at most `scan_max` entries for one unpinned live victim.
    /// A selected victim claims the credit and namespace fence until rollback or application.
    /// No victim returns `None`. Conflicts and exhaustion perform no scan or unlink.
    pub fn prepare_eviction(
        &mut self,
        scan_max: usize,
    ) -> Result<Option<EvictionJob>, OperationError> {
        if self.namespace.is_some() {
            return Err(OperationError::Core(Failure::Busy));
        }
        let slot = self.available_operation()?;

        let Some(entry) = self.core.eviction_candidate(scan_max) else {
            return Ok(None);
        };
        let value = self
            .core
            .entry(entry)
            .expect("selected live victim")
            .value();
        let record = Eviction { entry, value };
        let id = self.prepare_operation(slot, Work::Eviction(record));
        self.namespace = Some(Namespace::Eviction(id));
        Ok(Some(Job {
            id,
            payload: EvictionOperation { record },
        }))
    }

    /// Releases unissued eviction credit/fence without discarding a value or changing its charge.
    #[expect(
        clippy::result_large_err,
        reason = "Rollback returns inline selected-value ownership without allocation"
    )]
    pub fn rollback_eviction(&mut self, job: EvictionJob) -> Result<(), Rejected<EvictionJob>> {
        if !matches!(self.preparing(job.id), Ok(Work::Eviction(_))) {
            return Err(Rejected {
                error: OperationError::State,
                owned: job,
            });
        }

        self.release_operation(job.id);
        Ok(())
    }

    /// Applies an observed unlink result before releasing credit/fence. Success alone reclaims the
    /// victim's stored charge. Failure retains the visible value for a later healthy attempt.
    #[expect(
        clippy::result_large_err,
        reason = "Rejected outcomes retain inline victim facts without allocation"
    )]
    pub fn apply_eviction(
        &mut self,
        completion: EvictionCompletion,
    ) -> Result<bool, Rejected<EvictionCompletion>> {
        let (Ok(Work::Eviction(record)), Outcome::Eviction(succeeded)) =
            (self.awaiting(&completion), completion.outcome)
        else {
            return Err(Rejected {
                error: OperationError::State,
                owned: completion,
            });
        };

        if succeeded && let Err(error) = self.core.evicted(record.entry) {
            return Err(Rejected {
                error: OperationError::Core(error),
                owned: completion,
            });
        }

        self.release_operation(completion.job.id);
        Ok(succeeded)
    }
}
