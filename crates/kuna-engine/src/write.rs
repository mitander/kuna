//! Owned private-write payloads. Executors return resources on success and ordinary failure.
//!
//! The adapter supplies a single write syscall. This module owns retry, actual prefix accounting
//! and hashing. No job borrows a request, connection buffer or metadata record.

use std::io;

use kuna_core::Digest;
use sha2::{Digest as _, Sha256};

use crate::operation::{Completion, Job, Outcome};

/// An exclusively owned private descriptor and the digest state of its physically completed body writes.
/// The adapter writes the initial envelope before issuing body work and publishes only after settlement.
pub struct PrivateFile<F> {
    pub(crate) file: F,
    hasher: Sha256,
}

impl<F> PrivateFile<F> {
    /// Takes the newly created private file. No body bytes have been hashed yet.
    pub fn new(file: F) -> Self {
        Self {
            file,
            hasher: Sha256::new(),
        }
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
    pub(crate) private: PrivateFile<F>,
    pub(crate) buffer: Box<[u8]>,
    pub(crate) count_bytes: usize,
}

/// A private-write job owning its descriptor, digest and fixed buffer through execution.
pub type WriteJob<F> = Job<PrivateWrite<F>>;

/// Returned private-write resources awaiting metadata application and buffer/credit release.
pub type WriteCompletion<F> = Completion<PrivateWrite<F>>;

/// A known physical outcome. Partial successful bytes remain distinct from the final error.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct WriteOutcome {
    pub(crate) written_bytes: usize,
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
    /// Executes against the exclusively owned descriptor and returns every resource on known outcomes.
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
            outcome: Outcome::Write(WriteOutcome {
                written_bytes,
                failure,
            }),
        }
    }
}

/// Resources returned when preparation, submission, rollback or application is rejected.
/// The caller retains the value and must not infer that a pending operation was settled.
pub struct Rejected<T> {
    pub(crate) error: crate::OperationError,
    pub(crate) owned: T,
}

impl<T> std::fmt::Debug for Rejected<T> {
    fn fmt(&self, output: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        // Errors may be logged. Owned files, buffers and payloads must stay out of diagnostics.
        std::fmt::Debug::fmt(&self.error, output)
    }
}

impl<T> Rejected<T> {
    /// Returns the rejection and the unchanged owned input for explicit retry or retirement.
    pub fn into_parts(self) -> (crate::OperationError, T) {
        (self.error, self.owned)
    }
}

/// A fully applied completion. The descriptor and digest may now return to an active request.
pub struct AppliedWrite<F> {
    /// Returned descriptor and digest, no longer owned by a pending operation.
    pub private: PrivateFile<F>,
    /// Actual successful prefix and final failure, independent of response delivery.
    pub outcome: WriteOutcome,
    /// Whether the originating upload accepted progress. False suppresses delivery, not settlement.
    pub delivered: bool,
}
