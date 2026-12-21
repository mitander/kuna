//! A competing upload may already fit while an eviction is pending. Try it before and after the
//! unlink notification to check that it waits until Engine applies the result.

use kuna_core::Config;

use super::*;
use crate::{Closing, Job, Limits, OpenResult, Submission};

fn key(index: u8) -> Key {
    Key::object(&[b'0' + index; 64]).unwrap()
}

fn full() -> Engine {
    let mut engine = Engine::new(
        Config {
            entries_max: 8,
            uploads_max: 2,
            readers_max: 8,
            disk_bytes_max: 294,
        },
        Limits::default(),
    )
    .unwrap();
    for index in 0..6 {
        engine.recover_value(key(index), 1, [index; 32]).unwrap();
    }
    engine
}

fn issue<P>(engine: &mut Engine, job: Job<P>) -> Job<P> {
    let mut issued = None;
    let id = engine
        .submit(job, |job| {
            issued = Some(job);
            Submission::Accepted
        })
        .unwrap();
    engine.executing(id).unwrap();
    issued.unwrap()
}

fn start_pressure(engine: &mut Engine, key: Key, body_bytes: u64) -> AdmissionId {
    match engine.begin_admission(key, body_bytes).unwrap() {
        AdmissionStart::Reclaim(id) => id,
        other => panic!("expected reclamation, got {other:?}"),
    }
}

fn victim(engine: &mut Engine, owner: AdmissionId, scan_max: usize) -> EvictionJob {
    match engine.progress_admission(owner, scan_max).unwrap() {
        AdmissionProgress::Evict(job) => job,
        _ => panic!("pressure must select the expected victim"),
    }
}

#[test]
fn unit_deferral_checks_eligibility_without_claiming_reclamation_or_recording_rejections() {
    let mut engine = full();
    let open = engine.prepare_read::<()>(key(0)).unwrap().unwrap();
    let core = engine.inspect(0);
    let operations = engine.operations();
    assert!(!engine.can_defer_admission(key(0), 1));
    assert!(!engine.can_defer_admission(key(6), 247));
    assert!(engine.can_defer_admission(key(6), 246));
    assert_eq!(engine.inspect(0), core);
    assert_eq!(engine.operations(), operations);
    engine.rollback_read(open).unwrap();

    let mut engine = Engine::new(Config::standard(100_000_000), Limits::default()).unwrap();
    assert!(!engine.can_defer_admission(key(0), 67_108_865));
    assert!(engine.can_defer_admission(key(0), 67_108_864));
    let upload = engine.begin_upload(key(0), 1).unwrap();
    assert!(!engine.can_defer_admission(key(0), 0));
    engine.cancel_upload(upload).unwrap();
}

#[test]
fn unit_admission_reserves_immediately_and_rejects_a_same_key_conflict() {
    let mut engine = Engine::new(Config::standard(100), Limits::default()).unwrap();
    let AdmissionStart::Reserved(upload) = engine.begin_admission(key(0), 2).unwrap() else {
        panic!("the upload fits without reclamation");
    };
    assert!(engine.upload(upload).is_some());
    assert_eq!(engine.inspect(0).reserved_bytes, 50);
    assert_eq!(engine.begin_admission(key(0), 1), Err(Failure::Busy));
    assert!(engine.admission_owner().is_none());
    assert_eq!(engine.operations().available, 8);
    assert_eq!(engine.inspect(0).reserved_bytes, 50);
    assert_eq!(engine.inspect(0).stored_bytes, 0);
}

#[test]
fn unit_admission_rejects_an_impossible_charge_without_claiming_pressure() {
    let mut engine = full();
    let mut without_eviction = full();

    // The full charge is 295 bytes. Even evicting all six values would recover only 294.
    assert_eq!(
        without_eviction.begin_upload(key(6), 247),
        Err(Failure::Capacity)
    );
    let before = engine.operations();
    assert_eq!(engine.begin_admission(key(6), 247), Err(Failure::Capacity));
    assert_eq!(engine.inspect(0), without_eviction.inspect(0));
    assert_eq!(engine.operations(), before);
    assert!(engine.admission_owner().is_none());
    assert_eq!(engine.inspect(0).stored_bytes, 294);
    assert!((0..6).all(|index| engine.lookup(key(index)).is_some()));
}

#[test]
fn unit_admission_waits_behind_pressure_even_when_the_key_is_fenced() {
    let mut engine = full();
    let open = engine.prepare_read::<()>(key(0)).unwrap().unwrap();
    let owner = start_pressure(&mut engine, key(6), 98);
    let core_before = engine.inspect(0);
    let operations_before = engine.operations();

    assert_eq!(
        engine.begin_admission(key(0), 1),
        Ok(AdmissionStart::WaitForPressure)
    );
    assert_eq!(engine.inspect(0), core_before);
    assert_eq!(engine.operations(), operations_before);

    engine.cancel_admission(owner).unwrap();
    assert_eq!(engine.begin_admission(key(0), 1), Err(Failure::Busy));
    assert_eq!(engine.inspect(0), core_before);
    assert!(engine.admission_owner().is_none());
    engine.rollback_read(open).unwrap();
}

#[test]
fn unit_admission_does_not_reclaim_when_the_upload_pool_is_full() {
    let mut engine = Engine::new(
        Config { uploads_max: 1, ..Config::standard(98) },
        Limits::default(),
    )
    .unwrap();
    engine.recover_value(key(0), 1, [7; 32]).unwrap();
    let live = engine.lookup(key(0)).unwrap();
    engine.begin_upload(key(1), 1).unwrap();
    let core_before = engine.inspect(0);
    let operations_before = engine.operations();

    // A third 49-byte charge would fit after eviction, but eviction cannot free an upload slot.
    assert!(!engine.can_defer_admission(key(2), 1));
    assert_eq!(engine.begin_admission(key(2), 1), Err(Failure::UploadsFull));
    let after = engine.inspect(0);
    assert_eq!(after.stored_bytes, 49);
    assert_eq!(after.reserved_bytes, 49);
    assert_eq!(after.event_position, core_before.event_position + 1);
    assert_eq!(
        after.admission_rejection_count,
        core_before.admission_rejection_count + 1
    );
    assert_eq!(after.last_admission_failure, Some(Failure::Capacity));
    assert_eq!(after.entries, core_before.entries);
    assert_eq!(after.uploads, core_before.uploads);
    assert_eq!(engine.lookup(key(0)), Some(live));
    assert_eq!(engine.operations(), operations_before);
}

#[test]
fn unit_pressure_evicts_older_unpinned_value_before_a_reused_slot() {
    let mut engine = Engine::new(
        Config { entries_max: 4, ..Config::standard(1024) },
        Limits::default(),
    )
    .unwrap();
    for index in [0, 1, 2, 0, 3] {
        engine.recover_value(key(index), 1, [index; 32]).unwrap();
    }

    // Replacement of 0 freed a low slot for the newest value, 3. Pin the oldest remaining
    // publication, 1, and admit a new value with one visit per turn.
    let open = engine.prepare_read(key(1)).unwrap().unwrap();
    let completion = issue(&mut engine, open).open(|_| OpenResult::Opened(()));
    engine.finished(completion.receipt()).unwrap();
    let pin = engine.apply_read(completion, &mut []).unwrap().read;

    // The byte budget has room, but all four entry slots are occupied.
    let owner = start_pressure(&mut engine, key(4), 1);
    assert!(matches!(
        engine.progress_admission(owner, 1).unwrap(),
        AdmissionProgress::Continue
    ));
    assert_eq!(
        engine.prepare_eviction(4).err(),
        Some(OperationError::Core(Failure::Busy))
    );
    let job = victim(&mut engine, owner, 1);
    let completion = issue(&mut engine, job).evict(|victim| {
        assert_eq!(victim, key(2));
        true
    });
    engine.finished(completion.receipt()).unwrap();
    assert!(engine.apply_eviction(completion).unwrap());
    let AdmissionProgress::Reserved(upload) = engine.progress_admission(owner, 1).unwrap() else {
        panic!("one victim must permit the full reservation")
    };
    assert_eq!(engine.inspect(0).reserved_bytes, 49);
    assert_eq!(engine.inspect(0).stored_bytes, 147);
    let kept = engine.lookup(key(3)).unwrap();
    assert_eq!(engine.entry(kept).unwrap().value().digest(), [3; 32]);
    assert!(engine.lookup(key(1)).is_some());
    assert!(engine.lookup(key(2)).is_none());

    let job = engine.prepare_close(Closing::Read(pin)).unwrap().unwrap();
    let completion = issue(&mut engine, job).close();
    engine.finished(completion.receipt()).unwrap();
    engine.apply_close(completion).unwrap();
    let entry = engine.cancel_upload(upload).unwrap();
    let job = engine.prepare_cleanup(entry).unwrap();
    let completion = issue(&mut engine, job).cleanup(|_| true);
    engine.finished(completion.receipt()).unwrap();
    assert!(engine.apply_cleanup(completion).unwrap());
}

#[test]
fn unit_pressure_admission_reclaims_multiple_values_without_losing_capacity_to_competitors() {
    let mut engine = full();
    assert_eq!(engine.begin_upload(key(6), 98), Err(Failure::Capacity));
    assert!(engine.admission_owner().is_none());
    let owner = start_pressure(&mut engine, key(6), 98);
    let core_before = engine.inspect(0);
    let operations_before = engine.operations();
    assert_eq!(
        engine.begin_admission(key(7), 0),
        Ok(AdmissionStart::WaitForPressure)
    );
    assert_eq!(engine.inspect(0), core_before);
    assert_eq!(engine.operations(), operations_before);
    assert_eq!(engine.begin_upload(key(7), 0), Err(Failure::Busy));

    // Six literal (1 + 48)-byte values fill 294 bytes. A 146-byte reservation needs three
    // victims, not one. Expected charges do not use the candidate's envelope constant.
    for (index, stored_before, stored_after, remaining) in
        [(0, 294, 245, 7), (1, 245, 196, 6), (2, 196, 147, 5)]
    {
        let job = victim(&mut engine, owner, 1);
        let operation = job.id();
        let job = issue(&mut engine, job);
        let completion = job.evict(|victim| {
            assert_eq!(victim, key(index));
            true
        });

        assert_eq!(engine.inspect(0).stored_bytes, stored_before);
        assert_eq!(
            engine.operations().pressure_admission.unwrap().pending,
            Some(operation)
        );
        assert_eq!(
            engine
                .operations()
                .pressure_admission
                .unwrap()
                .scan_remaining,
            remaining
        );
        assert_eq!(engine.begin_upload(key(7), 0), Err(Failure::Busy));
        assert_eq!(engine.operations().available, 7);
        assert_eq!(engine.operations().buffers_available, 8);

        engine.finished(completion.receipt()).unwrap();
        assert!(engine.apply_eviction(completion).unwrap());
        assert_eq!(engine.inspect(0).stored_bytes, stored_after);
        assert_eq!(engine.admission_owner(), Some(owner));
    }

    let AdmissionProgress::Reserved(upload) = engine.progress_admission(owner, 1).unwrap() else {
        panic!("three victims must permit the full reservation")
    };
    assert_eq!(engine.inspect(0).reserved_bytes, 146);
    assert_eq!(engine.inspect(0).stored_bytes, 147);
    assert!(engine.admission_owner().is_none());
    assert_eq!(engine.operations().available, 8);
    assert_eq!(
        engine
            .entry(engine.upload(upload).unwrap().entry())
            .unwrap()
            .value()
            .body_bytes(),
        98
    );
}

#[test]
fn unit_competitor_waits_for_second_unlink_application_after_cancellation() {
    let mut engine = full();
    let owner = start_pressure(&mut engine, key(6), 50);
    let first = victim(&mut engine, owner, 1);
    let completion = issue(&mut engine, first).evict(|victim| {
        assert_eq!(victim, key(0));
        true
    });
    engine.finished(completion.receipt()).unwrap();
    assert!(engine.apply_eviction(completion).unwrap());

    // The first unlink freed all 49 bytes the competitor needs. The owner needs 98.
    assert_eq!(engine.inspect(0).stored_bytes, 245);
    let second = victim(&mut engine, owner, 1);
    let completion = issue(&mut engine, second).evict(|victim| {
        assert_eq!(victim, key(1));
        true
    });
    engine.cancel_admission(owner).unwrap();
    let compete = |engine: &mut Engine| engine.begin_admission(key(7), 1).unwrap();
    assert_eq!(compete(&mut engine), AdmissionStart::WaitForPressure);

    assert!(engine.finished(completion.receipt()).unwrap());
    assert_eq!(compete(&mut engine), AdmissionStart::WaitForPressure);
    assert_eq!(engine.inspect(0).stored_bytes, 245);
    assert!(engine.apply_eviction(completion).unwrap());
    assert!(matches!(compete(&mut engine), AdmissionStart::Reserved(_)));
    assert_eq!(engine.inspect(0).reserved_bytes, 49);
    assert_eq!(engine.inspect(0).stored_bytes, 196);

    for index in 0..6 {
        let live = engine.lookup(key(index)).and_then(|id| engine.entry(id));
        assert_eq!(
            live.map(|e| e.value().digest()),
            (index >= 2).then_some([index; 32])
        );
    }
}

#[test]
fn unit_pressure_scan_budget_and_credit_exhaustion_do_not_turn_into_unbounded_retry() {
    let mut engine = full();
    let mut pins = Vec::new();
    for index in 0..6 {
        let job = engine.prepare_read(key(index)).unwrap().unwrap();
        let job = issue(&mut engine, job);
        let completion = job.open(|_| OpenResult::Opened(()));
        engine.finished(completion.receipt()).unwrap();
        pins.push(engine.apply_read(completion, &mut []).unwrap().read);
    }
    let owner = start_pressure(&mut engine, key(6), 98);

    // Only the six live entries are visited. The two free slots do not prolong failure.
    for remaining in (3..8).rev() {
        assert!(matches!(
            engine.progress_admission(owner, 1).unwrap(),
            AdmissionProgress::Continue
        ));
        assert_eq!(
            engine
                .operations()
                .pressure_admission
                .unwrap()
                .scan_remaining,
            remaining
        );
        assert_eq!(engine.inspect(0).stored_bytes, 294);
        assert_eq!(engine.operations().available, 8);
    }
    assert_eq!(
        engine.progress_admission(owner, 1).err(),
        Some(OperationError::Core(Failure::Capacity))
    );
    assert!(engine.admission_owner().is_none());
    for pin in pins {
        let job = engine.prepare_close(Closing::Read(pin)).unwrap().unwrap();
        let job = issue(&mut engine, job);
        let completion = job.close();
        engine.finished(completion.receipt()).unwrap();
        engine.apply_close(completion).unwrap();
    }

    // A separate small pool makes every credit occupied without claiming a second admission pool.
    let mut small = Engine::new(
        Config {
            entries_max: 2,
            uploads_max: 1,
            readers_max: 1,
            disk_bytes_max: 49,
        },
        Limits { operations_max: 1, buffers_max: 1 },
    )
    .unwrap();
    small.recover_value(key(0), 1, [0; 32]).unwrap();
    let owner = start_pressure(&mut small, key(1), 1);
    let open = small.prepare_read::<()>(key(0)).unwrap().unwrap();
    assert_eq!(
        small.progress_admission(owner, 2).err(),
        Some(OperationError::OperationsFull)
    );
    assert_eq!(
        small
            .operations()
            .pressure_admission
            .unwrap()
            .scan_remaining,
        2
    );
    small.rollback_read(open).unwrap();
    small.cancel_admission(owner).unwrap();
}

#[test]
fn unit_cancelled_and_unknown_pressure_evictions_retain_the_owner_until_settlement() {
    for known_outcome in [None, Some(false), Some(true)] {
        let mut engine = full();
        let owner = start_pressure(&mut engine, key(6), 98);
        let job = victim(&mut engine, owner, 1);
        let job = issue(&mut engine, job);
        let completion = job.evict(|_| known_outcome.unwrap_or(true));

        engine.cancel_admission(owner).unwrap();
        assert!(engine.operations().pressure_admission.unwrap().is_cancelled);
        assert_eq!(engine.admission_owner(), Some(owner));
        assert_eq!(engine.begin_upload(key(7), 0), Err(Failure::Busy));
        assert_eq!(engine.inspect(0).stored_bytes, 294);

        if let Some(succeeded) = known_outcome {
            engine.finished(completion.receipt()).unwrap();
            assert_eq!(engine.admission_owner(), Some(owner));

            assert_eq!(engine.apply_eviction(completion).unwrap(), succeeded);
            assert!(engine.admission_owner().is_none());
            assert_eq!(
                engine.inspect(0).stored_bytes,
                if succeeded { 245 } else { 294 }
            );
            assert_eq!(engine.operations().available, 8);
        } else {
            // The simulated unlink succeeded, but Engine never receives its completion.
            let _undelivered = completion;
            assert_eq!(engine.admission_owner(), Some(owner));
            assert_eq!(engine.operations().available, 7);
            assert_eq!(engine.inspect(0).stored_bytes, 294);
        }
    }
}

#[test]
fn unit_pressure_rollback_and_stale_cancellation_cannot_release_another_owner() {
    let mut engine = full();
    let old = start_pressure(&mut engine, key(6), 98);
    let job = victim(&mut engine, old, 1);
    let (_, job) = engine
        .submit(job, Submission::Rejected)
        .unwrap_err()
        .into_parts();
    engine.cancel_admission(old).unwrap();
    assert_eq!(engine.admission_owner(), Some(old));
    engine.rollback_eviction(job).unwrap();
    assert!(engine.admission_owner().is_none());
    assert_eq!(engine.inspect(0).stored_bytes, 294);
    let current = start_pressure(&mut engine, key(6), 98);
    assert_ne!(current, old);
    let before = engine.operations();
    assert_eq!(engine.cancel_admission(old), Err(OperationError::State));
    assert_eq!(engine.operations(), before);
    assert_eq!(engine.admission_owner(), Some(current));
    engine.cancel_admission(current).unwrap();
    engine.admission_generation = u64::MAX;
    assert_eq!(engine.begin_admission(key(6), 98), Err(Failure::Exhausted));
    assert!(engine.admission_owner().is_none());
}
