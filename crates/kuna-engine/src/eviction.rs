//! Bounded victim selection and owned unlink settlement on the shared operation lifecycle.
//!
//! Selection fences the victim's key without taking a reader pin. A successful unlink retains its
//! stored charge until application. Failed or unissued unlink retains the value. Lost outcomes
//! retain the credit and fence.

use kuna_core::{EntryId, Failure, Value};

use crate::{
    Engine, OperationError, Rejected,
    operation::{Completion, Job, Outcome, Work},
};

/// Selected unpinned victim facts retained until unlink and metadata application settle.
#[derive(Clone, Copy)]
pub(crate) struct Eviction {
    /// Exact entry incarnation selected for eviction.
    pub(crate) entry: EntryId,
    /// Selected value used to locate the file and retain its charge.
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
    /// Checks for credit, then examines up to `scan_max` live publications in age order.
    /// Continues the standalone traversal, restarting at the oldest when it is exhausted.
    /// A pressure admission owns the traversal exclusively and returns Busy here. With no
    /// eligible victim, an unpinned, fenced candidate returns Busy, otherwise None.
    /// Selection claims the key until rollback or application. Preparation never unlinks.
    pub fn prepare_eviction(
        &mut self,
        scan_max: usize,
    ) -> Result<Option<EvictionJob>, OperationError> {
        if self.admission.is_some() {
            return Err(OperationError::Core(Failure::Busy));
        }
        let slot = self.available_operation()?;

        if !self.core.eviction_scan_has_more() {
            self.core.start_eviction_scan();
        }
        let mut saw_conflict = false;
        for _ in 0..scan_max.min(self.core.config().entries_max) {
            if !self.core.eviction_scan_has_more() {
                break;
            }
            match self.prepare_next_eviction(slot) {
                Ok(Some(job)) => return Ok(Some(job)),
                Ok(None) => {}
                Err(Failure::Busy) => saw_conflict = true,
                Err(error) => return Err(OperationError::Core(error)),
            }
        }

        if saw_conflict {
            Err(OperationError::Core(Failure::Busy))
        } else {
            Ok(None)
        }
    }

    /// Releases unissued eviction credit/fence without discarding a value or changing its charge.
    #[expect(
        clippy::result_large_err,
        reason = "Rollback returns inline selected-value ownership without allocation"
    )]
    pub fn rollback_eviction(&mut self, job: EvictionJob) -> Result<(), Rejected<EvictionJob>> {
        if !matches!(self.preparing(job.id), Ok(Work::Eviction(_))) {
            return Err(Rejected { error: OperationError::State, owned: job });
        }

        // No unlink ran, so an uncancelled pressure attempt may continue.
        self.settle_admission_eviction(job.id, true);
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

        self.settle_admission_eviction(completion.job.id, succeeded);
        self.release_operation(completion.job.id);
        Ok(succeeded)
    }

    /// Examines the next publication for eviction without starting or restarting the traversal.
    /// The caller owns the traversal and must supply an available operation slot.
    pub(super) fn prepare_next_eviction(
        &mut self,
        slot: usize,
    ) -> Result<Option<EvictionJob>, Failure> {
        let Some(entry) = self.core.next_eviction_entry() else {
            return Ok(None);
        };
        if entry.reader_count() != 0 {
            return Ok(None);
        }
        let value = entry.value();
        if self.has_namespace_conflict(value.key()) {
            return Err(Failure::Busy);
        }

        let record = Eviction { entry: entry.id(), value };
        let id = self.prepare_operation(slot, Work::Eviction(record));
        Ok(Some(Job {
            id,
            payload: EvictionOperation { record },
        }))
    }
}
