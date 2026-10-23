//! Upload setup, publication and cleanup payloads on the shared owned-operation lifecycle.
//!
//! Executors return created descriptors even on ordinary initialization failure. Only metadata
//! application permits namespace reuse or charge release. No request record is borrowed.

use kuna_core::{EntryId, EntryState, Failure, RequestId, UploadId, Value};
use serde::Serialize;

use crate::{
    Engine, Namespace, PrivateFile, Rejected, WriteError,
    operation::{Completion, Job, Outcome, Work},
};

/// Physical upload operation, separate from its submission/application phase.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum LifecycleKind {
    /// Create and initialize a private file, returning even a partly initialized descriptor.
    Setup,
    /// Write the sealed envelope and rename while retaining the namespace fence.
    Publish,
    /// Remove an unowned private name after all earlier work has settled.
    Cleanup,
}

/// Bounded coordination facts, independent of the job's owned descriptor.
#[derive(Clone, Copy)]
pub(crate) struct Lifecycle {
    pub(crate) kind: LifecycleKind,
    pub(crate) entry: EntryId,
    pub(crate) upload: Option<UploadId>,
    pub(crate) request: Option<RequestId>,
}

/// Upload execution resources. Only Engine constructs a job containing this payload.
pub struct UploadLifecycle<F> {
    record: Lifecycle,
    value: Value,
    private: Option<PrivateFile<F>>,
}

/// An upload setup/publication/cleanup job, with the same ownership envelope as a body write.
pub type LifecycleJob<F> = Job<UploadLifecycle<F>>;

/// Returned upload resources awaiting metadata application and credit/fence release.
pub type LifecycleCompletion<F> = Completion<UploadLifecycle<F>>;

/// Physical setup result. A failed initialization must still return any created descriptor.
pub struct SetupResult<F> {
    /// Created descriptor, including an empty or partly initialized file on failure.
    pub private: Option<PrivateFile<F>>,
    /// True only if both creation and the initial envelope write completed.
    pub succeeded: bool,
}

/// An applied upload result. Close any returned descriptor before requesting cleanup.
pub struct AppliedLifecycle<F> {
    /// Returned file, if setup created one or publication owned one.
    pub private: Option<PrivateFile<F>>,
    /// Observed physical success. Missing/ambiguous outcomes never become applied results.
    pub succeeded: bool,
    /// Whether the originating upload existed when application began. Cleanup has no upload.
    pub delivered: bool,
}

impl<F> Job<UploadLifecycle<F>> {
    /// Executes setup. Return any created descriptor even if envelope initialization fails.
    /// A panic or lost result retains the coordinator's credit and storage charge.
    pub fn setup(
        mut self,
        create: impl FnOnce(EntryId) -> SetupResult<F>,
    ) -> LifecycleCompletion<F> {
        assert_eq!(self.payload.record.kind, LifecycleKind::Setup);
        let result = create(self.payload.record.entry);
        assert!(
            !result.succeeded || result.private.is_some(),
            "successful setup needs a file"
        );
        self.payload.private = result.private;
        Completion {
            job: self,
            outcome: Outcome::Lifecycle(result.succeeded),
        }
    }

    /// Executes publication against the owned file and immutable sealed facts.
    /// Return false only for an observed failure, never for an unknown rename outcome.
    pub fn publish(
        mut self,
        publish: impl FnOnce(&mut F, EntryId, Value) -> bool,
    ) -> LifecycleCompletion<F> {
        assert_eq!(self.payload.record.kind, LifecycleKind::Publish);
        let private = self
            .payload
            .private
            .as_mut()
            .expect("publication owns its file");
        let succeeded = publish(
            private.file_mut(),
            self.payload.record.entry,
            self.payload.value,
        );
        Completion {
            job: self,
            outcome: Outcome::Lifecycle(succeeded),
        }
    }

    /// Executes private unlink. Confirmed absence counts as success, an unknown outcome does not.
    pub fn cleanup(self, unlink: impl FnOnce(EntryId) -> bool) -> LifecycleCompletion<F> {
        assert_eq!(self.payload.record.kind, LifecycleKind::Cleanup);
        let succeeded = unlink(self.payload.record.entry);
        Completion {
            job: self,
            outcome: Outcome::Lifecycle(succeeded),
        }
    }
}

impl Engine {
    fn claim_lifecycle<F>(
        &mut self,
        record: Lifecycle,
        value: Value,
        private: Option<PrivateFile<F>>,
    ) -> Result<LifecycleJob<F>, Rejected<Option<PrivateFile<F>>>> {
        let slot = match self.available_operation() {
            Ok(slot) => slot,
            Err(error) => {
                return Err(Rejected {
                    error,
                    owned: private,
                });
            }
        };
        let id = self.prepare_operation(slot, Work::Lifecycle(record));
        Ok(Job {
            id,
            payload: UploadLifecycle {
                record,
                value,
                private,
            },
        })
    }

    /// Claims setup ownership before creating the file. No second operation may own the entry.
    /// Cancellation after issue keeps the credit and full charge until application and cleanup.
    pub fn prepare_setup<F>(&mut self, upload: UploadId) -> Result<LifecycleJob<F>, WriteError> {
        let description = self
            .core
            .upload(upload)
            .ok_or(WriteError::Core(Failure::Stale))?;
        if description.state() != kuna_core::UploadState::Receiving
            || description.written_bytes() != 0
            || self.has_pending_entry(description.entry())
        {
            return Err(WriteError::State);
        }
        let value = self
            .core
            .entry(description.entry())
            .ok_or(WriteError::State)?
            .value();
        self.claim_lifecycle(
            Lifecycle {
                kind: LifecycleKind::Setup,
                entry: description.entry(),
                upload: Some(upload),
                request: Some(description.request_id()),
            },
            value,
            None,
        )
        .map_err(|rejected| rejected.error)
    }

    /// Seals a fully written upload and claims publication plus the namespace fence before issue.
    /// Rejection returns the descriptor. A sealed upload can retry preparation, but never unknown I/O.
    pub fn prepare_publication<F>(
        &mut self,
        upload: UploadId,
        private: PrivateFile<F>,
    ) -> Result<LifecycleJob<F>, Rejected<Option<PrivateFile<F>>>> {
        let prepare = (|| {
            if self.namespace.is_some() {
                return Err(WriteError::Core(Failure::Busy));
            }
            let description = self
                .core
                .upload(upload)
                .ok_or(WriteError::Core(Failure::Stale))?;
            if self.has_pending_entry(description.entry()) {
                return Err(WriteError::State);
            }
            if description.state() == kuna_core::UploadState::Receiving {
                self.core
                    .seal(upload, private.digest())
                    .map_err(WriteError::Core)?;
            } else if description.state() != kuna_core::UploadState::Ready {
                return Err(WriteError::State);
            }
            let value = self
                .core
                .entry(description.entry())
                .ok_or(WriteError::State)?
                .value();
            Ok((description, value))
        })();
        let (description, value) = match prepare {
            Ok(facts) => facts,
            Err(error) => {
                return Err(Rejected {
                    error,
                    owned: Some(private),
                });
            }
        };
        let job = self.claim_lifecycle(
            Lifecycle {
                kind: LifecycleKind::Publish,
                entry: description.entry(),
                upload: Some(upload),
                request: Some(description.request_id()),
            },
            value,
            Some(private),
        )?;
        self.namespace = Some(Namespace::Publication(job.id));
        Ok(job)
    }

    /// Claims a garbage entry only after every earlier operation has settled and files were closed.
    /// Close returned setup/write/publication descriptors before preparing cleanup.
    pub fn prepare_cleanup<F>(&mut self, entry: EntryId) -> Result<LifecycleJob<F>, WriteError> {
        let description = self
            .core
            .entry(entry)
            .ok_or(WriteError::Core(Failure::Stale))?;
        if description.state() != EntryState::Garbage || self.has_pending_entry(entry) {
            return Err(WriteError::State);
        }
        self.claim_lifecycle(
            Lifecycle {
                kind: LifecycleKind::Cleanup,
                entry,
                upload: None,
                request: None,
            },
            description.value(),
            None,
        )
        .map_err(|rejected| rejected.error)
    }

    /// Rolls back unissued upload work, returning descriptors and releasing its credit/fence.
    /// Reservations remain owned by the upload until explicit cancellation.
    #[expect(
        clippy::result_large_err,
        reason = "Rollback returns rejected resources without allocation"
    )]
    pub fn rollback_lifecycle<F>(
        &mut self,
        job: LifecycleJob<F>,
    ) -> Result<Option<PrivateFile<F>>, Rejected<LifecycleJob<F>>> {
        if !matches!(self.preparing(job.id), Ok(Work::Lifecycle(_))) {
            return Err(Rejected {
                error: WriteError::State,
                owned: job,
            });
        }
        self.release_operation(job.id);
        Ok(job.payload.private)
    }

    /// Applies physical setup/publication/cleanup before releasing its credit and namespace fence.
    /// Failed unlink retains the charge. Unknown/lost outcomes never reach this method.
    #[expect(
        clippy::result_large_err,
        reason = "Rejected outcomes retain owned resources without allocation"
    )]
    pub fn apply_lifecycle<F>(
        &mut self,
        completion: LifecycleCompletion<F>,
    ) -> Result<AppliedLifecycle<F>, Rejected<LifecycleCompletion<F>>> {
        let (Ok(Work::Lifecycle(record)), Outcome::Lifecycle(succeeded)) =
            (self.awaiting(&completion), completion.outcome)
        else {
            return Err(Rejected {
                error: WriteError::State,
                owned: completion,
            });
        };
        let delivered = record
            .upload
            .is_some_and(|upload| self.core.upload(upload).is_some());
        let applied = match record.kind {
            LifecycleKind::Setup if !succeeded && delivered => self
                .core
                .cancel_upload(record.upload.expect("setup upload"))
                .map(|_| ()),
            LifecycleKind::Setup => Ok(()),
            LifecycleKind::Publish if succeeded => self
                .core
                .published(record.upload.expect("publication upload")),
            LifecycleKind::Publish => self
                .core
                .publication_failed(record.upload.expect("publication upload"))
                .map(|_| ()),
            LifecycleKind::Cleanup if succeeded => self.core.reaped(record.entry),
            LifecycleKind::Cleanup => Ok(()),
        };
        if let Err(error) = applied {
            return Err(Rejected {
                error: WriteError::Core(error),
                owned: completion,
            });
        }
        self.release_operation(completion.job.id);
        Ok(AppliedLifecycle {
            private: completion.job.payload.private,
            succeeded,
            delivered,
        })
    }
}
