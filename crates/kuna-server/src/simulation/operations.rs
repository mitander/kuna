//! The simulator uses the same Engine methods as the server to prepare jobs, submit them and apply
//! results. These helpers run the jobs against in-memory files and check pins and charges against
//! individual records. Native tests cover filesystem behavior and delivery by real workers.

use std::io::{self, Write as _};

#[cfg(test)]
use kuna_core::Failure;
use kuna_core::{Digest, EntryId, EntryState, Key, UploadId};
use kuna_engine::{
    AppliedSetup, AppliedWrite, CleanupCompletion, CleanupJob, Engine, Job, Limits, PrivateFile,
    PublicationCompletion, SetupCompletion, SetupJob, SetupResult, Submission, WriteJob,
    inspection::EngineSnapshot,
};
#[cfg(test)]
use kuna_engine::{
    Closing, OpenResult, OperationError, PinnedRead, ReadJob, inspection::NamespaceOwner,
};

use super::{EXPECTED_ENVELOPE_BYTES, Error, MODEL_ENGINE_LIMITS, ModelFile, require};

/// Maps one fixture index in `0..=9` to an object key independent of Engine slots.
pub(super) fn key_for(index: u8) -> Key {
    Key::object(&[b'0' + index; 64]).expect("model key indices are decimal digits")
}

/// Builds a semantic fixture digest. It is not a checksum of modeled body bytes.
pub(super) fn digest_for(value: u8) -> Digest {
    [value; 32]
}

/// Checks charges and pins by summing individual records, not by reusing Core's accounting.
pub(super) fn audit_core_records(state: &Engine) -> Result<(), Error> {
    let mut reserved_bytes = 0;
    let mut stored_bytes = 0;

    for (slot, entry) in state.entries().enumerate() {
        let value = entry.value();
        let mut reader_count = 0;
        let mut writer_count = 0;
        for reader in state.readers() {
            if reader.entry().slot() == slot {
                require(entry.id() == reader.entry(), "reader generation")?;
                reader_count += 1;
            }
        }

        for upload in state.uploads() {
            if upload.entry().slot() == slot {
                require(entry.id() == upload.entry(), "writer generation")?;
                require(
                    upload.written_bytes() <= value.body_bytes(),
                    "writer length",
                )?;
                writer_count += 1;
            }
        }

        require(entry.reader_count() == reader_count, "reader count")?;
        require(
            writer_count == usize::from(entry.state() == EntryState::Private),
            "private writer owner",
        )?;

        match entry.state() {
            EntryState::Free => require(reader_count == 0, "free entry pinned")?,
            EntryState::Private => reserved_bytes += value.body_bytes() + EXPECTED_ENVELOPE_BYTES,
            EntryState::Live | EntryState::Corrupt | EntryState::Retired | EntryState::Garbage => {
                stored_bytes += value.body_bytes() + EXPECTED_ENVELOPE_BYTES
            }
        }

        if matches!(entry.state(), EntryState::Live | EntryState::Corrupt) {
            for other in state.entries().skip(slot + 1) {
                require(
                    !matches!(other.state(), EntryState::Live | EntryState::Corrupt)
                        || value.key() != other.value().key(),
                    "duplicate named key",
                )?;
            }
        }
    }

    let observed = state.inspect(0);
    require(
        reserved_bytes == observed.reserved_bytes,
        "record reservation sum",
    )?;
    require(stored_bytes == observed.stored_bytes, "record storage sum")?;
    require(
        reserved_bytes + stored_bytes <= observed.disk_bytes_max,
        "configured byte bound",
    )
}

/// Checks credits and buffers against driver-owned work, not the captured counters.
///
/// Both arrays count work in phase order: preparing, queued, executing, awaiting application.
/// Writes hold an operation credit and a transfer buffer each; lifecycle jobs hold only credits.
pub(super) fn check_credits_with_lifecycles(
    capture: &EngineSnapshot,
    writes: [usize; 4],
    lifecycle: [usize; 4],
    limits: Limits,
) -> Result<(), Error> {
    let buffers_held = writes.iter().sum::<usize>();
    let held = buffers_held + lifecycle.iter().sum::<usize>();
    let expected = std::array::from_fn::<_, 4, _>(|index| writes[index] + lifecycle[index]);
    require(
        capture.schema_version == 4
            && capture.operations_max == limits.operations_max
            && [capture.preparing, capture.queued, capture.executing, capture.awaiting_application]
                == expected
            && held <= limits.operations_max
            && capture.available == limits.operations_max - held,
        "operation credit owners",
    )?;
    require(
        capture.buffers_max == limits.buffers_max
            && buffers_held <= limits.buffers_max
            && capture.buffers_available == limits.buffers_max - buffers_held,
        "transfer buffer owners",
    )
}

/// Prepares and queues a write when no lifecycle work is pending.
/// `other_queued` excludes the write being prepared.
pub(super) fn issue_write(
    state: &mut Engine,
    upload: UploadId,
    private: PrivateFile<ModelFile>,
    bytes: &[u8],
    other_queued: usize,
) -> Result<WriteJob<ModelFile>, Error> {
    issue_write_with_lifecycles(
        state,
        upload,
        private,
        bytes,
        other_queued,
        [0; 4],
        MODEL_ENGINE_LIMITS,
    )
}

/// Prepares and queues a write, checking ownership at both phases.
///
/// Count only other writes in `other_queued`; all must be queued. Supply driver-owned lifecycle
/// counts in the phase order of [`check_credits_with_lifecycles`].
pub(super) fn issue_write_with_lifecycles(
    state: &mut Engine,
    upload: UploadId,
    private: PrivateFile<ModelFile>,
    bytes: &[u8],
    other_queued: usize,
    lifecycle: [usize; 4],
    limits: Limits,
) -> Result<WriteJob<ModelFile>, Error> {
    let job = state
        .prepare_write(upload, private, bytes)
        .map_err(|rejected| rejected.into_parts().0)?;
    check_credits_with_lifecycles(
        &state.operations(),
        [1, other_queued, 0, 0],
        lifecycle,
        limits,
    )?;

    let queued = submit_job(state, job)?;
    check_credits_with_lifecycles(
        &state.operations(),
        [0, other_queued + 1, 0, 0],
        lifecycle,
        limits,
    )?;
    Ok(queued)
}

/// Completes a queued write when no lifecycle work is pending.
/// `other_queued` excludes the write being completed.
pub(super) fn complete_write(
    state: &mut Engine,
    job: WriteJob<ModelFile>,
    should_fail: bool,
    other_queued: usize,
) -> Result<AppliedWrite<ModelFile>, Error> {
    complete_write_with_lifecycles(
        state,
        job,
        should_fail,
        other_queued,
        [0; 4],
        MODEL_ENGINE_LIMITS,
    )
}

/// Executes, notifies and applies a queued write, checking ownership at each phase.
///
/// Count only other writes in `other_queued`; all must be queued. Supply driver-owned lifecycle
/// counts in the phase order of [`check_credits_with_lifecycles`]. `should_fail` selects the
/// physical write outcome; the caller checks whether Engine delivered it to the request.
pub(super) fn complete_write_with_lifecycles(
    state: &mut Engine,
    job: WriteJob<ModelFile>,
    should_fail: bool,
    other_queued: usize,
    lifecycle: [usize; 4],
    limits: Limits,
) -> Result<AppliedWrite<ModelFile>, Error> {
    state.executing(job.id())?;
    check_credits_with_lifecycles(
        &state.operations(),
        [0, other_queued, 1, 0],
        lifecycle,
        limits,
    )?;

    let completion = job.execute(|file, bytes| {
        if should_fail {
            Err(io::ErrorKind::StorageFull.into())
        } else {
            file.write(bytes)
        }
    });
    let receipt = completion.receipt();
    require(state.finished(receipt)?, "completion notification accepted")?;
    check_credits_with_lifecycles(
        &state.operations(),
        [0, other_queued, 0, 1],
        lifecycle,
        limits,
    )?;

    let applied = state
        .apply_write(completion)
        .map_err(|rejected| rejected.into_parts().0)?;
    require(
        applied.outcome.failure().is_some() == should_fail,
        "physical failure observation",
    )?;
    require(!state.finished(receipt)?, "duplicate completion accepted")?;
    check_credits_with_lifecycles(
        &state.operations(),
        [0, other_queued, 0, 0],
        lifecycle,
        limits,
    )?;
    Ok(applied)
}

/// Transfers a prepared job through Engine submission into the modeled executor. The returned
/// job is queued, not executing. An error ends the simulation rather than retrying the offer.
pub(super) fn submit_job<P>(state: &mut Engine, job: Job<P>) -> Result<Job<P>, Error> {
    let mut queued = None;
    state
        .submit(job, |job| {
            queued = Some(job);
            Submission::Accepted
        })
        .map_err(|rejected| rejected.into_parts().0)?;
    queued.ok_or(Error::Check("missing executor owner"))
}

/// Notifies and applies a modeled rename outcome, then verifies that the receipt is stale.
pub(super) fn apply_publication(
    state: &mut Engine,
    completion: PublicationCompletion,
) -> Result<bool, Error> {
    let receipt = completion.receipt();
    require(state.finished(receipt)?, "lifecycle notification accepted")?;

    let applied = state
        .apply_publication(completion)
        .map_err(|rejected| rejected.into_parts().0)?;
    require(
        !state.finished(receipt)?,
        "duplicate lifecycle notification accepted",
    )?;
    Ok(applied)
}

fn apply_setup(
    state: &mut Engine,
    completion: SetupCompletion<ModelFile>,
) -> Result<AppliedSetup<ModelFile>, Error> {
    let receipt = completion.receipt();
    require(state.finished(receipt)?, "setup notification accepted")?;

    let applied = state
        .apply_setup(completion)
        .map_err(|rejected| rejected.into_parts().0)?;
    require(
        !state.finished(receipt)?,
        "duplicate setup notification accepted",
    )?;
    Ok(applied)
}

fn apply_cleanup(state: &mut Engine, completion: CleanupCompletion) -> Result<bool, Error> {
    let receipt = completion.receipt();
    require(state.finished(receipt)?, "cleanup notification accepted")?;

    let succeeded = state
        .apply_cleanup(completion)
        .map_err(|rejected| rejected.into_parts().0)?;
    require(
        !state.finished(receipt)?,
        "duplicate cleanup notification accepted",
    )?;
    Ok(succeeded)
}

/// Creates and applies the modeled setup for a reserved upload, returning its empty private file.
pub(super) fn setup(state: &mut Engine, upload: UploadId) -> Result<PrivateFile<ModelFile>, Error> {
    let entry = state
        .upload(upload)
        .ok_or(Error::Check("setup reservation missing"))?
        .entry();
    let job = state.prepare_setup(upload)?;
    let job = submit_job(state, job)?;
    state.executing(job.id())?;
    let completion = execute_setup(job, entry)?;
    apply_setup(state, completion)?
        .private
        .ok_or(Error::Check("setup file missing"))
}

fn execute_setup(
    job: SetupJob<ModelFile>,
    expected: EntryId,
) -> Result<SetupCompletion<ModelFile>, Error> {
    let mut created = None;
    let completion = job.setup(|entry| {
        created = Some(entry);
        SetupResult::Created(PrivateFile::new(ModelFile::new(Vec::new())))
    });
    require(created == Some(expected), "setup physical entry")?;
    Ok(completion)
}

/// Drives cleanup through application with an observed successful modeled unlink.
pub(super) fn cleanup(state: &mut Engine, entry: EntryId) -> Result<(), Error> {
    cleanup_outcome(state, entry, true)
}

/// Applies the selected physical cleanup outcome and checks it against Engine's result.
/// `succeeds = false` models known failure, not a lost outcome.
pub(super) fn cleanup_outcome(
    state: &mut Engine,
    entry: EntryId,
    succeeds: bool,
) -> Result<(), Error> {
    let job = state.prepare_cleanup(entry)?;
    let job = submit_job(state, job)?;
    state.executing(job.id())?;
    let completion = execute_cleanup(job, entry, succeeds)?;
    require(
        apply_cleanup(state, completion)? == succeeds,
        "cleanup outcome",
    )
}

fn execute_cleanup(
    job: CleanupJob,
    expected: EntryId,
    succeeds: bool,
) -> Result<CleanupCompletion, Error> {
    let mut attempted = None;
    let completion = job.cleanup(|entry| {
        attempted = Some(entry);
        succeeds
    });
    require(attempted == Some(expected), "cleanup physical entry")?;
    Ok(completion)
}

/// Publishes a sealed upload with a known successful modeled rename and consumes its file.
pub(super) fn finish_publication(
    state: &mut Engine,
    upload: UploadId,
    private: PrivateFile<ModelFile>,
) -> Result<(), Error> {
    let job = state
        .prepare_publication(upload, private)
        .map_err(|rejected| rejected.into_parts().0)?;
    let job = submit_job(state, job)?;
    state.executing(job.id())?;
    let completion = job.publish(|_, _, _| true);
    require(
        apply_publication(state, completion)?,
        "successful modeled rename",
    )
}

// Published SHA-256 vector for `abc`, independent of both the writer and the verifier.
#[cfg(test)]
pub(super) const ABC_DIGEST: Digest = [
    0xba, 0x78, 0x16, 0xbf, 0x8f, 0x01, 0xcf, 0xea, 0x41, 0x41, 0x40, 0xde, 0x5d, 0xae, 0x22, 0x23,
    0xb0, 0x03, 0x61, 0xa3, 0x96, 0x17, 0x7a, 0x9c, 0xb4, 0x10, 0xff, 0x61, 0xf2, 0x00, 0x15, 0xad,
];

#[cfg(test)]
pub(super) const TRANSFER_PRESSURE: [(Limits, OperationError); 2] = [
    (
        Limits { operations_max: 1, buffers_max: 1 },
        OperationError::OperationsFull,
    ),
    (
        Limits { operations_max: 2, buffers_max: 1 },
        OperationError::BuffersFull,
    ),
];

#[cfg(test)]
pub(super) fn check_conflicts(
    capture: &EngineSnapshot,
    expected: &[NamespaceOwner],
) -> Result<(), Error> {
    require(
        capture.namespace_owners.iter().flatten().count() == expected.len()
            && expected
                .iter()
                .all(|owner| capture.namespace_owners.contains(&Some(*owner))),
        "key-local conflict owners",
    )
}

#[cfg(test)]
pub(super) fn assert_open_conflict(state: &mut Engine, key: Key) {
    assert_eq!(
        state.prepare_read::<ModelFile>(key).err(),
        Some(OperationError::Core(Failure::Busy))
    );
    assert_eq!(state.begin_upload(key, 1), Err(Failure::Busy));
}

// Fixed histories expect four credits and buffers, independently of the configured pool sizes.
#[cfg(test)]
const EXPECTED_LIMITS: Limits = Limits { operations_max: 4, buffers_max: 4 };

#[cfg(test)]
pub(super) fn check_transfers(capture: &EngineSnapshot, phases: [usize; 4]) -> Result<(), Error> {
    check_credits_with_lifecycles(capture, phases, [0; 4], EXPECTED_LIMITS)?;
    check_conflicts(capture, &[])
}

#[cfg(test)]
pub(super) fn check_unapplied_transfer(state: &Engine) {
    check_transfers(&state.operations(), [0, 0, 0, 1]).unwrap();

    // Releasing both resources conserves the totals but contradicts the held completion.
    let mut capture = state.operations();
    capture.available += 1;
    capture.awaiting_application -= 1;
    capture.buffers_available += 1;
    assert!(matches!(
        check_transfers(&capture, [0, 0, 0, 1]),
        Err(Error::Check("operation credit owners"))
    ));
}

#[cfg(test)]
pub(super) fn check_lifecycle(
    capture: &EngineSnapshot,
    phases: [usize; 4],
    owners: &[NamespaceOwner],
) -> Result<(), Error> {
    check_credits_with_lifecycles(capture, [0; 4], phases, EXPECTED_LIMITS)?;
    check_conflicts(capture, owners)
}

#[cfg(test)]
pub(super) fn charges(state: &Engine) -> (u64, u64) {
    let core = state.inspect(0);
    (core.reserved_bytes, core.stored_bytes)
}

#[cfg(test)]
pub(super) fn reject_job<P>(state: &mut Engine, job: Job<P>) -> Job<P> {
    let (error, returned) = state
        .submit(job, Submission::Rejected)
        .unwrap_err()
        .into_parts();
    assert_eq!(error, OperationError::Submission);
    returned
}

#[cfg(test)]
pub(super) fn start_job<P>(state: &mut Engine, job: Job<P>) -> Job<P> {
    let job = submit_job(state, job).unwrap();
    state.executing(job.id()).unwrap();
    job
}

#[cfg(test)]
pub(super) fn prepare_open(state: &mut Engine, key: Key) -> ReadJob<ModelFile> {
    state.prepare_read(key).unwrap().unwrap()
}

#[cfg(test)]
pub(super) fn assert_read_miss(state: &mut Engine, key: Key) {
    assert!(state.prepare_read::<ModelFile>(key).unwrap().is_none());
}

#[cfg(test)]
pub(super) fn empty_private() -> PrivateFile<ModelFile> {
    PrivateFile::new(ModelFile::new(Vec::new()))
}

#[cfg(test)]
pub(super) fn write_upload(
    state: &mut Engine,
    key: Key,
    body: &[u8],
) -> (UploadId, PrivateFile<ModelFile>) {
    let upload = state.begin_upload(key, body.len() as u64).unwrap();
    let private = setup(state, upload).unwrap();
    let job = state.prepare_write(upload, private, body).unwrap();
    let job = start_job(state, job);
    let completion = job.execute(|file, bytes| file.write(bytes));
    state.finished(completion.receipt()).unwrap();
    let applied = state.apply_write(completion).unwrap();
    assert!(applied.delivered);
    assert_eq!(applied.outcome.written_bytes(), body.len());
    (upload, applied.private)
}

/// Applies an open with an empty modeled descriptor on a hit. The caller must settle the pin.
#[cfg(test)]
pub(super) fn open_model_read(
    state: &mut Engine,
    key: Key,
) -> Result<Option<PinnedRead<ModelFile>>, Error> {
    let Some(job) = state.prepare_read(key)? else {
        return Ok(None);
    };
    let job = submit_job(state, job)?;
    state.executing(job.id())?;

    let completion = job.open(|_| OpenResult::Opened(ModelFile::new(Vec::new())));
    state.finished(completion.receipt())?;
    let applied = state
        .apply_read(completion, &mut [])
        .map_err(|rejected| rejected.into_parts().0)?;
    Ok(Some(applied.read))
}

/// Consumes the modeled read and applies any required close, releasing the pin.
#[cfg(test)]
pub(super) fn close_model_read(
    state: &mut Engine,
    read: PinnedRead<ModelFile>,
) -> Result<(), Error> {
    if let Some(job) = state
        .prepare_close(Closing::Read(read))
        .map_err(|rejected| rejected.into_parts().0)?
    {
        let job = submit_job(state, job)?;
        state.executing(job.id())?;
        let completion = job.close();
        state.finished(completion.receipt())?;
        state
            .apply_close(completion)
            .map_err(|rejected| rejected.into_parts().0)?;
    }
    Ok(())
}

/// Publishes a zero-filled body with a semantic version digest. Use this for value identity and
/// ownership, not byte integrity. The fixed read histories use real body digests.
#[cfg(test)]
pub(super) fn publish(
    state: &mut Engine,
    key: Key,
    body_bytes: u64,
    digest: Digest,
) -> Result<(), Error> {
    let upload = state.begin_upload(key, body_bytes)?;
    publish_reserved(state, upload, body_bytes, digest)
}

#[cfg(test)]
fn write_chunk(
    state: &mut Engine,
    upload: UploadId,
    private: PrivateFile<ModelFile>,
    bytes: &[u8],
) -> Result<PrivateFile<ModelFile>, Error> {
    let job = issue_write(state, upload, private, bytes, 0)?;
    let applied = complete_write(state, job, false, 0)?;
    require(applied.delivered, "complete write accepted")?;
    Ok(applied.private)
}

#[cfg(test)]
fn publish_reserved(
    state: &mut Engine,
    upload: UploadId,
    body_bytes: u64,
    digest: Digest,
) -> Result<(), Error> {
    let mut private = setup(state, upload)?;
    let buffer = [0; kuna_engine::TRANSFER_BYTES];
    let mut written_bytes = 0;
    loop {
        let count_bytes = usize::try_from((body_bytes - written_bytes).min(buffer.len() as u64))
            .expect("chunk length is bounded by the usize buffer capacity");
        private = write_chunk(state, upload, private, &buffer[..count_bytes])?;
        written_bytes += count_bytes as u64;
        if written_bytes == body_bytes {
            break;
        }
    }
    state.seal(upload, digest)?;
    finish_publication(state, upload, private)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use std::collections::BTreeSet;
    use std::io;

    use kuna_core::Config;
    use kuna_engine::{AdmissionProgress, AdmissionStart, WriteFailure};

    use super::*;
    use crate::simulation::{MODEL_CONFIG, MODEL_ENGINE_LIMITS};

    #[test]
    fn sim_owned_write_rejection_partial_error_and_unapplied_credit_control() {
        for (terminal_write, expected_failure) in [
            (Err(io::ErrorKind::StorageFull), WriteFailure::DiskFull),
            (Ok(0), WriteFailure::WriteZero),
            (Err(io::ErrorKind::Other), WriteFailure::Io),
        ] {
            check_partial_write(terminal_write, expected_failure);
        }
    }

    fn check_partial_write(
        terminal_write: Result<usize, io::ErrorKind>,
        expected_failure: WriteFailure,
    ) {
        let mut state = Engine::new(MODEL_CONFIG, MODEL_ENGINE_LIMITS).unwrap();
        let upload = state.begin_upload(key_for(0), 4).unwrap();
        let private = empty_private();
        let job = state.prepare_write(upload, private, b"abcd").unwrap();
        check_transfers(&state.operations(), [1, 0, 0, 0]).unwrap();
        let returned = reject_job(&mut state, job);
        check_transfers(&state.operations(), [1, 0, 0, 0]).unwrap();
        let private = state.rollback_write(returned).unwrap();
        assert!(private.file().get_ref().is_empty());
        check_transfers(&state.operations(), [0; 4]).unwrap();

        let mut request_buffer = *b"abcd";
        let job = state
            .prepare_write(upload, private, &request_buffer)
            .unwrap();
        request_buffer.fill(b'x');
        let mut queued = None;
        let operation = state
            .submit(job, |job| {
                queued = Some(job);
                Submission::Accepted
            })
            .unwrap();
        check_transfers(&state.operations(), [0, 1, 0, 0]).unwrap();
        state.executing(operation).unwrap();
        let mut calls = 0;
        let completion = queued.unwrap().execute(|file, bytes| {
            calls += 1;
            match calls {
                1 => {
                    assert_eq!(bytes, b"abcd");
                    file.write(&bytes[..3])
                }
                2 => {
                    assert_eq!(bytes, b"d");
                    terminal_write.map_err(io::Error::from)
                }
                _ => panic!("write retried after {expected_failure:?}"),
            }
        });
        assert_eq!(calls, 2);
        assert_eq!(state.upload(upload).unwrap().written_bytes(), 0);
        assert_eq!(state.inspect(0).reserved_bytes, 52);
        let (error, completion) = state.apply_write(completion).err().unwrap().into_parts();
        assert_eq!(error, OperationError::State);
        check_transfers(&state.operations(), [0, 0, 1, 0]).unwrap();
        let receipt = completion.receipt();
        assert!(state.finished(receipt).unwrap());
        assert!(!state.finished(receipt).unwrap());
        check_unapplied_transfer(&state);

        let AppliedWrite { private, outcome, delivered } = state.apply_write(completion).unwrap();
        assert!(delivered);
        assert_eq!(outcome.written_bytes(), 3);
        assert_eq!(outcome.failure(), Some(expected_failure));
        assert_eq!(private.file().get_ref(), b"abc");
        assert_eq!(private.digest(), ABC_DIGEST);
        assert_eq!(state.upload(upload).unwrap().written_bytes(), 3);
        assert!(!state.finished(receipt).unwrap());
        check_transfers(&state.operations(), [0; 4]).unwrap();
        drop(private);
        let garbage = state.cancel_upload(upload).unwrap();
        assert_eq!(state.inspect(0).stored_bytes, 52);
        cleanup(&mut state, garbage).unwrap();
        assert_eq!(state.inspect(0).stored_bytes, 0);
        publish(&mut state, key_for(0), 4, digest_for(1)).unwrap();
        assert_eq!(state.inspect(0).stored_bytes, 52);
        check_transfers(&state.operations(), [0; 4]).unwrap();
        audit_core_records(&state).unwrap();
    }

    fn assert_cleanup_blocked(state: &mut Engine, entry: EntryId) {
        assert!(!state.can_cleanup(entry));
        assert_eq!(
            state.prepare_cleanup(entry).err(),
            Some(OperationError::State)
        );
    }

    #[test]
    fn sim_cancelled_write_keeps_cleanup_blocked_through_late_result_and_slot_reuse() {
        let mut config = MODEL_CONFIG;
        config.uploads_max = 1;
        let mut state = Engine::new(config, MODEL_ENGINE_LIMITS).unwrap();
        let old = state.begin_upload(key_for(0), 4).unwrap();
        let pending = issue_write(&mut state, old, empty_private(), b"body", 0).unwrap();
        let entry = state.cancel_upload(old).unwrap();
        let replacement = state.begin_upload(key_for(1), 4).unwrap();
        assert_eq!(old.slot(), replacement.slot());
        assert_ne!(old.generation(), replacement.generation());
        assert_cleanup_blocked(&mut state, entry);
        let AppliedWrite { private: returned, delivered, .. } =
            complete_write(&mut state, pending, false, 0).unwrap();
        assert!(!delivered);
        assert_eq!(state.upload(replacement).unwrap().written_bytes(), 0);
        assert_eq!(state.inspect(0).stored_bytes, 52);
        drop(returned);
        cleanup(&mut state, entry).unwrap();
        let returned = write_chunk(&mut state, replacement, empty_private(), b"next").unwrap();
        state.seal(replacement, digest_for(2)).unwrap();
        finish_publication(&mut state, replacement, returned).unwrap();
        assert_eq!(charges(&state), (0, 52));
        check_transfers(&state.operations(), [0; 4]).unwrap();
    }

    #[test]
    fn sim_private_write_credit_and_buffer_exhaustion_return_resources() {
        for (limits, expected) in TRANSFER_PRESSURE {
            let mut state = Engine::new(MODEL_CONFIG, limits).unwrap();
            let first = state.begin_upload(key_for(0), 1).unwrap();
            let second = state.begin_upload(key_for(1), 1).unwrap();
            let job = state
                .prepare_write(first, PrivateFile::new(11_u32), b"a")
                .unwrap();
            let (error, returned) = state
                .prepare_write(second, PrivateFile::new(22_u32), b"b")
                .err()
                .unwrap()
                .into_parts();
            assert_eq!(error, expected);
            assert_eq!(*returned.file(), 22);
            assert_eq!(state.upload(second).unwrap().written_bytes(), 0);
            assert_eq!(state.operations().preparing, 1);
            assert_eq!(state.operations().buffers_available, 0);
            let first = state.rollback_write(job).unwrap();
            assert_eq!(*first.file(), 11);
            let job = state.prepare_write(second, returned, b"b").unwrap();
            let returned = state.rollback_write(job).unwrap();
            assert_eq!(*returned.file(), 22);
            assert_eq!(state.operations().available, limits.operations_max);
            assert_eq!(state.operations().buffers_available, 1);
        }
    }

    #[test]
    fn sim_lifecycle_fences_physical_namespace_until_application_and_preserves_pins() {
        for succeeds in [false, true] {
            let mut state = Engine::new(MODEL_CONFIG, MODEL_ENGINE_LIMITS).unwrap();
            publish(&mut state, key_for(0), 3, digest_for(1)).unwrap();
            let old = state.lookup(key_for(0)).unwrap();
            let old_reader = open_model_read(&mut state, key_for(0)).unwrap().unwrap();

            let upload = state.begin_upload(key_for(0), 4).unwrap();
            let private = setup(&mut state, upload).unwrap();
            let private = write_chunk(&mut state, upload, private, b"next").unwrap();
            state.seal(upload, digest_for(2)).unwrap();

            let job = state.prepare_publication(upload, private).unwrap();
            let owners = [NamespaceOwner::Publication(job.id())];
            check_lifecycle(&state.operations(), [1, 0, 0, 0], &owners).unwrap();
            let rejected = reject_job(&mut state, job);
            let private = state.rollback_publication(rejected).unwrap();
            assert_read_miss(&mut state, key_for(1));

            let job = state.prepare_publication(upload, private).unwrap();
            let owners = [NamespaceOwner::Publication(job.id())];
            let job = submit_job(&mut state, job).unwrap();
            check_lifecycle(&state.operations(), [0, 1, 0, 0], &owners).unwrap();

            state.executing(job.id()).unwrap();
            let mut namespace_version = 1;
            let completion = job.publish(|_, _, _| {
                if succeeds {
                    namespace_version = 2;
                }
                succeeds
            });

            // A completed physical effect alone cannot permit conflicting work or return a credit.
            check_lifecycle(&state.operations(), [0, 0, 1, 0], &owners).unwrap();
            let receipt = completion.receipt();
            assert!(state.finished(receipt).unwrap());
            check_lifecycle(&state.operations(), [0, 0, 0, 1], &owners).unwrap();

            let mut premature = state.operations();
            premature.awaiting_application = 0;
            premature.available += 1;
            assert!(check_lifecycle(&premature, [0, 0, 0, 1], &owners).is_err());

            let before = state.operations();
            assert_eq!(state.operations(), before);
            assert_open_conflict(&mut state, key_for(0));
            assert!(state.prepare_eviction(4).unwrap().is_none());
            assert_eq!(state.cancel_upload(upload), Err(Failure::State));
            assert_eq!(state.lookup(key_for(0)), Some(old));
            assert_eq!(state.entry(old).unwrap().value().digest(), digest_for(1));
            assert_eq!(charges(&state), (52, 51));

            assert_eq!(state.apply_publication(completion).unwrap(), succeeds);
            assert!(!state.finished(receipt).unwrap());
            check_lifecycle(&state.operations(), [0; 4], &[]).unwrap();

            assert_eq!(namespace_version, if succeeds { 2 } else { 1 });
            let visible = state.lookup(key_for(0)).unwrap();
            assert_eq!(
                state.entry(visible).unwrap().value().digest(),
                digest_for(namespace_version)
            );
            assert_eq!(state.reader(old_reader.reader()).unwrap().entry(), old);
            assert_eq!(state.inspect(0).stored_bytes, 103);

            if !succeeds {
                let garbage = state
                    .entries()
                    .find(|entry| entry.state() == EntryState::Garbage)
                    .unwrap()
                    .id();
                cleanup_outcome(&mut state, garbage, false).unwrap();
                assert_eq!(state.inspect(0).stored_bytes, 103);

                let job = state.prepare_cleanup(garbage).unwrap();
                let job = start_job(&mut state, job);
                let completion = execute_cleanup(job, garbage, true).unwrap();

                assert!(state.finished(completion.receipt()).unwrap());
                assert_eq!(state.inspect(0).stored_bytes, 103);

                state.apply_cleanup(completion).unwrap();
                assert_eq!(state.inspect(0).stored_bytes, 51);
            }

            close_model_read(&mut state, old_reader).unwrap();
            assert_eq!(
                state.inspect(0).stored_bytes,
                if succeeds { 52 } else { 51 }
            );

            let reader = open_model_read(&mut state, key_for(0)).unwrap().unwrap();
            close_model_read(&mut state, reader).unwrap();
            publish(&mut state, key_for(1), 2, digest_for(3)).unwrap();
            assert!(state.lookup(key_for(1)).is_some());
        }
    }

    #[test]
    fn sim_read_open_eviction_and_lost_publication_own_the_same_namespace_fence() {
        let mut state = Engine::new(MODEL_CONFIG, MODEL_ENGINE_LIMITS).unwrap();
        publish(&mut state, key_for(0), 3, digest_for(1)).unwrap();
        let job = prepare_open(&mut state, key_for(0));
        assert_eq!(
            state.prepare_read::<ModelFile>(key_for(0)).err(),
            Some(OperationError::Core(Failure::Busy))
        );
        assert!(state.prepare_eviction(4).unwrap().is_none());
        assert_eq!(state.begin_upload(key_for(0), 1), Err(Failure::Busy));
        state.rollback_read(job).unwrap();

        let job = state.prepare_eviction(4).unwrap().unwrap();
        assert_open_conflict(&mut state, key_for(0));
        let job = start_job(&mut state, job);
        let completion = job.evict(|_| false);
        state.finished(completion.receipt()).unwrap();
        assert!(!state.apply_eviction(completion).unwrap());
        assert_eq!(state.inspect(0).stored_bytes, 51);
        let upload = state.begin_upload(key_for(0), 4).unwrap();
        let private = setup(&mut state, upload).unwrap();
        let file = write_chunk(&mut state, upload, private, b"next").unwrap();
        let job = state.prepare_publication(upload, file).unwrap();
        let owners = [NamespaceOwner::Publication(job.id())];
        let job = start_job(&mut state, job);
        let completion = job.publish(|_, _, _| true);

        // Lost delivery leaves the outcome unknown. Neither retry nor resource reclamation is safe.
        drop(completion);
        check_lifecycle(&state.operations(), [0, 0, 1, 0], &owners).unwrap();
        assert_open_conflict(&mut state, key_for(0));
        assert_eq!(
            state.prepare_eviction(4).err(),
            Some(OperationError::Core(Failure::Busy))
        );
        assert_eq!(state.cancel_upload(upload), Err(Failure::State));
        assert_eq!(charges(&state), (52, 51));
        check_conflicts(&state.operations(), &owners).unwrap();
    }

    #[test]
    fn sim_lifecycle_shares_credit_exhaustion_without_taking_transfer_buffers() {
        let mut state =
            Engine::new(MODEL_CONFIG, Limits { operations_max: 1, buffers_max: 1 }).unwrap();
        let first = state.begin_upload(key_for(0), 1).unwrap();
        let second = state.begin_upload(key_for(1), 1).unwrap();
        let job = state.prepare_setup::<ModelFile>(first).unwrap();
        assert_eq!(
            state.prepare_setup::<ModelFile>(second).err(),
            Some(OperationError::OperationsFull)
        );
        let (error, file) = state
            .prepare_write(second, PrivateFile::new(12_u32), b"b")
            .err()
            .unwrap()
            .into_parts();
        assert_eq!(error, OperationError::OperationsFull);
        assert_eq!(*file.file(), 12);
        assert_eq!(state.operations().buffers_available, 1);
        let job = reject_job(&mut state, job);
        assert_eq!(state.operations().preparing, 1);
        state.rollback_setup(job).unwrap();
        assert_eq!(state.operations().available, 1);
        let job = state.prepare_write(second, file, b"b").unwrap();
        assert_eq!(
            state.prepare_setup::<ModelFile>(first).err(),
            Some(OperationError::OperationsFull)
        );
        state.rollback_write(job).unwrap();
        setup(&mut state, first).unwrap();
    }

    #[test]
    fn sim_private_jobs_reject_a_different_generation_with_the_same_charge() {
        for unlink in [None, Some(false), Some(true)] {
            let mut state = Engine::new(MODEL_CONFIG, MODEL_ENGINE_LIMITS).unwrap();
            let first = state.begin_upload(key_for(0), 4).unwrap();
            let old = state.cancel_upload(first).unwrap();
            cleanup(&mut state, old).unwrap();
            let next = state.begin_upload(key_for(0), 4).unwrap();
            let entry = state.upload(next).unwrap().entry();
            assert_eq!(old.slot(), entry.slot());
            assert_ne!(old.generation(), entry.generation());

            if let Some(succeeds) = unlink {
                state.cancel_upload(next).unwrap();
                let job = state.prepare_cleanup(entry).unwrap();
                let job = start_job(&mut state, job);
                assert!(matches!(
                    execute_cleanup(job, old, succeeds),
                    Err(Error::Check("cleanup physical entry"))
                ));
                assert_eq!(charges(&state), (0, 52));
            } else {
                let job = state.prepare_setup(next).unwrap();
                let job = start_job(&mut state, job);
                assert!(matches!(
                    execute_setup(job, old),
                    Err(Error::Check("setup physical entry"))
                ));
                assert_eq!(charges(&state), (52, 0));
            }
        }
    }

    #[test]
    fn sim_setup_results_retain_created_files_and_settle_only_at_application() {
        for (result, expected_bytes, succeeds) in [
            (
                SetupResult::Created(PrivateFile::new(ModelFile::new(vec![0; 48]))),
                Some(&[0; 48][..]),
                true,
            ),
            (SetupResult::Failed { private: None }, None, false),
            (
                SetupResult::Failed {
                    private: Some(PrivateFile::new(ModelFile::new(vec![7; 7]))),
                },
                Some(&[7; 7][..]),
                false,
            ),
        ] {
            let mut state = Engine::new(MODEL_CONFIG, MODEL_ENGINE_LIMITS).unwrap();
            let upload = state.begin_upload(key_for(0), 8).unwrap();
            let entry = state.upload(upload).unwrap().entry();
            let job = state.prepare_setup(upload).unwrap();
            let job = start_job(&mut state, job);

            let completion = job.setup(|created_entry| {
                assert_eq!(created_entry, entry);
                result
            });
            let receipt = completion.receipt();
            assert!(state.finished(receipt).unwrap());
            check_lifecycle(&state.operations(), [0, 0, 0, 1], &[]).unwrap();
            assert_eq!(charges(&state), (56, 0));
            assert_eq!(state.upload(upload).unwrap().written_bytes(), 0);

            let applied = state.apply_setup(completion).unwrap();
            assert_eq!(applied.succeeded, succeeds);
            assert!(applied.delivered);
            assert_eq!(
                applied
                    .private
                    .as_ref()
                    .map(|private| private.file().get_ref().as_slice()),
                expected_bytes
            );
            assert_eq!(state.upload(upload).is_some(), succeeds);
            assert_eq!(charges(&state), if succeeds { (56, 0) } else { (0, 56) });
            check_lifecycle(&state.operations(), [0; 4], &[]).unwrap();
            assert!(!state.finished(receipt).unwrap());

            drop(applied.private);
            if succeeds {
                state.cancel_upload(upload).unwrap();
            }
            cleanup(&mut state, entry).unwrap();
            assert_eq!(charges(&state), (0, 0));
        }
    }

    #[test]
    fn sim_setup_outlives_cancellation_and_retains_partial_file_and_cleanup_charge() {
        let mut config = MODEL_CONFIG;
        config.uploads_max = 1;
        let mut state = Engine::new(config, MODEL_ENGINE_LIMITS).unwrap();
        let upload = state.begin_upload(key_for(0), 8).unwrap();
        let entry = state.upload(upload).unwrap().entry();
        let job = state.prepare_setup::<ModelFile>(upload).unwrap();
        let job = start_job(&mut state, job);
        state.cancel_upload(upload).unwrap();
        let replacement = state.begin_upload(key_for(1), 4).unwrap();
        assert_eq!(upload.slot(), replacement.slot());
        assert_cleanup_blocked(&mut state, entry);
        let completion = job.setup(|created| {
            assert_eq!(created, entry);
            SetupResult::Failed {
                private: Some(PrivateFile::new(ModelFile::new(vec![7; 7]))),
            }
        });
        let receipt = completion.receipt();
        assert!(state.finished(receipt).unwrap());
        check_lifecycle(&state.operations(), [0, 0, 0, 1], &[]).unwrap();
        assert_eq!(state.inspect(0).stored_bytes, 56);
        let AppliedSetup { private: file, succeeded, delivered } =
            state.apply_setup(completion).unwrap();
        assert!(!succeeded && !delivered);
        assert_eq!(file.as_ref().unwrap().file().get_ref(), &vec![7; 7]);
        assert_eq!(state.upload(replacement).unwrap().written_bytes(), 0);
        assert!(!state.finished(receipt).unwrap());
        drop(file);
        cleanup(&mut state, entry).unwrap();
        assert_eq!(charges(&state), (52, 0));
    }

    #[test]
    fn sim_retention_follows_publication_order() {
        const READS: u32 = 5;
        let values = [('A', 0, 4), ('B', 1, 12), ('C', 2, 20)];
        for (entries_max, disk_bytes_max) in [(2, 180), (3, 120), (3, 180)] {
            let config = Config {
                entries_max,
                disk_bytes_max,
                ..MODEL_CONFIG
            };
            for word in 0..values.len().pow(READS) {
                let mut state = Engine::new(config, MODEL_ENGINE_LIMITS).unwrap();
                let mut prefix = String::new();
                let mut publications = Vec::new();
                let mut expected = BTreeSet::new();
                let mut expected_bytes = 0;

                for place in (0..READS).rev() {
                    let digit = word / values.len().pow(place) % values.len();
                    let (name, index, body_bytes) = values[digit];
                    prefix.push(name);
                    let case = format!("{entries_max} entries, {disk_bytes_max} bytes, {prefix}");

                    let expected_hit = expected.contains(&name);
                    let key = key_for(index);
                    let read = open_model_read(&mut state, key).expect(&case);
                    assert_eq!(
                        read.is_some(),
                        expected_hit,
                        "{case}: expected hit={expected_hit}"
                    );
                    if let Some(read) = read {
                        close_model_read(&mut state, read).expect(&case);
                    }

                    if !expected_hit {
                        publications.push((name, body_bytes));
                        (expected, expected_bytes) = retained_suffix(config, &publications);
                        let upload =
                            reserve_with_eviction(&mut state, key, body_bytes).expect(&case);
                        publish_reserved(&mut state, upload, body_bytes, digest_for(index))
                            .expect(&case);
                    }

                    let actual: BTreeSet<_> = values
                        .into_iter()
                        .filter(|&(_, index, _)| state.lookup(key_for(index)).is_some())
                        .map(|(name, _, _)| name)
                        .collect();
                    assert_eq!(actual, expected, "{case}: expected survivors {expected:?}");
                    let core = state.inspect(0);
                    assert_eq!(
                        (core.stored_bytes, core.reserved_bytes),
                        (expected_bytes, 0),
                        "{case}: expected {expected_bytes} stored bytes and no reservation"
                    );
                    audit_core_records(&state).expect(&case);
                }
            }
        }
    }

    fn retained_suffix(config: Config, publications: &[(char, u64)]) -> (BTreeSet<char>, u64) {
        // With no outstanding pins, only a consecutive suffix can survive. Never skip a
        // publication that doesn't fit to keep a smaller, older one.
        let mut keys = BTreeSet::new();
        let mut stored_bytes = 0;
        for &(name, body_bytes) in publications.iter().rev().take(config.entries_max) {
            let charge = body_bytes + EXPECTED_ENVELOPE_BYTES;
            if stored_bytes + charge > config.disk_bytes_max {
                break;
            }
            keys.insert(name);
            stored_bytes += charge;
        }
        (keys, stored_bytes)
    }

    fn reserve_with_eviction(
        state: &mut Engine,
        key: Key,
        body_bytes: u64,
    ) -> Result<UploadId, Error> {
        let owner = match state.begin_admission(key, body_bytes)? {
            AdmissionStart::Reserved(upload) => return Ok(upload),
            AdmissionStart::Reclaim(owner) => owner,
            AdmissionStart::WaitForPressure => {
                return Err(Error::Check("unexpected competing PUT"));
            }
        };

        // One visit per turn, plus a final turn to reserve after the last unlink.
        for _ in 0..=state.config().entries_max {
            let job = match state.progress_admission(owner, 1)? {
                AdmissionProgress::Reserved(upload) => return Ok(upload),
                AdmissionProgress::Continue => continue,
                AdmissionProgress::Evict(job) => job,
            };
            let job = submit_job(state, job)?;
            state.executing(job.id())?;
            let completion = job.evict(|_| true);
            require(
                state.finished(completion.receipt())?,
                "eviction notification",
            )?;
            let succeeded = state
                .apply_eviction(completion)
                .map_err(|rejected| rejected.into_parts().0)?;
            require(succeeded, "eviction application")?;
        }
        Err(Error::Check("admission did not reserve after a full scan"))
    }

    #[test]
    fn sim_active_reader_pins_replaced_value_and_limits_admission() {
        for body_bytes in [0, 1, 50, kuna_core::OBJECT_BYTES_MAX] {
            let charge_bytes = body_bytes + EXPECTED_ENVELOPE_BYTES;
            let mut state = Engine::new(
                Config {
                    disk_bytes_max: 2 * charge_bytes + 24,
                    entries_max: 4,
                    uploads_max: 2,
                    readers_max: 1,
                },
                MODEL_ENGINE_LIMITS,
            )
            .unwrap();
            publish(&mut state, key_for(0), body_bytes, digest_for(1)).unwrap();
            let reader = open_model_read(&mut state, key_for(0)).unwrap().unwrap();

            publish(&mut state, key_for(0), body_bytes, digest_for(2)).unwrap();
            assert_eq!(state.inspect(0).stored_bytes, 2 * charge_bytes);
            assert_eq!(
                state
                    .entry(state.reader(reader.reader()).unwrap().entry())
                    .unwrap()
                    .value()
                    .digest(),
                digest_for(1)
            );
            assert_eq!(state.begin_upload(key_for(1), 1), Err(Failure::Capacity));

            close_model_read(&mut state, reader).unwrap();
            assert_eq!(state.inspect(0).stored_bytes, charge_bytes);
            let next = state.begin_upload(key_for(1), 1).unwrap();
            let garbage = state.cancel_upload(next).unwrap();
            cleanup(&mut state, garbage).unwrap();
            audit_core_records(&state).unwrap();
        }
    }

    #[test]
    fn sim_restart_between_publication_stages_admits_only_complete_values() {
        use sha2::{Digest as _, Sha256};

        let key = key_for(0);
        let body = b"next";
        let old = (key, 3, Digest::from(Sha256::digest(b"old")));
        let next = (key, 4, Digest::from(Sha256::digest(body)));

        // Only the named value survives a crash, not the running Engine or its private uploads.
        let restart = |(named_key, body_bytes, digest)| {
            let mut state = Engine::new(MODEL_CONFIG, MODEL_ENGINE_LIMITS).unwrap();
            state.recover_value(named_key, body_bytes, digest).unwrap();
            audit_core_records(&state).unwrap();
            state
        };
        let visible = |state: &Engine| {
            let value = state.entry(state.lookup(key).unwrap()).unwrap().value();
            (value.key(), value.body_bytes(), value.digest())
        };

        let mut named = old;
        let mut state = restart(named);
        let upload = state.begin_upload(key, body.len() as u64).unwrap();
        let private = setup(&mut state, upload).unwrap();
        assert_eq!(visible(&state), old);
        assert_eq!(visible(&restart(named)), old, "after setup");

        let private = write_chunk(&mut state, upload, private, body).unwrap();
        assert_eq!(visible(&state), old);
        assert_eq!(visible(&restart(named)), old, "after write");

        state.seal(upload, private.digest()).unwrap();
        assert_eq!(visible(&state), old);
        assert_eq!(visible(&restart(named)), old, "after seal");

        let job = state.prepare_publication(upload, private).unwrap();
        let job = start_job(&mut state, job);
        let completion = job.publish(|file, _, value| {
            assert_eq!(file.get_ref(), body);
            named = (value.key(), value.body_bytes(), value.digest());
            true
        });
        assert_eq!(visible(&state), old);
        assert_eq!(visible(&restart(named)), next, "after rename");

        assert!(apply_publication(&mut state, completion).unwrap());
        assert_eq!(visible(&state), next);
        assert_eq!(visible(&restart(named)), next, "after metadata application");
    }
}
