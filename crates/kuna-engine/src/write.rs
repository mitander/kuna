//! The caller supplies the private file and its running hash. Engine copies the next chunk into a
//! fixed buffer from its pool. The job owns the file and buffer without borrowing the request,
//! connection or metadata records.
//!
//! The adapter performs one write per call. The job retries interrupted calls and hashes only the
//! bytes written. If a later call fails, the result includes both the byte count and the error.

use std::io;

use kuna_core::{Digest, EntryId, Failure, RequestId, UploadId, UploadState};
use sha2::{Digest as _, Sha256};

use crate::{
    Engine, OperationError, OperationId, Rejected, TRANSFER_BYTES,
    operation::{Completion, Job, Outcome, Work},
};

/// Private-write facts needed to apply physical progress, without borrowing executor resources.
#[derive(Clone, Copy)]
pub(crate) struct Write {
    /// Upload incarnation that owns the private file.
    pub(crate) upload: UploadId,
    /// Original request identity used for delivery.
    pub(crate) request: RequestId,
    /// Entry retaining the private file's charge.
    pub(crate) entry: EntryId,
    /// Applied body length before this write, excluding the envelope.
    pub(crate) offset_bytes: u64,
    /// Offered payload prefix length in the owned transfer buffer.
    pub(crate) count_bytes: usize,
    buffer_slot: usize,
}

/// An exclusively owned private descriptor tracking the digest of physically completed body writes.
/// The adapter initializes its envelope before body work and publishes only after settlement.
pub struct PrivateFile<F> {
    /// Owned descriptor or modeled equivalent.
    pub(crate) file: F,
    hasher: Sha256,
}

impl<F> PrivateFile<F> {
    /// Takes the newly created private file. No body bytes have been hashed yet.
    pub fn new(file: F) -> Self {
        Self { file, hasher: Sha256::new() }
    }

    /// Borrows the descriptor while no job owns it, for envelope initialization or publication.
    /// Body writes must go through an Engine job so their digest and progress agree.
    pub fn file_mut(&mut self) -> &mut F {
        &mut self.file
    }

    /// Observes the owned descriptor without changing write or digest state.
    pub fn file(&self) -> &F {
        &self.file
    }

    /// Finishes a copy of the physically written body digest without consuming ownership.
    /// This does not establish complete length or delivery to a still-active upload.
    pub fn digest(&self) -> Digest {
        self.hasher.clone().finalize().into()
    }

    /// Returns descriptor ownership for closure after settlement or synchronous publication.
    pub fn into_inner(self) -> F {
        self.file
    }
}

/// Private-body execution resources. Only Engine can construct a job containing this payload.
pub struct PrivateWrite<F> {
    /// Private descriptor to return on completion or rollback.
    pub(crate) private: PrivateFile<F>,
    /// Fixed transfer buffer containing the offered prefix.
    pub(crate) buffer: Box<[u8]>,
    /// Initialized prefix of the buffer offered to the writer.
    pub(crate) count_bytes: usize,
}

/// A private-write job owning its descriptor, digest and fixed buffer through execution.
pub type WriteJob<F> = Job<PrivateWrite<F>>;

/// Returned private-write resources awaiting metadata application and buffer/credit release.
pub type WriteCompletion<F> = Completion<PrivateWrite<F>>;

/// A known physical outcome. Partial successful bytes remain distinct from the final error.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct WriteOutcome {
    /// Successful prefix, even when a later attempt fails.
    pub(crate) written_bytes: usize,
    /// Terminal write failure, if the offered prefix was not fully written.
    pub(crate) failure: Option<WriteFailure>,
}

/// Static, path-free classifications of ordinary private-write failures.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum WriteFailure {
    /// The adapter reported storage exhaustion after any successful prefix.
    DiskFull,
    /// A write returned zero before the requested prefix was complete.
    WriteZero,
    /// Another I/O failure occurred after any successful prefix.
    Io,
}

impl WriteOutcome {
    /// Counts bytes actually written and hashed, including a successful prefix before an error.
    pub fn written_bytes(self) -> usize {
        self.written_bytes
    }

    /// Returns the final failure, or None only when every requested byte was written.
    pub fn failure(self) -> Option<WriteFailure> {
        self.failure
    }
}

impl<F> Job<PrivateWrite<F>> {
    /// Executes on the exclusively owned descriptor. Known outcomes return every resource.
    /// The adapter must obey Write's count contract and return the actual successful prefix.
    /// Interrupted calls retry. A panic or lost job does not settle its coordinator record.
    ///
    /// # Panics
    /// Panics if the adapter violates Write's contract by reporting more bytes than it received.
    pub fn execute(
        mut self,
        mut write: impl FnMut(&mut F, &[u8]) -> io::Result<usize>,
    ) -> WriteCompletion<F> {
        let mut written_bytes = 0;
        let mut failure = None;
        while written_bytes < self.payload.count_bytes {
            let bytes = &self.payload.buffer[written_bytes..self.payload.count_bytes];
            match write(&mut self.payload.private.file, bytes) {
                Ok(0) => {
                    failure = Some(WriteFailure::WriteZero);
                    break;
                }
                Ok(count) => {
                    assert!(
                        count <= bytes.len(),
                        "write adapter returned an impossible count"
                    );
                    self.payload.private.hasher.update(&bytes[..count]);
                    written_bytes += count;
                }
                Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
                Err(error) => {
                    failure = Some(if error.kind() == io::ErrorKind::StorageFull {
                        WriteFailure::DiskFull
                    } else {
                        WriteFailure::Io
                    });
                    break;
                }
            }
        }
        Completion {
            job: self,
            outcome: Outcome::Write(WriteOutcome { written_bytes, failure }),
        }
    }
}

/// A fully applied completion. The descriptor and digest may now return to an active request.
/// Retain the private file for more work or explicitly close it before cleanup. Dropping this
/// result can close the descriptor but does not settle the upload or its storage charge.
///
/// ```compile_fail
/// #![deny(unused_must_use)]
/// use kuna_engine::{Engine, WriteCompletion};
/// fn discard(engine: &mut Engine, completion: WriteCompletion<()>) {
///     engine.apply_write(completion).unwrap();
/// }
/// ```
#[must_use = "retain or explicitly close the returned private file before cleanup, dropping it does not settle the storage charge"]
pub struct AppliedWrite<F> {
    /// Returned descriptor and digest, no longer owned by a pending operation.
    pub private: PrivateFile<F>,
    /// Actual successful prefix and final failure, independent of response delivery.
    pub outcome: WriteOutcome,
    /// Whether the original upload accepted progress. False skips delivery, not settlement.
    pub delivered: bool,
}

impl Engine {
    /// Copies offered bytes into a fixed buffer and returns a job owning that buffer and a credit.
    /// Supply this upload's initialized private file and no more than [`TRANSFER_BYTES`] or its
    /// remaining body length. Overlapping work, wrong phases, excessive lengths and pool exhaustion
    /// reject the offer without changing metadata. Rejection returns the private file unchanged.
    /// Even an empty body holds a credit until rollback or completion application.
    pub fn prepare_write<F>(
        &mut self,
        upload: UploadId,
        private: PrivateFile<F>,
        bytes: &[u8],
    ) -> Result<WriteJob<F>, Rejected<PrivateFile<F>>> {
        match self.prepare_write_resources(upload, bytes) {
            Ok((id, buffer)) => Ok(Job {
                id,
                payload: PrivateWrite {
                    private,
                    buffer,
                    count_bytes: bytes.len(),
                },
            }),
            Err(error) => Err(Rejected { error, owned: private }),
        }
    }

    /// Retires an unsubmitted/rejected write, returning its file and digest without applying bytes.
    /// Only a Preparing job from this Engine can roll back. Rejection returns the job unchanged.
    #[expect(
        clippy::result_large_err,
        reason = "Rollback returns inline resources without allocation"
    )]
    pub fn rollback_write<F>(
        &mut self,
        job: WriteJob<F>,
    ) -> Result<PrivateFile<F>, Rejected<WriteJob<F>>> {
        let Ok(Work::Write(write)) = self.preparing(job.id) else {
            return Err(Rejected { error: OperationError::State, owned: job });
        };

        self.return_buffer(write.buffer_slot, job.payload.buffer);
        self.release_operation(job.id);
        Ok(job.payload.private)
    }

    /// Applies matching physical results exactly once, including prefixes completed before failure.
    /// Cancellation suppresses delivery, not settlement. Invalid outcomes retain owned resources.
    #[expect(
        clippy::result_large_err,
        reason = "Rejected outcomes retain resources without allocation"
    )]
    pub fn apply_write<F>(
        &mut self,
        completion: WriteCompletion<F>,
    ) -> Result<AppliedWrite<F>, Rejected<WriteCompletion<F>>> {
        let (Ok(Work::Write(write)), Outcome::Write(outcome)) =
            (self.awaiting(&completion), completion.outcome)
        else {
            return Err(Rejected {
                error: OperationError::State,
                owned: completion,
            });
        };

        let delivered = match self.core.wrote(
            write.upload,
            write.offset_bytes,
            outcome.written_bytes as u64,
        ) {
            Ok(delivered) => delivered,
            Err(error) => {
                return Err(Rejected {
                    error: OperationError::Core(error),
                    owned: completion,
                });
            }
        };

        self.return_buffer(write.buffer_slot, completion.job.payload.buffer);
        self.release_operation(completion.job.id);
        Ok(AppliedWrite {
            private: completion.job.payload.private,
            outcome,
            delivered,
        })
    }

    fn prepare_write_resources(
        &mut self,
        upload: UploadId,
        bytes: &[u8],
    ) -> Result<(OperationId, Box<[u8]>), OperationError> {
        let description = self
            .core
            .upload(upload)
            .ok_or(OperationError::Core(Failure::Stale))?;
        if description.state() != UploadState::Receiving {
            return Err(OperationError::Core(Failure::State));
        }
        if self.has_pending_entry(description.entry()) {
            return Err(OperationError::State);
        }
        let value = self
            .core
            .entry(description.entry())
            .ok_or(OperationError::State)?
            .value();
        if bytes.len() > TRANSFER_BYTES {
            return Err(OperationError::Length);
        }
        let remaining_body_bytes = value.body_bytes() - description.written_bytes();
        if bytes.len() as u64 > remaining_body_bytes {
            return Err(OperationError::Length);
        }

        let slot = self.available_operation()?;
        let buffer_slot = self
            .buffers
            .iter()
            .position(Option::is_some)
            .ok_or(OperationError::BuffersFull)?;

        let mut buffer = self.buffers[buffer_slot]
            .take()
            .expect("selected an available buffer");
        buffer[..bytes.len()].copy_from_slice(bytes);
        let id = self.prepare_operation(
            slot,
            Work::Write(Write {
                upload,
                request: description.request_id(),
                entry: description.entry(),
                offset_bytes: description.written_bytes(),
                count_bytes: bytes.len(),
                buffer_slot,
            }),
        );
        Ok((id, buffer))
    }
}
