//! Upload setup, publication and cleanup payloads on the shared owned-operation lifecycle.
//!
//! Executors return created descriptors even on ordinary initialization failure. Only metadata
//! application permits namespace reuse or charge release. No request record is borrowed.

use kuna_core::{EntryId, EntryState, Failure, RequestId, UploadId, Value};

use crate::{
    Engine, OperationError, PrivateFile, Rejected,
    operation::{Completion, Job, Outcome, Work},
};

/// Upload lifecycle, separate from its submission/application phase and inspection label.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(crate) enum UploadKind {
    Setup,
    Publish,
    Cleanup,
}

/// Bounded coordination facts, independent of the job's owned descriptor.
#[derive(Clone, Copy)]
pub(crate) struct Lifecycle {
    pub(crate) kind: UploadKind,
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
pub enum SetupResult<F> {
    /// Creation and the initial envelope write completed, retaining the initialized file.
    Created(PrivateFile<F>),
    /// A known creation or initialization failure, retaining any file created before failure.
    Failed {
        /// Created descriptor, including an empty or partly initialized file on failure.
        private: Option<PrivateFile<F>>,
    },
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
    ///
    /// # Panics
    /// Panics for a job not from [`Engine::prepare_setup`].
    /// Submit before execution. Apply its start notification before recording the returned result.
    pub fn setup(
        mut self,
        create: impl FnOnce(EntryId) -> SetupResult<F>,
    ) -> LifecycleCompletion<F> {
        assert_eq!(self.payload.record.kind, UploadKind::Setup);

        let succeeded = match create(self.payload.record.entry) {
            SetupResult::Created(private) => {
                self.payload.private = Some(private);
                true
            }
            SetupResult::Failed { private } => {
                self.payload.private = private;
                false
            }
        };
        Completion {
            job: self,
            outcome: Outcome::Lifecycle(succeeded),
        }
    }

    /// Executes publication against the owned file and immutable sealed facts.
    /// Return false only for an observed failure, never for an unknown rename outcome.
    ///
    /// # Panics
    /// Panics unless this is a job from [`Engine::prepare_publication`]. Submit before execution.
    /// Acceptance makes publication noncancellable before another owner transition can run.
    /// Apply its start notification before recording the returned result.
    pub fn publish(
        mut self,
        publish: impl FnOnce(&mut F, EntryId, Value) -> bool,
    ) -> LifecycleCompletion<F> {
        assert_eq!(self.payload.record.kind, UploadKind::Publish);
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
    ///
    /// # Panics
    /// Panics unless this is a job from [`Engine::prepare_cleanup`]. Submit before execution and
    /// apply its start notification before recording the returned result.
    pub fn cleanup(self, unlink: impl FnOnce(EntryId) -> bool) -> LifecycleCompletion<F> {
        assert_eq!(self.payload.record.kind, UploadKind::Cleanup);

        let succeeded = unlink(self.payload.record.entry);
        Completion {
            job: self,
            outcome: Outcome::Lifecycle(succeeded),
        }
    }
}

impl<F> Completion<UploadLifecycle<F>> {
    /// Closes publication's descriptor on the executing thread before delivering its known result.
    /// The original credit, namespace fence and charge remain held until metadata application.
    /// Setup must return its descriptor instead. Panics if this is not a publication completion.
    pub fn close_publication_file(mut self) -> Self {
        assert_eq!(self.job.payload.record.kind, UploadKind::Publish);
        drop(self.job.payload.private.take());
        self
    }
}

impl Engine {
    // Preserve the input's ownership shape on rejection. Only a claimed job stores an optional file.
    fn claim_lifecycle<F, P: Into<Option<PrivateFile<F>>>>(
        &mut self,
        record: Lifecycle,
        value: Value,
        private: P,
    ) -> Result<LifecycleJob<F>, Rejected<P>> {
        let slot = match self.available_operation() {
            Ok(slot) => slot,
            Err(error) => {
                return Err(Rejected { error, owned: private });
            }
        };

        let id = self.prepare_operation(slot, Work::Lifecycle(record));
        Ok(Job {
            id,
            payload: UploadLifecycle { record, value, private: private.into() },
        })
    }

    /// Claims setup ownership before creating the file. The caller must not already have created
    /// this upload's private file. Checks zero applied body bytes and rejects pending entry work,
    /// but cannot detect an earlier settled setup. Cancellation after issue keeps the credit until
    /// application and the full storage charge until successful cleanup is applied.
    pub fn prepare_setup<F>(
        &mut self,
        upload: UploadId,
    ) -> Result<LifecycleJob<F>, OperationError> {
        let description = self
            .core
            .upload(upload)
            .ok_or(OperationError::Core(Failure::Stale))?;
        if description.state() != kuna_core::UploadState::Receiving
            || description.written_bytes() != 0
            || self.has_pending_entry(description.entry())
        {
            return Err(OperationError::State);
        }
        let value = self
            .core
            .entry(description.entry())
            .ok_or(OperationError::State)?
            .value();

        self.claim_lifecycle(
            Lifecycle {
                kind: UploadKind::Setup,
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
    /// Supply this upload's private file after all body writes apply. Sealing uses its body digest.
    /// Rejection returns the descriptor. If sealing succeeds but credits are exhausted, the upload
    /// stays Ready and can retry preparation with the same file. Preparation performs no I/O.
    /// Accepted submission makes publication noncancellable. Never retry unknown publication I/O.
    pub fn prepare_publication<F>(
        &mut self,
        upload: UploadId,
        private: PrivateFile<F>,
    ) -> Result<LifecycleJob<F>, Rejected<PrivateFile<F>>> {
        let preparation = (|| {
            let description = self
                .core
                .upload(upload)
                .ok_or(OperationError::Core(Failure::Stale))?;
            if self.has_pending_entry(description.entry()) {
                return Err(OperationError::State);
            }

            let key = self
                .core
                .entry(description.entry())
                .ok_or(OperationError::State)?
                .value()
                .key();
            if self.has_namespace_conflict(key) {
                return Err(OperationError::Core(Failure::Busy));
            }

            if description.state() == kuna_core::UploadState::Receiving {
                self.core
                    .seal(upload, private.digest())
                    .map_err(OperationError::Core)?;
            } else if description.state() != kuna_core::UploadState::Ready {
                return Err(OperationError::State);
            }
            // Sealing fills the digest. Copy execution facts after that transition, not when
            // checking the key-local conflict above.
            let value = self
                .core
                .entry(description.entry())
                .expect("sealed entry")
                .value();
            Ok((description, value))
        })();
        let (description, value) = match preparation {
            Ok(facts) => facts,
            Err(error) => {
                return Err(Rejected { error, owned: private });
            }
        };

        self.claim_lifecycle(
            Lifecycle {
                kind: UploadKind::Publish,
                entry: description.entry(),
                upload: Some(upload),
                request: Some(description.request_id()),
            },
            value,
            private,
        )
    }

    /// Claims a garbage entry only after every earlier operation has settled and files were closed.
    /// Close returned setup/write/publication descriptors before preparing cleanup.
    pub fn prepare_cleanup<F>(
        &mut self,
        entry: EntryId,
    ) -> Result<LifecycleJob<F>, OperationError> {
        let description = self
            .core
            .entry(entry)
            .ok_or(OperationError::Core(Failure::Stale))?;
        if description.state() != EntryState::Garbage || self.has_pending_entry(entry) {
            return Err(OperationError::State);
        }

        self.claim_lifecycle(
            Lifecycle {
                kind: UploadKind::Cleanup,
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
    /// Setup/publication rollback leaves the upload and its reservation intact until cancellation
    /// or further work. Cleanup rollback leaves the garbage entry and its charge intact.
    #[expect(
        clippy::result_large_err,
        reason = "Rollback returns rejected resources without allocation"
    )]
    pub fn rollback_lifecycle<F>(
        &mut self,
        job: LifecycleJob<F>,
    ) -> Result<Option<PrivateFile<F>>, Rejected<LifecycleJob<F>>> {
        if !matches!(self.preparing(job.id), Ok(Work::Lifecycle(_))) {
            return Err(Rejected { error: OperationError::State, owned: job });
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
                error: OperationError::State,
                owned: completion,
            });
        };

        let delivered = record
            .upload
            .is_some_and(|upload| self.core.upload(upload).is_some());
        let applied = match record.kind {
            UploadKind::Setup if !succeeded && delivered => self
                .core
                .cancel_upload(record.upload.expect("setup upload"))
                .map(|_| ()),
            UploadKind::Setup => Ok(()),
            UploadKind::Publish if succeeded => self
                .core
                .published(record.upload.expect("publication upload")),
            UploadKind::Publish => self
                .core
                .publication_failed(record.upload.expect("publication upload"))
                .map(|_| ()),
            UploadKind::Cleanup if succeeded => self.core.reaped(record.entry),
            UploadKind::Cleanup => Ok(()),
        };
        if let Err(error) = applied {
            return Err(Rejected {
                error: OperationError::Core(error),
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
