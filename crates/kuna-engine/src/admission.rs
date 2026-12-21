//! Only one upload can reclaim space at a time. Otherwise a smaller upload could take the space
//! just freed for a larger one. Reads, existing uploads and completion processing can continue.
//!
//! The caller limits each scan and enforces the request deadline. Core reserves no bytes until the
//! whole upload fits. If the request is cancelled with an unlink pending, new uploads still wait
//! until Engine rolls back the unlink or applies its result. A lost result keeps the claim active.

use kuna_core::{Failure, Key, UploadId};
use serde::Serialize;

use crate::{Engine, EvictionJob, OperationError, OperationId};

/// One incarnation of the single pressure-admission owner, local to its Engine.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(transparent)]
pub struct AdmissionId(u64);

/// Exclusive claim on reclamation, not a reservation for the upload's bytes.
/// Cancellation releases the claim immediately only if no victim is pending. Otherwise the
/// cancelled owner remains in place until the matching unlink is rolled back or applied.
#[derive(Clone, Copy)]
pub(super) struct PressureAdmission {
    /// Identity used to advance or cancel this claim.
    pub(super) id: AdmissionId,
    /// Object key awaiting reservation.
    pub(super) key: Key,
    /// Full requested payload length, excluding the envelope.
    pub(super) body_bytes: u64,
    /// Pool visits left in this reclamation attempt.
    pub(super) scan_remaining: usize,
    /// Victim unlink awaiting rollback or application, if one was selected.
    pub(super) pending: Option<OperationId>,
    /// Suppresses reservation while retaining any outstanding victim ownership.
    pub(super) is_cancelled: bool,
}

/// The initial decision for a new upload that permits reclamation.
#[derive(Debug, Eq, PartialEq)]
pub enum AdmissionStart {
    /// Core reserved the full upload. The caller now owns its setup and cancellation.
    Reserved(UploadId),
    /// Another admission owns reclamation. Retry without claiming any resources.
    WaitForPressure,
    /// This attempt owns reclamation. Advance or cancel it by this identity.
    Reclaim(AdmissionId),
}

/// Result of one nonblocking admission turn.
pub enum AdmissionProgress {
    /// Core reserved the complete upload. The pressure owner is released.
    Reserved(UploadId),
    /// The victim holds a credit and key-local fence. Before another turn, roll back the unissued
    /// job or apply its completion.
    Evict(EvictionJob),
    /// Yield before another bounded turn. No physical work was issued.
    Continue,
}

impl Engine {
    /// Observes the pressure owner without granting cancellation or settlement authority.
    pub fn admission_owner(&self) -> Option<AdmissionId> {
        self.admission.map(|admission| admission.id)
    }

    /// Checks whether a new upload can wait before trying reservation or reclamation. Excludes
    /// namespace conflicts and failures eviction cannot fix. This neither claims capacity nor
    /// bypasses another pressure owner. In either case use [`Self::begin_admission`] for the
    /// actual decision, including rejection precedence and diagnostics.
    pub fn can_defer_admission(&self, key: Key, body_bytes: u64) -> bool {
        !self.has_namespace_conflict(key) && self.core.check_reclamation(key, body_bytes).is_ok()
    }

    /// Tries full reservation or claims bounded reclamation if eviction can help. Waiting behind
    /// an existing pressure owner leaves diagnostics and resources untouched. Without such an
    /// owner, a same-key conflict is rejected, not deferred. No victim is selected here.
    /// Use [`Engine::begin_upload`] to reserve without permitting eviction.
    pub fn begin_admission(
        &mut self,
        key: Key,
        body_bytes: u64,
    ) -> Result<AdmissionStart, Failure> {
        if self.admission.is_some() {
            return Ok(AdmissionStart::WaitForPressure);
        }
        match self.begin_upload(key, body_bytes) {
            Ok(upload) => return Ok(AdmissionStart::Reserved(upload)),
            Err(Failure::Capacity | Failure::MetadataFull) => {}
            Err(failure) => return Err(failure),
        }

        self.core.check_reclamation(key, body_bytes)?;
        let generation = self
            .admission_generation
            .checked_add(1)
            .ok_or(Failure::Exhausted)?;
        let id = AdmissionId(generation);

        self.admission_generation = generation;
        self.core.start_eviction_scan();
        self.admission = Some(PressureAdmission {
            id,
            key,
            body_bytes,
            scan_remaining: self.core.config().entries_max,
            pending: None,
            is_cancelled: false,
        });
        Ok(AdmissionStart::Reclaim(id))
    }

    /// Tries the full reservation, otherwise visits at most `scan_max` live or corrupt entries and
    /// prepares at most one ordinary eviction. The attempt stops at the end of publication
    /// order or after `entries_max` visits, whichever comes first. Credit pressure consumes no scan
    /// budget. Known terminal rejection releases the owner. An outstanding unlink must settle before
    /// this method can run again.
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
        let reservation_failure = if !self.core.upload_fits_available_bytes(admission.body_bytes) {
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

        if admission.scan_remaining == 0 || !self.core.eviction_scan_has_more() {
            self.admission = None;
            return Err(OperationError::Core(reservation_failure));
        }
        let slot = self.available_operation()?;

        // A pinned or fenced publication still consumes one visit, but credit pressure does not.
        for _ in 0..scan_max.min(admission.scan_remaining) {
            if !self.core.eviction_scan_has_more() {
                break;
            }
            self.admission
                .as_mut()
                .expect("validated admission")
                .scan_remaining -= 1;
            match self.prepare_next_eviction(slot) {
                Ok(Some(job)) => {
                    self.admission
                        .as_mut()
                        .expect("validated admission")
                        .pending = Some(job.id());
                    return Ok(AdmissionProgress::Evict(job));
                }
                Ok(None) | Err(Failure::Busy) => {}
                Err(error) => return Err(OperationError::Core(error)),
            }
        }

        if self.admission.expect("validated admission").scan_remaining == 0
            || !self.core.eviction_scan_has_more()
        {
            self.admission = None;
            Err(OperationError::Core(reservation_failure))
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
    pub(super) fn settle_admission_eviction(&mut self, id: OperationId, can_continue: bool) {
        if let Some(admission) = self
            .admission
            .as_mut()
            .filter(|admission| admission.pending == Some(id))
        {
            admission.pending = None;
            if admission.is_cancelled || !can_continue {
                self.admission = None;
            }
        }
    }
}

#[cfg(test)]
mod tests;
