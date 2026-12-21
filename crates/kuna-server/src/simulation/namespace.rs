//! Hold an open, publication or eviction in progress and check which keys Engine still lets other
//! jobs use. Each test tracks the expected fences independently of Engine's inspection records.

use std::io::Write as _;

use kuna_core::{EntryState, Key, UploadId, UploadState};
use kuna_engine::{
    Engine, OpenResult, OperationId, PrivateFile, Submission,
    inspection::{EngineSnapshot, NamespaceOwner},
};

use super::{
    operations::{audit_core_records, cleanup, key_for, setup, submit_job},
    *,
};

fn written(state: &mut Engine, key: Key, body: &[u8]) -> (UploadId, PrivateFile<ModelFile>) {
    let upload = state.begin_upload(key, body.len() as u64).unwrap();
    let private = setup(state, upload).unwrap();
    let job = state.prepare_write(upload, private, body).unwrap();
    let job = submit_job(state, job).unwrap();
    state.executing(job.id()).unwrap();
    let completion = job.execute(|file, bytes| file.write(bytes));
    state.finished(completion.receipt()).unwrap();
    let applied = state.apply_write(completion).unwrap();
    assert!(applied.delivered);
    assert_eq!(applied.outcome.written_bytes(), body.len());
    (upload, applied.private)
}

fn check_conflicts(capture: &EngineSnapshot, expected: &[NamespaceOwner]) -> Result<(), Error> {
    require(
        capture.namespace_owners.iter().flatten().count() == expected.len()
            && expected
                .iter()
                .all(|owner| capture.namespace_owners.contains(&Some(*owner))),
        "key-local conflict owners",
    )
}

fn assert_open_conflict(state: &mut Engine, key: Key) {
    assert_eq!(
        state.prepare_read::<ModelFile>(key).err(),
        Some(OperationError::Core(Failure::Busy))
    );
    assert_eq!(state.begin_upload(key, 1), Err(Failure::Busy));
}

#[test]
fn sim_conflicts_share_the_sixteen_operation_bound_without_another_pool() {
    let mut state = Engine::new(
        Config {
            disk_bytes_max: 4096,
            entries_max: 17,
            uploads_max: 1,
            readers_max: 17,
        },
        Limits { operations_max: 16, buffers_max: 1 },
    )
    .unwrap();
    state.recover_value(Key::Probe, 0, [0; 32]).unwrap();
    for index in 0..16 {
        let key = Key::object(&[b"0123456789abcdef"[index]; 64]).unwrap();
        state.recover_value(key, 0, [0; 32]).unwrap();
    }
    let mut jobs = Vec::new();
    let mut owners = Vec::new();
    for index in 0..16 {
        let key = Key::object(&[b"0123456789abcdef"[index]; 64]).unwrap();
        let job = state.prepare_read::<()>(key).unwrap().unwrap();
        owners.push(NamespaceOwner::ReadOpen(job.id()));
        jobs.push(job);
    }
    check_conflicts(&state.operations(), &owners).unwrap();
    assert_eq!(state.operations().available, 0);
    assert_eq!(state.operations().buffers_available, 1);
    assert_eq!(
        state.prepare_read::<()>(Key::Probe).err(),
        Some(OperationError::OperationsFull)
    );
    assert_eq!(state.readers().count(), 16);
    for job in jobs {
        state.rollback_read(job).unwrap();
    }
    check_conflicts(&state.operations(), &[]).unwrap();
    assert_eq!(state.operations().available, 16);
    assert_eq!(state.readers().count(), 0);
}

#[test]
fn sim_cancelled_open_orders_same_key_publication_while_another_publication_applies() {
    let mut state = Engine::new(MODEL_CONFIG, MODEL_ENGINE_LIMITS).unwrap();
    state.recover_value(key_for(0), 3, [1; 32]).unwrap();
    state.recover_value(key_for(1), 3, [2; 32]).unwrap();
    let old_a = state.lookup(key_for(0)).unwrap();
    let (upload_a, private_a) = written(&mut state, key_for(0), b"a");

    let open = state.prepare_read(key_for(0)).unwrap().unwrap();
    let reader = open.reader();
    let open_id = open.id();
    let open = submit_job(&mut state, open).unwrap();
    state.executing(open_id).unwrap();
    let open_result_a = open.open(|_| OpenResult::Opened(ModelFile::new(b"aaa".to_vec())));
    state.cancel_read(reader).unwrap();

    let (error, private_a) = state
        .prepare_publication(upload_a, private_a)
        .err()
        .unwrap()
        .into_parts();
    assert_eq!(error, OperationError::Core(Failure::Busy));
    assert_eq!(
        state.upload(upload_a).unwrap().state(),
        UploadState::Receiving
    );
    assert_eq!(private_a.file().get_ref(), b"a");

    // B can admit and execute a replacement while A's physical open result is held.
    let (upload_b, private_b) = written(&mut state, key_for(1), b"bbb");
    let publication = state.prepare_publication(upload_b, private_b).unwrap();
    let publication_id = publication.id();
    let publication = submit_job(&mut state, publication).unwrap();
    state.executing(publication_id).unwrap();
    let publication_result_b = publication.publish(|file, _, value| {
        assert_eq!(value.key(), key_for(1));
        assert_eq!(file.get_ref(), b"bbb");
        true
    });
    let owners = [NamespaceOwner::ReadOpen(open_id), NamespaceOwner::Publication(publication_id)];
    check_conflicts(&state.operations(), &owners).unwrap();
    assert_eq!(state.operations().available, 2);
    assert_eq!(state.entry(old_a).unwrap().reader_count(), 1);
    assert_open_conflict(&mut state, key_for(0));
    assert_open_conflict(&mut state, key_for(1));
    assert_eq!(state.cancel_upload(upload_b), Err(Failure::State));

    let mut forged = state.operations();
    forged.namespace_owners.fill(None);
    forged.namespace_owners[0] = Some(NamespaceOwner::Publication(publication_id));
    forged.namespace_owners[1] = Some(NamespaceOwner::ReadOpen(publication_id));
    assert!(check_conflicts(&forged, &owners).is_err());

    state.finished(publication_result_b.receipt()).unwrap();
    let applied_b = state.apply_publication(publication_result_b).unwrap();
    drop(applied_b.private);
    check_conflicts(&state.operations(), &[NamespaceOwner::ReadOpen(open_id)]).unwrap();
    assert_eq!(
        (
            state.inspect(0).reserved_bytes,
            state.inspect(0).stored_bytes
        ),
        (49, 102)
    );
    let read_b = state
        .prepare_read::<ModelFile>(key_for(1))
        .unwrap()
        .unwrap();
    state.rollback_read(read_b).unwrap();

    // Applying cancelled A releases its conflict, not its pin. Close application releases the pin.
    state.finished(open_result_a.receipt()).unwrap();
    let read = state.apply_read(open_result_a, &mut []).unwrap().read;
    assert_eq!(state.entry(old_a).unwrap().reader_count(), 1);
    super::operations::close_model_read(&mut state, read).unwrap();
    assert_eq!(state.entry(old_a).unwrap().reader_count(), 0);

    let publication = state.prepare_publication(upload_a, private_a).unwrap();
    let (_, publication) = state
        .submit(publication, Submission::Rejected)
        .unwrap_err()
        .into_parts();
    drop(state.rollback_publication(publication).unwrap());
    let garbage = state.cancel_upload(upload_a).unwrap();
    cleanup(&mut state, garbage).unwrap();
    check_conflicts(&state.operations(), &[]).unwrap();
    assert_eq!(state.operations().available, 4);
    audit_core_records(&state).unwrap();
}

#[test]
fn sim_victim_selection_skips_pending_keys_and_unknown_outcomes_retain_only_their_conflicts() {
    let config = Config { entries_max: 6, ..MODEL_CONFIG };
    let mut state = Engine::new(config, MODEL_ENGINE_LIMITS).unwrap();
    for index in 0..3 {
        state.recover_value(key_for(index), 3, [index; 32]).unwrap();
    }
    let entry_b = state.lookup(key_for(1)).unwrap();
    let entry_c = state.lookup(key_for(2)).unwrap();
    let (upload, private) = written(&mut state, key_for(0), b"next");
    let publication = state.prepare_publication(upload, private).unwrap();
    let publication_id = publication.id();
    assert_eq!(
        state.prepare_eviction(1).err(),
        Some(OperationError::Core(Failure::Busy))
    );

    // One-slot budgets advance the existing Core cursor. A was skipped, B and C are distinct
    // claims.
    let unlink_b = state.prepare_eviction(1).unwrap().unwrap();
    let unlink_b_id = unlink_b.id();
    let unlink_c = state.prepare_eviction(1).unwrap().unwrap();
    let owners = [
        NamespaceOwner::Publication(publication_id),
        NamespaceOwner::Eviction(unlink_b_id),
        NamespaceOwner::Eviction(unlink_c.id()),
    ];
    check_conflicts(&state.operations(), &owners).unwrap();
    assert_eq!(state.operations().available, 1);
    let (_, unlink_c) = state
        .submit(unlink_c, Submission::Rejected)
        .unwrap_err()
        .into_parts();
    state.rollback_eviction(unlink_c).unwrap();
    assert_eq!(state.entry(entry_c).unwrap().state(), EntryState::Live);

    let publication = submit_job(&mut state, publication).unwrap();
    state.executing(publication_id).unwrap();
    let unknown_publication_a = publication.publish(|_, _, _| true);
    let unlink_b = submit_job(&mut state, unlink_b).unwrap();
    state.executing(unlink_b_id).unwrap();
    let unknown_unlink_b = unlink_b.evict(|key| {
        assert_eq!(key, key_for(1));
        true
    });

    // Losing a result is not observed failure, even though these fixtures know the physical effect.
    drop((unknown_publication_a, unknown_unlink_b));
    let retained_owners =
        [NamespaceOwner::Publication(publication_id), NamespaceOwner::Eviction(unlink_b_id)];
    check_conflicts(&state.operations(), &retained_owners).unwrap();
    assert_eq!(
        (
            state.inspect(0).reserved_bytes,
            state.inspect(0).stored_bytes
        ),
        (52, 153)
    );
    assert_eq!(state.lookup(key_for(1)), Some(entry_b));
    for index in 0..2 {
        assert_open_conflict(&mut state, key_for(index));
    }
    assert_eq!(state.cancel_upload(upload), Err(Failure::State));

    let open_c = state
        .prepare_read::<ModelFile>(key_for(2))
        .unwrap()
        .unwrap();
    state.rollback_read(open_c).unwrap();
    let unlink_c = state.prepare_eviction(6).unwrap().unwrap();
    let unlink_c = submit_job(&mut state, unlink_c).unwrap();
    state.executing(unlink_c.id()).unwrap();
    let completion = unlink_c.evict(|key| {
        assert_eq!(key, key_for(2));
        true
    });
    state.finished(completion.receipt()).unwrap();
    state.apply_eviction(completion).unwrap();
    assert!(state.entry(entry_c).is_none());
    assert_eq!(state.inspect(0).stored_bytes, 102);
    assert_eq!(state.operations().available, 2);
    check_conflicts(&state.operations(), &retained_owners).unwrap();
    audit_core_records(&state).unwrap();
}

#[test]
fn sim_cancelled_preparation_and_reused_generations_cannot_release_another_conflict() {
    let config = Config { uploads_max: 1, ..MODEL_CONFIG };
    let mut state = Engine::new(config, MODEL_ENGINE_LIMITS).unwrap();
    state.recover_value(key_for(0), 3, [1; 32]).unwrap();
    let old_entry = state.lookup(key_for(0)).unwrap();
    let unlink = state.prepare_eviction(4).unwrap().unwrap();
    let old_id: OperationId = unlink.id();
    let unlink = submit_job(&mut state, unlink).unwrap();
    state.executing(old_id).unwrap();
    let completion = unlink.evict(|_| true);
    let old_receipt = completion.receipt();
    state.finished(old_receipt).unwrap();
    state.apply_eviction(completion).unwrap();

    let upload = state.begin_upload(key_for(0), 0).unwrap();
    let entry = state.upload(upload).unwrap().entry();
    let request = state.upload(upload).unwrap().request_id();
    assert_eq!(entry.slot(), old_entry.slot());
    assert_ne!(entry.generation(), old_entry.generation());
    let publication = state
        .prepare_publication(upload, PrivateFile::new(ModelFile::new(vec![])))
        .unwrap();
    let id = publication.id();
    assert_ne!(id, old_id);
    assert!(!state.finished(old_receipt).unwrap());
    check_conflicts(&state.operations(), &[NamespaceOwner::Publication(id)]).unwrap();

    let garbage = state.cancel_upload(upload).unwrap();
    assert_open_conflict(&mut state, key_for(0));
    assert!(!state.can_cleanup(garbage));
    let replacement = state.begin_upload(key_for(1), 0).unwrap();
    assert_eq!(upload.slot(), replacement.slot());
    assert_ne!(upload.generation(), replacement.generation());
    assert_ne!(state.upload(replacement).unwrap().request_id(), request);
    let (error, publication) = state
        .submit(publication, Submission::Rejected)
        .unwrap_err()
        .into_parts();
    assert_eq!(error, OperationError::Core(Failure::Stale));
    drop(state.rollback_publication(publication).unwrap());
    cleanup(&mut state, garbage).unwrap();
    assert_eq!(
        state.upload(replacement).unwrap().state(),
        UploadState::Receiving
    );
    let job = state
        .prepare_publication(replacement, PrivateFile::new(ModelFile::new(vec![])))
        .unwrap();
    let new_id = job.id();
    assert!(!state.finished(old_receipt).unwrap());
    check_conflicts(&state.operations(), &[NamespaceOwner::Publication(new_id)]).unwrap();
    state.rollback_publication(job).unwrap();
    let garbage = state.cancel_upload(replacement).unwrap();
    cleanup(&mut state, garbage).unwrap();
    assert_eq!(state.operations().available, 4);
    assert_eq!(state.inspect(0).stored_bytes, 0);
    audit_core_records(&state).unwrap();
}
