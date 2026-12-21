//! A large PUT needs space from both initial values. A smaller PUT would fit after the first
//! eviction but has to wait until reclamation ends. Readers can still pin a candidate until Engine
//! fences its key for eviction.

use kuna_core::Failure;
use kuna_engine::{AdmissionProgress, AdmissionStart, OperationError, inspection::OperationPhase};

use super::{
    Admission, COMPETITOR_BODY_BYTES, EXPECTED_ENVELOPE_BYTES, Error, EvictionOwner, History,
    INITIAL_VALUE_COUNT, MODEL_CONFIG, PRESSURE_BODY_BYTES, PendingUnlink, Value, key_for, require,
    submit_job,
};

const OWNER_KEY: u8 = 6;
const COMPETITOR_KEY: u8 = 7;

impl History {
    /// Starts reclamation before any generated writes, without reserving an upload or file.
    pub(super) fn begin_pressure(&mut self) -> Result<bool, Error> {
        let AdmissionStart::Reclaim(id) = self
            .execution
            .state
            .begin_admission(key_for(OWNER_KEY), PRESSURE_BODY_BYTES)?
        else {
            return Err(Error::Check("expected pressure admission"));
        };
        self.model.admission = Some(Admission {
            id,
            visits: 0,
            unlink: None,
            cancelled: false,
        });
        Ok(true)
    }

    /// Advances just one observable stage. The worker's result stays owned across cancellation.
    pub(super) fn advance_admission(&mut self) -> Result<bool, Error> {
        let mut admission = self
            .model
            .admission
            .ok_or(Error::Check("missing pressure intent"))?;
        let Some(mut unlink) = admission.unlink else {
            return self.visit_candidate(admission);
        };
        let index = usize::from(unlink.key_index);
        match unlink.phase {
            OperationPhase::Queued => {
                let Some(EvictionOwner::Job(job)) = self.execution.eviction.take() else {
                    return Err(Error::Check("missing eviction job"));
                };
                self.execution.state.executing(job.id())?;
                let completion = job.evict(|key| {
                    let Some(slot) = (0..=1u8).find(|&slot| key_for(slot) == key) else {
                        return false;
                    };
                    self.execution.namespace[usize::from(slot)].take().is_some()
                });
                self.execution.eviction = Some(EvictionOwner::Completion(completion));
                self.model.disk[index] = None;
                unlink.phase = OperationPhase::Executing;
            }
            OperationPhase::Executing => {
                let Some(EvictionOwner::Completion(result)) = &self.execution.eviction else {
                    return Err(Error::Check("missing eviction result"));
                };
                require(
                    self.execution.state.finished(result.receipt())?,
                    "eviction notification",
                )?;
                unlink.phase = OperationPhase::AwaitingApplication;
                if admission.cancelled {
                    self.expect_competitor_wait()?;
                }
            }
            OperationPhase::AwaitingApplication => {
                #[cfg(test)]
                if let Some(attempts) = &mut self.suppressed_eviction_attempts {
                    *attempts += 1;
                    return Ok(false);
                }
                let Some(EvictionOwner::Completion(result)) = self.execution.eviction.take() else {
                    return Err(Error::Check("missing notified eviction"));
                };
                let succeeded = self
                    .execution
                    .state
                    .apply_eviction(result)
                    .map_err(|rejected| rejected.into_parts().0)?;
                require(succeeded, "pressure unlink failed")?;
                self.model.live[index] = None;
                admission.unlink = None;
                self.model.admission = (!admission.cancelled).then_some(admission);
                if admission.cancelled {
                    let AdmissionStart::Reserved(upload) = self
                        .execution
                        .state
                        .begin_admission(key_for(COMPETITOR_KEY), COMPETITOR_BODY_BYTES)?
                    else {
                        return Err(Error::Check("competitor still blocked after application"));
                    };
                    self.setup_upload(
                        0,
                        upload,
                        COMPETITOR_KEY,
                        Value {
                            version: 4,
                            body_bytes: COMPETITOR_BODY_BYTES,
                        },
                    )?;
                    self.result
                        .semantic_coverage
                        .competitor_waited_for_cancelled_unlink += 1;
                }
                return Ok(true);
            }
            OperationPhase::Preparing => return Err(Error::Check("unsubmitted pressure eviction")),
        }
        admission.unlink = Some(unlink);
        self.model.admission = Some(admission);
        Ok(true)
    }

    fn visit_candidate(&mut self, mut admission: Admission) -> Result<bool, Error> {
        // One visit per turn. The fixture published 0 then 1. Capture the incarnation by that
        // known key before selection, never from the job or Engine's eviction record.
        let key_index = admission.visits;
        if usize::from(key_index) == INITIAL_VALUE_COUNT {
            let progress = self.execution.state.progress_admission(admission.id, 1);
            self.model.admission = None;
            if self.model.live.iter().all(Option::is_none) {
                let AdmissionProgress::Reserved(upload) = progress? else {
                    return Err(Error::Check("pressure reservation after two unlinks"));
                };
                self.setup_upload(
                    0,
                    upload,
                    OWNER_KEY,
                    Value {
                        version: 3,
                        body_bytes: PRESSURE_BODY_BYTES,
                    },
                )?;
            } else {
                require(
                    matches!(progress, Err(OperationError::Core(Failure::Capacity))),
                    "skipped pressure victim",
                )?;
            }
            return Ok(true);
        }

        let entry = self.execution.state.lookup(key_for(key_index));
        let pinned = self
            .model
            .pinned
            .iter()
            .flatten()
            .any(|pin| pin.key_index == key_index);
        admission.visits += 1;
        match self.execution.state.progress_admission(admission.id, 1) {
            Ok(AdmissionProgress::Evict(job)) if !pinned => {
                admission.unlink = Some(PendingUnlink {
                    operation: job.id(),
                    entry: entry.ok_or(Error::Check("missing pressure victim"))?,
                    key_index,
                    phase: OperationPhase::Queued,
                });
                self.execution.eviction = Some(EvictionOwner::Job(submit_job(
                    &mut self.execution.state,
                    job,
                )?));
            }
            Ok(AdmissionProgress::Continue) if pinned && key_index == 0 => {}
            Err(OperationError::Core(Failure::Capacity)) if pinned && key_index == 1 => {
                self.model.admission = None;
                return Ok(true);
            }
            _ => return Err(Error::Check("unexpected pressure victim selection")),
        }
        self.model.admission = Some(admission);
        Ok(true)
    }

    /// Only the second successful unlink qualifies, and only before Engine receives the result.
    pub(super) fn cancel_admission(&mut self) -> Result<bool, Error> {
        let Some(admission) = &mut self.model.admission else {
            return Ok(false);
        };
        if admission.cancelled
            || self.model.live[0].is_some()
            || !matches!(
                admission.unlink,
                Some(PendingUnlink {
                    key_index: 1,
                    phase: OperationPhase::Executing,
                    ..
                })
            )
        {
            return Ok(false);
        }
        self.execution.state.cancel_admission(admission.id)?;
        admission.cancelled = true;
        self.expect_competitor_wait()?;
        Ok(true)
    }

    fn expect_competitor_wait(&mut self) -> Result<(), Error> {
        // A refusal is only interesting when the first unlink alone made the competitor fit.
        let remaining = self.model.live[1].ok_or(Error::Check("second victim released early"))?;
        let stored = remaining.body_bytes + EXPECTED_ENVELOPE_BYTES;
        let competitor = COMPETITOR_BODY_BYTES + EXPECTED_ENVELOPE_BYTES;
        let owner = PRESSURE_BODY_BYTES + EXPECTED_ENVELOPE_BYTES;
        require(
            stored + competitor <= MODEL_CONFIG.disk_bytes_max
                && stored + owner > MODEL_CONFIG.disk_bytes_max
                && self.model.pending.iter().all(Option::is_none),
            "competitor must fit before application",
        )?;
        require(
            self.execution
                .state
                .begin_admission(key_for(COMPETITOR_KEY), COMPETITOR_BODY_BYTES)?
                == AdmissionStart::WaitForPressure,
            "competitor spent reclaimed capacity early",
        )
    }

    /// Checks the physical owner separately from the operation credit in Engine's snapshot.
    pub(super) fn check_eviction_owner(&self) -> Result<(), Error> {
        let expected = self.model.admission.and_then(|admission| admission.unlink);
        let matches = match (expected, &self.execution.eviction) {
            (None, None) => true,
            (Some(unlink), Some(EvictionOwner::Job(job))) => {
                unlink.phase == OperationPhase::Queued && job.id() == unlink.operation
            }
            (Some(unlink), Some(EvictionOwner::Completion(_))) => matches!(
                unlink.phase,
                OperationPhase::Executing | OperationPhase::AwaitingApplication
            ),
            _ => false,
        };
        require(matches, "eviction resource owner")
    }
}

#[cfg(test)]
mod tests {
    use kuna_engine::inspection::NamespaceOwner;

    use super::super::{RESTART_INTERVAL_EVENTS, Random, reproduction, run};
    use super::*;

    // Scheduler v7 seed 16 cancels between execution and notification of the second unlink.
    fn prefix(events: u32) -> History {
        reproduction::before(16, events, || {
            let mut history = History::new(16, events).unwrap();
            let mut random = Random(16);
            for index in 0..events {
                history.advance(&mut random, index).unwrap();
            }
            history
        })
        .unwrap()
    }

    #[test]
    fn sim_generated_pressure_rejects_early_release_before_and_after_notification() {
        for (events, phase) in
            [(40, OperationPhase::Executing), (42, OperationPhase::AwaitingApplication)]
        {
            let mut history = prefix(events);
            let admission = history.model.admission.unwrap();
            assert!(admission.cancelled);
            let victim = admission.unlink.unwrap();
            assert_eq!(victim.key_index, 1);
            assert_eq!(victim.phase, phase);
            assert!(history.execution.namespace.iter().all(Option::is_none));
            let state = &mut history.execution.state;
            assert_eq!(state.lookup(key_for(1)), Some(victim.entry));
            assert_eq!(state.inspect(0).stored_bytes, 80);
            assert_eq!(state.inspect(0).reserved_bytes, 0);
            assert_eq!(
                state.prepare_read::<()>(key_for(1)).err(),
                Some(OperationError::Core(Failure::Busy))
            );

            let capture = state.operations();
            let mut released = capture;
            released.pressure_admission = None;
            assert!(matches!(
                history.model.check_operations(&released),
                Err(Error::Check("pressure admission owner"))
            ));

            let mut unfenced = capture;
            let fence = unfenced
                .namespace_owners
                .iter_mut()
                .find(|owner| **owner == Some(NamespaceOwner::Eviction(victim.operation)))
                .unwrap();
            *fence = None;
            assert!(matches!(
                history.model.check_operations(&unfenced),
                Err(Error::Check("eviction namespace owner"))
            ));

            let mut returned = capture;
            returned.available += 1;
            if phase == OperationPhase::Executing {
                returned.executing -= 1;
            } else {
                returned.awaiting_application -= 1;
            }
            assert!(matches!(
                history.model.check_operations(&returned),
                Err(Error::Check("operation credit owners"))
            ));

            let completion = history.execution.eviction.take();
            assert!(matches!(
                history.check(),
                Err(Error::Check("eviction resource owner"))
            ));
            history.execution.eviction = completion;
            history.settle().unwrap();
        }
    }

    #[test]
    fn sim_generated_pressure_requires_application_and_excludes_tail_from_witness() {
        let mut history = prefix(47);
        history.suppressed_eviction_attempts = Some(0);
        assert!(matches!(
            history.settle(),
            Err(Error::Check("settlement event allowance exhausted"))
        ));
        assert!(history.suppressed_eviction_attempts.take().unwrap() > 0);
        assert!(history.model.admission.unwrap().cancelled);
        assert_eq!(history.execution.state.operations().awaiting_application, 1);
        history.check().unwrap();
        history.settle().unwrap();

        for (events, expected) in [(47, 0), (48, 1)] {
            let result = run(16, events).unwrap();
            assert_eq!(
                result
                    .semantic_coverage
                    .competitor_waited_for_cancelled_unlink,
                expected
            );
        }
        let admitted = prefix(48);
        let state = &admitted.execution.state;
        assert_eq!(state.inspect(0).reserved_bytes, 368);
        assert_eq!(state.inspect(0).stored_bytes, 0);
        assert!(state.admission_owner().is_none());
    }

    #[test]
    fn sim_generated_pressure_restart_keeps_only_physical_values() {
        for (events, stored) in [(20, 80), (40, 0), (42, 0)] {
            let mut history = prefix(events);
            assert!(history.model.admission.unwrap().unlink.is_some());
            assert!(history.restart(RESTART_INTERVAL_EVENTS).unwrap());
            history.check_settled().unwrap();
            assert_eq!(history.execution.state.inspect(0).stored_bytes, stored);
            history.settle().unwrap();
        }
    }
}
