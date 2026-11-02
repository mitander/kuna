//! One bounded pressure-admission owner. Reclaimed capacity cannot be spent by another admission.
//!
//! Reads, existing uploads and settlement remain eligible. Cancellation retains this owner while
//! its selected unlink is pending, including a lost outcome. No bytes are reserved until Core can
//! admit the complete upload. The caller supplies bounded turns and an external request deadline.

#[cfg(test)]
#[allow(
    clippy::unwrap_used,
    reason = "Test setup and assertions fail by panicking"
)]
mod tests;

use kuna_core::{Failure, Key, UploadId};
use serde::Serialize;

use crate::{Engine, EvictionJob, OperationError, OperationId};

/// One incarnation of the single pressure-admission owner, local to its Engine.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(transparent)]
pub struct AdmissionId(u64);

#[derive(Clone, Copy)]
pub(crate) struct PressureAdmission {
    pub(crate) id: AdmissionId,
    pub(crate) key: Key,
    pub(crate) body_bytes: u64,
    pub(crate) scan_remaining: usize,
    pub(crate) pending: Option<OperationId>,
    pub(crate) is_cancelled: bool,
}

/// One nonblocking admission turn. Only Evict needs physical execution before another turn.
pub enum AdmissionProgress {
    /// Core reserved the complete upload. The pressure owner is released.
    Reserved(UploadId),
    /// A selected victim owns its ordinary operation credit and key-local fence.
    Evict(EvictionJob),
    /// Yield before another bounded turn. No physical work was issued.
    Continue,
}

impl Engine {
    /// Observes the pressure owner without granting cancellation or settlement authority.
    pub fn admission_owner(&self) -> Option<AdmissionId> {
        self.admission.map(|admission| admission.id)
    }

    /// Claims the single pressure owner before destructive eviction. Checks nonreclaimable upload
    /// resources first. Other new admissions must wait until reservation or cancellation settles.
    /// Existing reads/uploads and operation settlement do not wait for this owner. No I/O occurs.
    pub fn prepare_admission(&mut self, key: Key, body_bytes: u64) -> Result<AdmissionId, Failure> {
        if self.admission.is_some() || self.has_namespace_conflict(key) {
            return Err(Failure::Busy);
        }
        self.core.check_reclamation(key, body_bytes)?;
        let generation = self
            .admission_generation
            .checked_add(1)
            .ok_or(Failure::Exhausted)?;
        let id = AdmissionId(generation);
        self.admission_generation = generation;
        self.admission = Some(PressureAdmission {
            id,
            key,
            body_bytes,
            scan_remaining: self.core.config().entries_max,
            pending: None,
            is_cancelled: false,
        });
        Ok(id)
    }

    /// Tries the full reservation, otherwise examines at most scan_max remaining pool slots and
    /// prepares at most one ordinary eviction. The whole attempt consumes at most entries_max
    /// victim-scan slots. Credit pressure consumes no scan budget. Known terminal rejection releases
    /// the owner. An outstanding unlink must settle before this method can run again.
    pub fn progress_admission(
        &mut self,
        id: AdmissionId,
        scan_max: usize,
    ) -> Result<AdmissionProgress, OperationError> {
        let Some(admission) = self.admission.filter(|admission| admission.id == id) else {
            return Err(OperationError::State);
        };
        if admission.pending.is_some() || admission.is_cancelled {
            return Err(OperationError::State);
        }
        if self.has_namespace_conflict(admission.key) {
            self.admission = None;
            return Err(OperationError::Core(Failure::Busy));
        }

        // Do not repeat Core's linear admission scans while the known byte deficit remains.
        let failure = if !self.core.upload_fits_available_bytes(admission.body_bytes) {
            Failure::Capacity
        } else {
            match self.core.begin_upload(admission.key, admission.body_bytes) {
                Ok(upload) => {
                    self.admission = None;
                    return Ok(AdmissionProgress::Reserved(upload));
                }
                Err(failure @ (Failure::Capacity | Failure::MetadataFull)) => failure,
                Err(failure) => {
                    self.admission = None;
                    return Err(OperationError::Core(failure));
                }
            }
        };
        if admission.scan_remaining == 0 {
            self.admission = None;
            return Err(OperationError::Core(failure));
        }

        // One-slot offers preserve Core's cursor and account for skipped/fenced candidates. The
        // fixed operation pool is checked before scanning, so pressure cannot burn this budget.
        self.available_operation()?;
        for _ in 0..scan_max.min(admission.scan_remaining) {
            self.admission
                .as_mut()
                .expect("validated admission")
                .scan_remaining -= 1;
            match self.prepare_eviction(1) {
                Ok(Some(job)) => {
                    self.admission
                        .as_mut()
                        .expect("validated admission")
                        .pending = Some(job.id());
                    return Ok(AdmissionProgress::Evict(job));
                }
                Ok(None) | Err(OperationError::Core(Failure::Busy)) => {}
                Err(error) => return Err(error),
            }
        }
        if self.admission.expect("validated admission").scan_remaining == 0 {
            self.admission = None;
            Err(OperationError::Core(failure))
        } else {
            Ok(AdmissionProgress::Continue)
        }
    }

    /// Cancels only the admission request. An outstanding eviction retains the pressure owner until
    /// rollback or known result application. Neither cancellation nor elapsed time settles unlink.
    pub fn cancel_admission(&mut self, id: AdmissionId) -> Result<(), OperationError> {
        let Some(admission) = self
            .admission
            .as_mut()
            .filter(|admission| admission.id == id)
        else {
            return Err(OperationError::State);
        };
        if admission.pending.is_some() {
            admission.is_cancelled = true;
        } else {
            self.admission = None;
        }
        Ok(())
    }

    /// Called only after the selected operation has rolled back or applied its physical result.
    /// A failed unlink ends the attempt without spending another victim. Unknown outcomes never
    /// reach this path, retaining the pressure owner as well as the operation's fence and credit.
    pub(super) fn settle_admission_eviction(&mut self, id: OperationId, succeeded: bool) {
        if let Some(admission) = self
            .admission
            .as_mut()
            .filter(|admission| admission.pending == Some(id))
        {
            admission.pending = None;
            if admission.is_cancelled || !succeeded {
                self.admission = None;
            }
        }
    }
}
