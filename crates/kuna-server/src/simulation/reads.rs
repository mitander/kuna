//! Fixed read/eviction histories with independent byte, pin, credit and namespace observations.
//!
//! These schedules deliberately hold physical results before application. The random driver keeps
//! its semantic version oracle, while these fixtures exercise actual verification and stream bytes.

use std::io::{Read as _, Seek as _, SeekFrom, Write as _};

use kuna_core::{Digest, EntryState};
use kuna_engine::{
    AppliedRead, Closing, Engine, OpenResult, PinnedRead, PrivateFile, ReadFailure, ReadJob,
    Submission, inspection::EngineSnapshot,
};

use super::{
    operations::{close_model_read, digest_for, finish_publication, key_for, setup, submit_job},
    *,
};

// Published SHA-256("abc") vector, not the production hasher or a Core accounting helper.
const ABC_DIGEST: Digest = [
    0xba, 0x78, 0x16, 0xbf, 0x8f, 0x01, 0xcf, 0xea, 0x41, 0x41, 0x40, 0xde, 0x5d, 0xae, 0x22, 0x23,
    0xb0, 0x03, 0x61, 0xa3, 0x96, 0x17, 0x7a, 0x9c, 0xb4, 0x10, 0xff, 0x61, 0xf2, 0x00, 0x15, 0xad,
];

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum ReadStage {
    Open,
    Verification,
    Streaming,
}

// Independent schedule inputs, not production phase values or observed Engine counters.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum CancellationPhase {
    Preparing,
    Queued,
    Executing,
    AwaitingApplication,
}

fn abc_file() -> ModelFile {
    // The modeled adapter supplies a validated open. Body reads start after this literal envelope.
    let mut bytes = vec![0; 48];
    bytes.extend_from_slice(b"abc");
    ModelFile::new(bytes)
}

fn read_at(file: &mut ModelFile, bytes: &mut [u8], offset_bytes: u64) -> io::Result<usize> {
    file.seek(SeekFrom::Start(offset_bytes))?;
    file.read(bytes)
}

fn open_abc_read(state: &mut Engine) -> PinnedRead<ModelFile> {
    let job = state.prepare_read(key_for(0)).unwrap().unwrap();
    let job = submit_job(state, job).unwrap();
    state.executing(job.id()).unwrap();

    let completion = job.open(|_| OpenResult::Opened(abc_file()));
    state.finished(completion.receipt()).unwrap();
    state.apply_read(completion, &mut []).unwrap().read
}

fn complete_read_chunk(
    state: &mut Engine,
    job: ReadJob<ModelFile>,
    output: &mut [u8],
) -> AppliedRead<ModelFile> {
    let job = submit_job(state, job).unwrap();
    state.executing(job.id()).unwrap();

    let completion = job.read(read_at);
    let receipt = completion.receipt();
    assert!(state.finished(receipt).unwrap());
    assert!(!state.finished(receipt).unwrap());

    let applied = state.apply_read(completion, output).unwrap();
    assert!(!state.finished(receipt).unwrap());
    applied
}

fn replace_abc_value(state: &mut Engine) {
    let upload = state.begin_upload(key_for(0), 1).unwrap();
    let private = setup(state, upload).unwrap();
    let job = state.prepare_write(upload, private, b"x").unwrap();
    let job = submit_job(state, job).unwrap();
    state.executing(job.id()).unwrap();

    let completion = job.execute(|file, bytes| file.write(bytes));
    state.finished(completion.receipt()).unwrap();
    let applied = state.apply_write(completion).unwrap();
    finish_publication(state, upload, applied.private).unwrap();
}

fn check_read_owners(
    capture: &EngineSnapshot,
    expected_phases: [usize; 4],
    buffers_held_count: usize,
    has_namespace_owner: bool,
) -> Result<(), Error> {
    let credits_held_count = expected_phases.iter().sum::<usize>();
    require(
        [capture.preparing, capture.queued, capture.executing, capture.awaiting_application]
            == expected_phases
            && capture.available == 4 - credits_held_count,
        "read credit owners",
    )?;
    require(
        capture.buffers_available == 4 - buffers_held_count,
        "read buffer owners",
    )?;
    require(
        capture
            .namespace_owners
            .iter()
            .filter(|owner| owner.is_some())
            .count()
            == usize::from(has_namespace_owner),
        "read namespace owner",
    )
}

#[test]
fn sim_read_cancellation_in_every_pending_phase_settles_without_delivery() {
    for stage in [ReadStage::Open, ReadStage::Verification, ReadStage::Streaming] {
        for cancellation_phase in [
            CancellationPhase::Preparing,
            CancellationPhase::Queued,
            CancellationPhase::Executing,
            CancellationPhase::AwaitingApplication,
        ] {
            let mut state = Engine::new(MODEL_CONFIG, MODEL_ENGINE_LIMITS).unwrap();
            state.recover_value(key_for(0), 3, ABC_DIGEST).unwrap();
            let job = match stage {
                ReadStage::Open => state
                    .prepare_read::<ModelFile>(key_for(0))
                    .unwrap()
                    .unwrap(),
                ReadStage::Verification => {
                    let read = open_abc_read(&mut state);
                    state.prepare_verification(read).unwrap()
                }
                ReadStage::Streaming => {
                    let read = open_abc_read(&mut state);
                    let job = state.prepare_verification(read).unwrap();
                    let applied = complete_read_chunk(&mut state, job, &mut []);
                    assert_eq!(applied.outcome.failure(), None);
                    let read = applied.read;
                    assert!(read.is_verified());
                    state.prepare_stream(read).unwrap()
                }
            };
            let reader = job.reader();
            let old_entry = state.reader(reader).unwrap().entry();
            let is_opening = stage == ReadStage::Open;
            check_read_owners(
                &state.operations(),
                [1, 0, 0, 0],
                usize::from(!is_opening),
                is_opening,
            )
            .unwrap();

            if cancellation_phase == CancellationPhase::Preparing {
                state.cancel_read(reader).unwrap();
            }
            let job = submit_job(&mut state, job).unwrap();
            if cancellation_phase == CancellationPhase::Queued {
                state.cancel_read(reader).unwrap();
            }
            state.executing(job.id()).unwrap();
            if cancellation_phase == CancellationPhase::Executing {
                state.cancel_read(reader).unwrap();
            }

            let completion = match stage {
                ReadStage::Open => job.open(|_| OpenResult::Opened(abc_file())),
                ReadStage::Verification | ReadStage::Streaming => job.read(read_at),
            };
            let receipt = completion.receipt();
            state.finished(receipt).unwrap();
            if cancellation_phase == CancellationPhase::AwaitingApplication {
                state.cancel_read(reader).unwrap();
            }
            check_read_owners(
                &state.operations(),
                [0, 0, 0, 1],
                usize::from(!is_opening),
                is_opening,
            )
            .unwrap();
            assert_eq!(state.entry(old_entry).unwrap().reader_count(), 1);

            if is_opening {
                assert_eq!(state.begin_upload(key_for(0), 1), Err(Failure::Busy));
                assert!(state.prepare_eviction(4).unwrap().is_none());
            } else {
                // Already-open operations must neither block replacement nor lose their old pin.
                replace_abc_value(&mut state);
                assert_eq!(state.inspect(0).stored_bytes, 100);
                assert_eq!(state.entry(old_entry).unwrap().state(), EntryState::Retired);
            }

            let mut output = [0x7f; 3];
            let applied = state.apply_read(completion, &mut output).unwrap();
            assert_eq!(output, [0x7f; 3]);
            check_read_owners(&state.operations(), [0; 4], 0, false).unwrap();
            let read = applied.read;
            assert_eq!(read.reader(), reader);
            assert_eq!(&read.file().unwrap().get_ref()[48..], b"abc");
            assert_eq!(state.entry(old_entry).unwrap().reader_count(), 1);
            assert_eq!(
                state.inspect(0).stored_bytes,
                if is_opening { 51 } else { 100 }
            );
            let job = state.prepare_close(Closing::Read(read)).unwrap().unwrap();
            check_read_owners(&state.operations(), [1, 0, 0, 0], 0, false).unwrap();
            let job = submit_job(&mut state, job).unwrap();
            state.executing(job.id()).unwrap();
            let completion = job.close();
            check_read_owners(&state.operations(), [0, 0, 1, 0], 0, false).unwrap();
            assert_eq!(state.entry(old_entry).unwrap().reader_count(), 1);
            assert_eq!(
                state.inspect(0).stored_bytes,
                if is_opening { 51 } else { 100 }
            );
            state.finished(completion.receipt()).unwrap();
            check_read_owners(&state.operations(), [0, 0, 0, 1], 0, false).unwrap();
            assert!(state.reader(reader).is_some());
            state.apply_close(completion).unwrap();
            assert!(state.reader(reader).is_none());
            assert_eq!(
                state.inspect(0).stored_bytes,
                if is_opening { 51 } else { 49 }
            );
            check_read_owners(&state.operations(), [0; 4], 0, false).unwrap();

            let next = state
                .prepare_read::<ModelFile>(key_for(0))
                .unwrap()
                .unwrap();
            assert_ne!(next.reader(), reader);
            let before = state.inspect(0);
            assert!(!state.finished(receipt).unwrap());
            assert_eq!(state.inspect(0), before);
            state.rollback_read(next).unwrap();
        }
    }
}

#[test]
fn sim_cancelled_read_rollback_preserves_descriptor_through_close_rejections() {
    for stage in [ReadStage::Open, ReadStage::Verification, ReadStage::Streaming] {
        let mut state =
            Engine::new(MODEL_CONFIG, Limits { operations_max: 1, buffers_max: 1 }).unwrap();
        state.recover_value(key_for(0), 3, ABC_DIGEST).unwrap();
        let job = match stage {
            ReadStage::Open => state
                .prepare_read::<ModelFile>(key_for(0))
                .unwrap()
                .unwrap(),
            ReadStage::Verification => {
                let read = open_abc_read(&mut state);
                state.prepare_verification(read).unwrap()
            }
            ReadStage::Streaming => {
                let read = open_abc_read(&mut state);
                let job = state.prepare_verification(read).unwrap();
                let read = complete_read_chunk(&mut state, job, &mut []).read;
                state.prepare_stream(read).unwrap()
            }
        };
        let reader = job.reader();
        let entry = state.reader(reader).unwrap().entry();
        state.cancel_read(reader).unwrap();
        let (_, job) = state
            .submit(job, Submission::Rejected)
            .unwrap_err()
            .into_parts();
        let returned = state.rollback_read(job).unwrap();
        assert_eq!(state.operations().available, 1);
        assert_eq!(state.operations().buffers_available, 1);
        assert!(
            state
                .operations()
                .namespace_owners
                .iter()
                .all(Option::is_none)
        );
        if stage == ReadStage::Open {
            assert!(returned.is_none());
            assert!(state.reader(reader).is_none());
            continue;
        }

        let read = returned.expect("cancelled unissued chunk still owes descriptor closure");
        assert_eq!(read.reader(), reader);
        assert_eq!(&read.file().unwrap().get_ref()[48..], b"abc");
        replace_abc_value(&mut state);
        let held_open = state
            .prepare_read::<ModelFile>(key_for(0))
            .unwrap()
            .unwrap();
        let before = state.operations();
        let (error, closing) = state
            .prepare_close(Closing::Read(read))
            .err()
            .unwrap()
            .into_parts();
        assert_eq!(error, OperationError::OperationsFull);
        assert_eq!(state.operations(), before);
        assert_eq!(state.entry(entry).unwrap().reader_count(), 1);
        assert_eq!(state.inspect(0).stored_bytes, 100);
        let Closing::Read(read) = &closing else {
            panic!("rejection must retain the read")
        };
        assert_eq!(&read.file().unwrap().get_ref()[48..], b"abc");
        state.rollback_read(held_open).unwrap();

        let job = state.prepare_close(closing).unwrap().unwrap();
        let (_, job) = state
            .submit(job, Submission::Rejected)
            .unwrap_err()
            .into_parts();
        assert_eq!(state.operations().preparing, 1);
        assert_eq!(state.operations().available, 0);
        assert_eq!(state.entry(entry).unwrap().reader_count(), 1);
        let job = submit_job(&mut state, job).unwrap();
        state.executing(job.id()).unwrap();
        let completion = job.close();
        assert_eq!(state.entry(entry).unwrap().reader_count(), 1);
        assert_eq!(state.inspect(0).stored_bytes, 100);
        assert_eq!(state.operations().available, 0);
        state.finished(completion.receipt()).unwrap();
        assert_eq!(state.entry(entry).unwrap().reader_count(), 1);
        assert_eq!(state.inspect(0).stored_bytes, 100);
        assert_eq!(state.operations().available, 0);
        state.apply_close(completion).unwrap();
        assert!(state.reader(reader).is_none());
        assert!(state.entry(entry).is_none());
        assert_eq!(state.inspect(0).stored_bytes, 49);
        assert_eq!(state.operations().available, 1);
    }
}

#[test]
fn sim_lost_close_keeps_retired_pin_credit_and_charge() {
    for physically_closed in [false, true] {
        let mut state = Engine::new(MODEL_CONFIG, MODEL_ENGINE_LIMITS).unwrap();
        state.recover_value(key_for(0), 3, ABC_DIGEST).unwrap();
        let read = open_abc_read(&mut state);
        let reader = read.reader();
        let entry = state.reader(reader).unwrap().entry();
        let job = state.prepare_close(Closing::Read(read)).unwrap().unwrap();
        let job = submit_job(&mut state, job).unwrap();
        state.executing(job.id()).unwrap();
        // Neither dropping a lost job nor losing a physical-close result is known settlement.
        if physically_closed {
            let _lost_completion = job.close();
        } else {
            drop(job);
        }

        replace_abc_value(&mut state);
        assert_eq!(state.reader(reader).unwrap().entry(), entry);
        assert_eq!(state.entry(entry).unwrap().state(), EntryState::Retired);
        assert_eq!(state.entry(entry).unwrap().reader_count(), 1);
        assert_eq!(state.inspect(0).stored_bytes, 100);
        check_read_owners(&state.operations(), [0, 0, 1, 0], 0, false).unwrap();
        assert!(!state.can_cleanup(entry));
        // A spare credit still permits useful work. It cannot settle the missing close outcome.
        let job = state
            .prepare_read::<ModelFile>(key_for(0))
            .unwrap()
            .unwrap();
        state.rollback_read(job).unwrap();
        assert_eq!(state.inspect(0).stored_bytes, 100);
        check_read_owners(&state.operations(), [0, 0, 1, 0], 0, false).unwrap();
    }
}

#[test]
fn sim_read_rejection_hashing_streaming_and_unapplied_negative_controls() {
    let mut state = Engine::new(MODEL_CONFIG, MODEL_ENGINE_LIMITS).unwrap();
    state.recover_value(key_for(0), 3, ABC_DIGEST).unwrap();

    let job = state
        .prepare_read::<ModelFile>(key_for(0))
        .unwrap()
        .unwrap();
    let reader = job.reader();
    let (_, job) = state
        .submit(job, Submission::Rejected)
        .unwrap_err()
        .into_parts();
    assert_eq!(state.operations().preparing, 1);
    assert_eq!(
        state
            .entry(state.lookup(key_for(0)).unwrap())
            .unwrap()
            .reader_count(),
        1
    );
    assert!(state.rollback_read(job).unwrap().is_none());
    assert!(state.reader(reader).is_none());

    let read = open_abc_read(&mut state);
    let (error, read) = state.prepare_stream(read).err().unwrap().into_parts();
    assert_eq!(error, OperationError::State);
    let job = state.prepare_verification(read).unwrap();
    let (_, job) = state
        .submit(job, Submission::Rejected)
        .unwrap_err()
        .into_parts();
    let read = state.rollback_read(job).unwrap().unwrap();
    assert_eq!(read.verified_bytes(), 0);

    let job = state.prepare_verification(read).unwrap();
    let job = submit_job(&mut state, job).unwrap();
    state.executing(job.id()).unwrap();
    let mut call_count = 0;
    let completion = job.read(|file, bytes, offset_bytes| {
        call_count += 1;
        if call_count == 1 {
            Err(io::ErrorKind::Interrupted.into())
        } else {
            read_at(file, &mut bytes[..1], offset_bytes)
        }
    });
    assert_eq!(call_count, 4);
    let receipt = completion.receipt();
    state.finished(receipt).unwrap();
    check_read_owners(&state.operations(), [0, 0, 0, 1], 1, false).unwrap();

    let mut forged = state.operations();
    forged.awaiting_application -= 1;
    forged.available += 1;
    forged.buffers_available += 1;
    assert!(check_read_owners(&forged, [0, 0, 0, 1], 1, false).is_err());

    let applied = state.apply_read(completion, &mut []).unwrap();
    assert_eq!(applied.outcome.read_bytes(), 3);
    let read = applied.read;
    assert!(read.is_verified());
    assert_eq!(read.verified_bytes(), 3);

    let job = state.prepare_stream(read).unwrap();
    let job = submit_job(&mut state, job).unwrap();
    state.executing(job.id()).unwrap();
    let completion = job.read(read_at);
    state.finished(completion.receipt()).unwrap();

    // Buffer shortage rejects application, not settlement ownership. Retry the exact completion.
    let (error, completion) = state
        .apply_read(completion, &mut [0; 2])
        .err()
        .unwrap()
        .into_parts();
    assert_eq!(error, OperationError::Length);
    check_read_owners(&state.operations(), [0, 0, 0, 1], 1, false).unwrap();

    let mut output = [0; 3];
    let applied = state.apply_read(completion, &mut output).unwrap();
    assert_eq!(&output, b"abc");
    assert_eq!(applied.outcome.failure(), None);
    let read = applied.read;
    assert_eq!(read.streamed_bytes(), 3);
    close_model_read(&mut state, read).unwrap();
    check_read_owners(&state.operations(), [0; 4], 0, false).unwrap();
}

#[test]
fn sim_open_fence_allows_private_chunks_and_already_open_reads_to_progress() {
    let mut state = Engine::new(MODEL_CONFIG, MODEL_ENGINE_LIMITS).unwrap();
    state.recover_value(key_for(0), 3, ABC_DIGEST).unwrap();
    let read = open_abc_read(&mut state);
    let upload = state.begin_upload(key_for(1), 1).unwrap();
    let private = setup(&mut state, upload).unwrap();
    let held_open = state
        .prepare_read::<ModelFile>(key_for(0))
        .unwrap()
        .unwrap();
    let namespace_owners = state.operations().namespace_owners;

    let job = state.prepare_verification(read).unwrap();
    let read = complete_read_chunk(&mut state, job, &mut []).read;
    assert!(read.is_verified());
    let job = state.prepare_stream(read).unwrap();
    let mut output = [0; 3];
    let read = complete_read_chunk(&mut state, job, &mut output).read;
    assert_eq!(&output, b"abc");

    let job = state.prepare_write(upload, private, b"x").unwrap();
    let job = submit_job(&mut state, job).unwrap();
    state.executing(job.id()).unwrap();
    let completion = job.execute(|file, bytes| file.write(bytes));
    state.finished(completion.receipt()).unwrap();
    let applied = state.apply_write(completion).unwrap();
    assert!(applied.delivered);
    assert_eq!(applied.outcome.written_bytes(), 1);
    assert_eq!(state.operations().namespace_owners, namespace_owners);
    assert_eq!(state.operations().available, 3);

    state.rollback_read(held_open).unwrap();
    close_model_read(&mut state, read).unwrap();
    finish_publication(&mut state, upload, applied.private).unwrap();
    assert!(state.lookup(key_for(1)).is_some());
}

#[test]
fn sim_read_partial_error_and_eof_keep_pin_and_actual_progress() {
    for (is_streaming, failure) in [
        (false, ReadFailure::Io),
        (false, ReadFailure::UnexpectedEof),
        (true, ReadFailure::UnexpectedEof),
    ] {
        let mut state = Engine::new(MODEL_CONFIG, MODEL_ENGINE_LIMITS).unwrap();
        state.recover_value(key_for(0), 3, ABC_DIGEST).unwrap();
        let mut read = open_abc_read(&mut state);
        if is_streaming {
            let job = state.prepare_verification(read).unwrap();
            read = complete_read_chunk(&mut state, job, &mut []).read;
        }
        let reader = read.reader();
        let job = if is_streaming {
            state.prepare_stream(read)
        } else {
            state.prepare_verification(read)
        }
        .unwrap();
        let job = submit_job(&mut state, job).unwrap();
        state.executing(job.id()).unwrap();

        let mut call_count = 0;
        let completion = job.read(|file, bytes, offset_bytes| {
            call_count += 1;
            if call_count == 1 {
                read_at(file, &mut bytes[..1], offset_bytes)
            } else if failure == ReadFailure::Io {
                Err(io::ErrorKind::Other.into())
            } else {
                Ok(0)
            }
        });
        state.finished(completion.receipt()).unwrap();

        let mut output = [0; 3];
        let applied = state.apply_read(completion, &mut output).unwrap();
        assert_eq!(applied.outcome.read_bytes(), 1);
        assert_eq!(applied.outcome.failure(), Some(failure));
        assert!(state.reader(reader).is_some());
        let read = applied.read;
        assert_eq!(
            if is_streaming {
                read.streamed_bytes()
            } else {
                read.verified_bytes()
            },
            1
        );
        let (_, read) = state.prepare_stream(read).err().unwrap().into_parts();
        close_model_read(&mut state, read).unwrap();
        assert!(state.reader(reader).is_none());
    }
}

#[test]
fn sim_failed_complete_verification_does_not_permit_streaming() {
    let mut state = Engine::new(MODEL_CONFIG, MODEL_ENGINE_LIMITS).unwrap();
    state.recover_value(key_for(0), 3, digest_for(0)).unwrap();
    let read = open_abc_read(&mut state);
    let job = state.prepare_verification(read).unwrap();

    let applied = complete_read_chunk(&mut state, job, &mut []);
    assert_eq!(
        applied.outcome.failure(),
        Some(ReadFailure::ChecksumMismatch)
    );
    let read = applied.read;
    assert!(!read.is_verified());
    let (error, read) = state.prepare_stream(read).err().unwrap().into_parts();
    assert_eq!(error, OperationError::State);
    close_model_read(&mut state, read).unwrap();
}

#[test]
fn sim_read_pressure_returns_owner_for_healthy_retry() {
    for (limits, expected_error) in [
        (
            Limits { operations_max: 1, buffers_max: 1 },
            OperationError::OperationsFull,
        ),
        (
            Limits { operations_max: 2, buffers_max: 1 },
            OperationError::BuffersFull,
        ),
    ] {
        let mut state = Engine::new(MODEL_CONFIG, limits).unwrap();
        state.recover_value(key_for(0), 3, ABC_DIGEST).unwrap();
        let read = open_abc_read(&mut state);
        let upload = state.begin_upload(key_for(1), 1).unwrap();
        let held_write = state
            .prepare_write(upload, PrivateFile::new(7u8), b"x")
            .unwrap();
        let before = state.inspect(0);

        let (error, read) = state.prepare_verification(read).err().unwrap().into_parts();
        assert_eq!(error, expected_error);
        assert_eq!(state.inspect(0), before);
        assert_eq!(read.verified_bytes(), 0);
        if expected_error == OperationError::OperationsFull {
            assert_eq!(
                state.prepare_read::<ModelFile>(key_for(0)).err(),
                Some(OperationError::OperationsFull)
            );
            assert_eq!(
                state.prepare_eviction(4).err(),
                Some(OperationError::OperationsFull)
            );
        }

        state.rollback_write(held_write).unwrap();
        let job = state.prepare_verification(read).unwrap();
        let read = complete_read_chunk(&mut state, job, &mut []).read;
        assert!(read.is_verified());
        close_model_read(&mut state, read).unwrap();
    }
}

#[test]
fn sim_failed_open_retains_pin_through_replacement_until_close() {
    for failure in [ReadFailure::Io, ReadFailure::Corrupt, ReadFailure::MetadataMismatch] {
        let mut state =
            Engine::new(MODEL_CONFIG, Limits { operations_max: 1, buffers_max: 1 }).unwrap();
        state.recover_value(key_for(0), 3, ABC_DIGEST).unwrap();
        let old_entry = state.lookup(key_for(0)).unwrap();
        let job = state
            .prepare_read::<ModelFile>(key_for(0))
            .unwrap()
            .unwrap();
        let job = submit_job(&mut state, job).unwrap();
        state.executing(job.id()).unwrap();

        let completion = job.open(|_| OpenResult::Failed { file: None, failure });
        state.finished(completion.receipt()).unwrap();
        let applied = state.apply_read(completion, &mut []).unwrap();
        assert_eq!(applied.outcome.failure(), Some(failure));
        let read = applied.read;
        assert!(read.file().is_none());

        replace_abc_value(&mut state);
        assert_eq!(state.inspect(0).stored_bytes, 100);
        let held_open = state
            .prepare_read::<ModelFile>(key_for(0))
            .unwrap()
            .unwrap();
        let before = state.operations();
        assert_eq!(before.available, 0);
        assert!(state.prepare_close(Closing::Read(read)).unwrap().is_none());
        assert_eq!(state.operations(), before);
        assert!(state.entry(old_entry).is_none());
        assert_eq!(state.inspect(0).stored_bytes, 49);
        state.rollback_read(held_open).unwrap();
    }
}

#[test]
fn sim_eviction_holds_physical_unlink_through_application_and_crash_windows() {
    for succeeds in [false, true] {
        let mut state = Engine::new(MODEL_CONFIG, MODEL_ENGINE_LIMITS).unwrap();
        state.recover_value(key_for(0), 3, ABC_DIGEST).unwrap();
        let read = open_abc_read(&mut state);
        assert!(state.prepare_eviction(4).unwrap().is_none());
        close_model_read(&mut state, read).unwrap();

        let job = state.prepare_eviction(4).unwrap().unwrap();
        let (_, job) = state
            .submit(job, Submission::Rejected)
            .unwrap_err()
            .into_parts();
        state.rollback_eviction(job).unwrap();
        assert_eq!(state.inspect(0).stored_bytes, 51);

        let job = state.prepare_eviction(4).unwrap().unwrap();
        let job = submit_job(&mut state, job).unwrap();
        state.executing(job.id()).unwrap();
        let mut is_named = true;
        let completion = job.evict(|_| {
            is_named = !succeeds;
            succeeds
        });
        let receipt = completion.receipt();
        for is_notified in [false, true] {
            if is_notified {
                state.finished(receipt).unwrap();
            }
            assert_eq!(state.inspect(0).stored_bytes, 51);
            assert!(state.lookup(key_for(0)).is_some());
            assert_eq!(
                state.prepare_read::<ModelFile>(key_for(0)).err(),
                Some(OperationError::Core(Failure::Busy))
            );
            assert_eq!(state.begin_upload(key_for(0), 1), Err(Failure::Busy));

            let capture = state.operations();
            let expected_phases = if is_notified {
                [0, 0, 0, 1]
            } else {
                [0, 0, 1, 0]
            };
            check_read_owners(&capture, expected_phases, 0, true).unwrap();
            let mut forged = capture;
            forged.namespace_owners.fill(None);
            assert!(check_read_owners(&forged, expected_phases, 0, true).is_err());
        }

        // Restart reconstructs only the physical namespace, never unapplied metadata or old pins.
        let mut recovered = Engine::new(MODEL_CONFIG, MODEL_ENGINE_LIMITS).unwrap();
        if is_named {
            recovered.recover_value(key_for(0), 3, ABC_DIGEST).unwrap();
        }
        assert_eq!(
            recovered.inspect(0).stored_bytes,
            if succeeds { 0 } else { 51 }
        );
        assert_eq!(state.apply_eviction(completion).unwrap(), succeeds);
        assert!(!state.finished(receipt).unwrap());
        assert_eq!(state.inspect(0).stored_bytes, if succeeds { 0 } else { 51 });

        if !succeeds {
            let job = state.prepare_eviction(4).unwrap().unwrap();
            let job = submit_job(&mut state, job).unwrap();
            state.executing(job.id()).unwrap();
            let completion = job.evict(|_| true);
            state.finished(completion.receipt()).unwrap();
            assert!(state.apply_eviction(completion).unwrap());
        }
        state.recover_value(key_for(1), 3, ABC_DIGEST).unwrap();
        assert!(state.lookup(key_for(1)).is_some());
    }
}

#[test]
fn sim_lost_eviction_outcome_retains_fence_and_charge() {
    let mut state = Engine::new(MODEL_CONFIG, MODEL_ENGINE_LIMITS).unwrap();
    state.recover_value(key_for(0), 3, ABC_DIGEST).unwrap();
    let job = state.prepare_eviction(4).unwrap().unwrap();
    let job = submit_job(&mut state, job).unwrap();
    state.executing(job.id()).unwrap();

    // An unknown unlink outcome is not a failed unlink. It cannot release or retry the fence.
    let _lost_completion = job.evict(|_| true);
    assert_eq!(state.inspect(0).stored_bytes, 51);
    check_read_owners(&state.operations(), [0, 0, 1, 0], 0, true).unwrap();
    assert_eq!(
        state.prepare_eviction(4).err(),
        Some(OperationError::Core(Failure::Busy))
    );
}
