use super::*;
use crate::{Closing, Job, Limits, OpenResult, Submission};
use kuna_core::Config;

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

fn victim(engine: &mut Engine, owner: AdmissionId, scan_max: usize) -> EvictionJob {
    match engine.progress_admission(owner, scan_max).unwrap() {
        AdmissionProgress::Evict(job) => job,
        _ => panic!("pressure must select the expected victim"),
    }
}

#[test]
fn unit_pressure_evicts_older_unpinned_value_before_a_reused_slot() {
    let mut engine = Engine::new(
        Config { entries_max: 4, ..Config::standard(196) },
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

    let owner = engine.prepare_admission(key(4), 1).unwrap();
    assert!(matches!(
        engine.progress_admission(owner, 1).unwrap(),
        AdmissionProgress::Continue
    ));
    assert_eq!(
        engine.prepare_eviction(4).err(),
        Some(OperationError::Core(Failure::Busy))
    );
    let job = victim(&mut engine, owner, 1);
    let completion = issue(&mut engine, job).evict(|value| {
        assert_eq!(value.key(), key(2));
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
    let owner = engine.prepare_admission(key(6), 98).unwrap();
    assert_eq!(engine.prepare_admission(key(7), 0), Err(Failure::Busy));
    assert_eq!(engine.begin_upload(key(7), 0), Err(Failure::Busy));

    // Six literal (1 + 48)-byte values fill 294 bytes. A 146-byte reservation needs three
    // victims, not one. Expected charges do not use the candidate's envelope constant.
    for (index, stored_before, stored_after, remaining) in
        [(0, 294, 245, 7), (1, 245, 196, 6), (2, 196, 147, 5)]
    {
        let job = victim(&mut engine, owner, 1);
        let operation = job.id();
        let job = issue(&mut engine, job);
        let completion = job.evict(|value| {
            assert_eq!(value.key(), key(index));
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
    let owner = engine.prepare_admission(key(6), 98).unwrap();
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
    let owner = small.prepare_admission(key(1), 1).unwrap();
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
        let owner = engine.prepare_admission(key(6), 98).unwrap();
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
    let old = engine.prepare_admission(key(6), 98).unwrap();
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
    let current = engine.prepare_admission(key(6), 98).unwrap();
    assert_ne!(current, old);
    let before = engine.operations();
    assert_eq!(engine.cancel_admission(old), Err(OperationError::State));
    assert_eq!(engine.operations(), before);
    assert_eq!(engine.admission_owner(), Some(current));
    engine.cancel_admission(current).unwrap();
    engine.admission_generation = u64::MAX;
    assert_eq!(
        engine.prepare_admission(key(6), 98),
        Err(Failure::Exhausted)
    );
    assert!(engine.admission_owner().is_none());
}
