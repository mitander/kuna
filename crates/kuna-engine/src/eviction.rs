//! Engine scans a bounded number of entries for an eviction candidate. Selecting a file fences
//! its key without taking a reader pin.
//!
//! The file still counts against capacity until Engine applies a successful unlink result. If the
//! unlink fails or never runs, the entry stays in place. If the result is lost, Engine keeps the
//! credit and fence.

use kuna_core::{EntryDescription, EntryId, EntryState, Failure, Key};

use crate::{
    Engine, OperationError, Rejected,
    operation::{Completion, Job, Outcome, Work},
};

/// The key to unlink. Engine retains the selected entry incarnation until settlement.
pub struct EvictionOperation {
    key: Key,
}

/// A victim unlink job sharing the ordinary submission and notification lifecycle.
pub type EvictionJob = Job<EvictionOperation>;

/// A known unlink result retaining the namespace fence until application.
pub type EvictionCompletion = Completion<EvictionOperation>;

impl Job<EvictionOperation> {
    /// Executes unlink against the selected victim. False means observed failure, never ambiguity.
    pub fn evict(self, unlink: impl FnOnce(Key) -> bool) -> EvictionCompletion {
        let succeeded = unlink(self.payload.key);
        Completion {
            job: self,
            outcome: Outcome::Eviction(succeeded),
        }
    }
}

impl Engine {
    /// Checks for credit, then examines up to `scan_max` live or corrupt entries in age order.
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

    /// Prepares unlink only for the still-named corrupt incarnation. Pins and any same-key
    /// namespace operation defer cleanup to a later sweep. Does not advance the pressure scan.
    pub fn prepare_corrupt_eviction(
        &mut self,
        id: EntryId,
    ) -> Result<Option<EvictionJob>, OperationError> {
        let Some(entry) = self
            .core
            .entry(id)
            .filter(|entry| entry.state() == EntryState::Corrupt)
        else {
            return Ok(None);
        };
        let slot = self.available_operation()?;
        self.prepare_entry_eviction(slot, entry)
            .map_err(OperationError::Core)
    }

    /// Releases unissued eviction credit/fence without discarding a value or changing its charge.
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
    /// victim's stored charge. Failure retains the entry and its charge without changing visibility.
    pub fn apply_eviction(
        &mut self,
        completion: EvictionCompletion,
    ) -> Result<bool, Rejected<EvictionCompletion>> {
        let (Ok(Work::Eviction(entry)), Outcome::Eviction(succeeded)) =
            (self.awaiting(&completion), completion.outcome)
        else {
            return Err(Rejected {
                error: OperationError::State,
                owned: completion,
            });
        };

        if succeeded && let Err(error) = self.core.evicted(entry) {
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
        self.prepare_entry_eviction(slot, entry)
    }

    fn prepare_entry_eviction(
        &mut self,
        slot: usize,
        entry: EntryDescription,
    ) -> Result<Option<EvictionJob>, Failure> {
        if entry.reader_count() != 0 {
            return Ok(None);
        }
        let key = entry.value().key();
        if self.has_namespace_conflict(key) {
            return Err(Failure::Busy);
        }

        let id = self.prepare_operation(slot, Work::Eviction(entry.id()));
        Ok(Some(Job { id, payload: EvictionOperation { key } }))
    }
}
