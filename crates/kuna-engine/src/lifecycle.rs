//! Separate jobs create the private file, publish a sealed upload or remove an abandoned file.
//! None borrows the request. If initialization fails after creating the file, the executor must
//! still return its descriptor.
//!
//! A rename or unlink can finish before Engine receives the result. Engine must apply that result
//! before releasing the corresponding key fence or storage charge.

use kuna_core::{EntryId, EntryState, Failure, RequestId, UploadId, Value};

use crate::{
    Engine, OperationError, PrivateFile, Rejected,
    operation::{Completion, Job, Outcome, Work},
};

/// Upload lifecycle, separate from its submission/application phase and inspection label.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(crate) enum UploadKind {
    /// Create and initialize a private upload file.
    Setup,
    /// Install a sealed value under its visible name.
    Publish,
    /// Remove an abandoned private file.
    Cleanup,
}

/// Bounded coordination facts, independent of the job's owned descriptor.
#[derive(Clone, Copy)]
pub(crate) struct Lifecycle {
    /// Physical operation this credit tracks.
    pub(crate) kind: UploadKind,
    /// Entry whose reservation or stored charge this work protects.
    pub(crate) entry: EntryId,
    /// Original upload identity, absent for garbage cleanup.
    pub(crate) upload: Option<UploadId>,
    /// Original request identity, absent for garbage cleanup.
    pub(crate) request: Option<RequestId>,
}

/// Private-file creation resources. Only Engine constructs setup jobs.
/// The optional descriptor is filled by execution, including partial initialization failure.
pub struct UploadSetup<F> {
    entry: EntryId,
    private: Option<PrivateFile<F>>,
}

/// Publication owns the private file and immutable facts copied after sealing.
pub struct Publication<F> {
    entry: EntryId,
    value: Value,
    private: PrivateFile<F>,
}

/// Publication resources after execution. The worker may close the returned file before delivery.
/// This payload cannot execute publication again.
pub struct Published<F> {
    private: Option<PrivateFile<F>>,
}

/// Private unlink needs an entry identity, not a descriptor or file type.
pub struct Cleanup {
    entry: EntryId,
}

/// An owned private-file setup job.
pub type SetupJob<F> = Job<UploadSetup<F>>;

/// Setup resources awaiting application, including any partly initialized file.
pub type SetupCompletion<F> = Completion<UploadSetup<F>>;

/// An owned sealed-file publication job.
pub type PublicationJob<F> = Job<Publication<F>>;

/// A known publication outcome awaiting metadata application.
pub type PublicationCompletion<F> = Completion<Published<F>>;

/// An owned private unlink job.
pub type CleanupJob = Job<Cleanup>;

/// A known private unlink outcome awaiting charge settlement.
pub type CleanupCompletion = Completion<Cleanup>;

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

/// Applied setup or publication resources. Close any returned descriptor before preparing
/// removal or replacement of its entry. See [`Engine::prepare_close`].
/// Dropping this result can close the descriptor but does not settle a remaining storage charge.
///
/// ```compile_fail
/// #![deny(unused_must_use)]
/// use kuna_engine::{Engine, SetupCompletion};
/// fn discard(engine: &mut Engine, completion: SetupCompletion<()>) {
///     engine.apply_setup(completion).unwrap();
/// }
/// ```
#[must_use = "handle the outcome and retain or explicitly close any returned file before cleanup, dropping it does not settle a remaining charge"]
pub struct AppliedUpload<F> {
    /// File created during setup or retained after publication. Absent if the worker already
    /// closed the publication file.
    pub private: Option<PrivateFile<F>>,
    /// Observed physical success. Missing/ambiguous outcomes never become applied results.
    pub succeeded: bool,
    /// Whether the originating upload existed when application began.
    pub delivered: bool,
}

impl<F> Job<UploadSetup<F>> {
    /// Executes setup. Return any created descriptor even if envelope initialization fails.
    /// A panic or lost result retains the coordinator's credit and storage charge.
    ///
    /// Submit before execution. Apply its start notification before recording the returned result.
    pub fn setup(mut self, create: impl FnOnce(EntryId) -> SetupResult<F>) -> SetupCompletion<F> {
        let succeeded = match create(self.payload.entry) {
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
}

impl<F> Job<Publication<F>> {
    /// Executes publication against the owned file and immutable sealed facts.
    /// Return false only for an observed failure, never for an unknown rename outcome.
    ///
    /// Submit before execution. Acceptance makes publication noncancellable before another
    /// owner transition can run.
    /// Apply its start notification before recording the returned result.
    pub fn publish(
        self,
        publish: impl FnOnce(&mut F, EntryId, Value) -> bool,
    ) -> PublicationCompletion<F> {
        self.try_publish(|file, entry, value| {
            Ok::<_, std::convert::Infallible>(publish(file, entry, value))
        })
        .unwrap_or_else(|never| match never {})
    }

    /// Executes an accepted publication like [`Self::publish`], but permits an unknown outcome.
    /// Return `Ok(false)` only for a definite failure. On `Err`, the worker drops the private
    /// file without producing a completion. Report the unknown operation and stop serving.
    /// Engine retains the credit, fence and reservation until process recovery.
    pub fn try_publish<E>(
        mut self,
        publish: impl FnOnce(&mut F, EntryId, Value) -> Result<bool, E>,
    ) -> Result<PublicationCompletion<F>, E> {
        let succeeded = publish(
            self.payload.private.file_mut(),
            self.payload.entry,
            self.payload.value,
        )?;
        Ok(Completion {
            job: Job {
                id: self.id,
                payload: Published { private: Some(self.payload.private) },
            },
            outcome: Outcome::Lifecycle(succeeded),
        })
    }
}

impl Job<Cleanup> {
    /// Executes private unlink. Confirmed absence counts as success, an unknown outcome does not.
    ///
    /// Submit before execution and apply its start notification before recording the result.
    pub fn cleanup(self, unlink: impl FnOnce(EntryId) -> bool) -> CleanupCompletion {
        let succeeded = unlink(self.payload.entry);
        Completion {
            job: self,
            outcome: Outcome::Lifecycle(succeeded),
        }
    }
}

impl<F> Completion<Published<F>> {
    /// Closes publication's descriptor on the executing thread before delivering its known result.
    /// The original credit, namespace fence and charge remain held until metadata application.
    /// Setup completions instead retain their descriptor for the next write or explicit closure.
    pub fn close_publication_file(mut self) -> Self {
        drop(self.job.payload.private.take());
        self
    }
}

impl Engine {
    /// Claims setup ownership before creating the file. The caller must not already have created
    /// this upload's private file. Checks zero applied body bytes and rejects pending entry work,
    /// but cannot detect an earlier settled setup. Cancellation after issue keeps the credit until
    /// application and the full storage charge until successful cleanup is applied.
    ///
    /// Setup, publication and cleanup share submission and notification, but expose different
    /// execution methods. This example models known outcomes without filesystem I/O:
    ///
    /// ```
    /// #![deny(unused_must_use)]
    /// use kuna_core::{Config, Key};
    /// use kuna_engine::{Engine, Job, Limits, PrivateFile, SetupResult, Submission};
    ///
    /// fn issue<P>(engine: &mut Engine, job: Job<P>) -> Job<P> {
    ///     let mut queued = None;
    ///     let id = engine.submit(job, |job| {
    ///         queued = Some(job);
    ///         Submission::Accepted
    ///     }).unwrap();
    ///     engine.executing(id).unwrap();
    ///     queued.unwrap()
    /// }
    /// let mut engine = Engine::new(Config::standard(1024), Limits::default()).unwrap();
    /// let upload = engine.begin_upload(Key::Probe, 0).unwrap();
    /// let entry = engine.upload(upload).unwrap().entry();
    /// let job = engine.prepare_setup(upload).unwrap();
    /// let completion = issue(&mut engine, job)
    ///     .setup(|_| SetupResult::Created(PrivateFile::new(())));
    /// engine.finished(completion.receipt()).unwrap();
    /// let private = engine.apply_setup(completion).unwrap().private.unwrap();
    ///
    /// let job = engine.prepare_publication(upload, private).unwrap();
    /// let completion = issue(&mut engine, job)
    ///     .publish(|_, _, value| { assert_eq!(value.body_bytes(), 0); false })
    ///     .close_publication_file();
    /// engine.finished(completion.receipt()).unwrap();
    /// let applied = engine.apply_publication(completion).unwrap();
    /// assert!(!applied.succeeded && applied.private.is_none());
    ///
    /// let job = engine.prepare_cleanup(entry).unwrap();
    /// let completion = issue(&mut engine, job).cleanup(|_| true);
    /// engine.finished(completion.receipt()).unwrap();
    /// assert!(engine.apply_cleanup(completion).unwrap());
    /// assert_eq!(engine.operations().available, 8);
    /// assert_eq!(engine.inspect(0).stored_bytes, 0);
    /// ```
    ///
    /// A setup job has no `publish` method. Setup does not install a visible value:
    ///
    /// ```compile_fail
    /// # use kuna_core::UploadId;
    /// # use kuna_engine::Engine;
    /// # fn wrong(engine: &mut Engine, upload: UploadId) {
    /// let job = engine.prepare_setup::<()>(upload).unwrap();
    /// job.publish(|_, _, _| true);
    /// # }
    /// ```
    ///
    /// Setup cannot unlink a private file either:
    ///
    /// ```compile_fail
    /// # use kuna_core::UploadId;
    /// # use kuna_engine::Engine;
    /// # fn wrong(engine: &mut Engine, upload: UploadId) {
    /// let job = engine.prepare_setup::<()>(upload).unwrap();
    /// job.cleanup(|_| true);
    /// # }
    /// ```
    ///
    /// Setup must return even a partly initialized file, not close it as a publication result:
    ///
    /// ```compile_fail
    /// # use kuna_core::UploadId;
    /// # use kuna_engine::{Engine, SetupResult};
    /// # fn wrong(engine: &mut Engine, upload: UploadId) {
    /// let job = engine.prepare_setup::<()>(upload).unwrap();
    /// let completion = job.setup(|_| SetupResult::Failed { private: None });
    /// completion.close_publication_file();
    /// # }
    /// ```
    pub fn prepare_setup<F>(&mut self, upload: UploadId) -> Result<SetupJob<F>, OperationError> {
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
        let slot = self.available_operation()?;
        let record = Lifecycle {
            kind: UploadKind::Setup,
            entry: description.entry(),
            upload: Some(upload),
            request: Some(description.request_id()),
        };
        let id = self.prepare_operation(slot, Work::Lifecycle(record));
        Ok(Job {
            id,
            payload: UploadSetup { entry: record.entry, private: None },
        })
    }

    /// Seals a fully written upload and claims publication plus the namespace fence before issue.
    /// Supply this upload's private file after all body writes apply. Sealing uses its body digest.
    /// Rejection returns the descriptor. If sealing succeeds but credits are exhausted, the upload
    /// stays Ready and can retry preparation with the same file. Preparation performs no I/O.
    /// Accepted submission makes publication noncancellable. Never retry unknown publication I/O.
    ///
    /// A publication job takes an existing sealed file and cannot perform setup:
    ///
    /// ```compile_fail
    /// # use kuna_core::UploadId;
    /// # use kuna_engine::{Engine, PrivateFile, SetupResult};
    /// # fn wrong(engine: &mut Engine, upload: UploadId, private: PrivateFile<()>) {
    /// let job = engine.prepare_publication(upload, private).unwrap();
    /// job.setup(|_| SetupResult::Failed { private: None::<PrivateFile<()>> });
    /// # }
    /// ```
    ///
    /// Publication cannot run private-file cleanup:
    ///
    /// ```compile_fail
    /// # use kuna_core::UploadId;
    /// # use kuna_engine::{Engine, PrivateFile};
    /// # fn wrong(engine: &mut Engine, upload: UploadId, private: PrivateFile<()>) {
    /// let job = engine.prepare_publication(upload, private).unwrap();
    /// job.cleanup(|_| true);
    /// # }
    /// ```
    pub fn prepare_publication<F>(
        &mut self,
        upload: UploadId,
        private: PrivateFile<F>,
    ) -> Result<PublicationJob<F>, Rejected<PrivateFile<F>>> {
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

            // Read the value again: sealing set the digest the publication job must write.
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

        let slot = match self.available_operation() {
            Ok(slot) => slot,
            Err(error) => return Err(Rejected { error, owned: private }),
        };
        let record = Lifecycle {
            kind: UploadKind::Publish,
            entry: description.entry(),
            upload: Some(upload),
            request: Some(description.request_id()),
        };
        let id = self.prepare_operation(slot, Work::Lifecycle(record));
        Ok(Job {
            id,
            payload: Publication { entry: record.entry, value, private },
        })
    }

    /// Prepares unlink after checking that the entry is garbage and has no pending work.
    ///
    /// The caller must close any descriptor returned by setup, write or publication before
    /// preparing cleanup.
    ///
    /// Cleanup has no file type and cannot create a file:
    ///
    /// ```compile_fail
    /// # use kuna_core::EntryId;
    /// # use kuna_engine::{Engine, PrivateFile, SetupResult};
    /// # fn wrong(engine: &mut Engine, entry: EntryId) {
    /// let job = engine.prepare_cleanup(entry).unwrap();
    /// job.setup(|_| SetupResult::Failed { private: None::<PrivateFile<()>> });
    /// # }
    /// ```
    ///
    /// Cleanup cannot publish a file either:
    ///
    /// ```compile_fail
    /// # use kuna_core::EntryId;
    /// # use kuna_engine::Engine;
    /// # fn wrong(engine: &mut Engine, entry: EntryId) {
    /// let job = engine.prepare_cleanup(entry).unwrap();
    /// job.publish(|_, _, _| true);
    /// # }
    /// ```
    pub fn prepare_cleanup(&mut self, entry: EntryId) -> Result<CleanupJob, OperationError> {
        let description = self
            .core
            .entry(entry)
            .ok_or(OperationError::Core(Failure::Stale))?;
        if description.state() != EntryState::Garbage || self.has_pending_entry(entry) {
            return Err(OperationError::State);
        }

        let slot = self.available_operation()?;
        let record = Lifecycle {
            kind: UploadKind::Cleanup,
            entry,
            upload: None,
            request: None,
        };
        let id = self.prepare_operation(slot, Work::Lifecycle(record));
        Ok(Job { id, payload: Cleanup { entry } })
    }

    /// Releases an unissued setup credit. The upload and its reservation remain intact.
    #[expect(clippy::result_large_err, reason = "Rejection retains the inline job")]
    pub fn rollback_setup<F>(&mut self, job: SetupJob<F>) -> Result<(), Rejected<SetupJob<F>>> {
        self.rollback_upload_work(job).map(|_| ())
    }

    /// Releases an unissued publication credit/fence and returns its exact private file.
    /// The sealed upload stays Ready until retry or cancellation.
    #[expect(clippy::result_large_err, reason = "Rejection retains the inline job")]
    pub fn rollback_publication<F>(
        &mut self,
        job: PublicationJob<F>,
    ) -> Result<PrivateFile<F>, Rejected<PublicationJob<F>>> {
        self.rollback_upload_work(job)
            .map(|payload| payload.private)
    }

    /// Releases an unissued cleanup credit, leaving the garbage entry and charge intact.
    pub fn rollback_cleanup(&mut self, job: CleanupJob) -> Result<(), Rejected<CleanupJob>> {
        self.rollback_upload_work(job).map(|_| ())
    }

    /// Applies setup before releasing its credit. Failed setup cancels the original upload and
    /// retains its cleanup charge. Return any created descriptor to writes or explicit closure.
    #[expect(
        clippy::result_large_err,
        reason = "Rejection retains the inline completion"
    )]
    pub fn apply_setup<F>(
        &mut self,
        completion: SetupCompletion<F>,
    ) -> Result<AppliedUpload<F>, Rejected<SetupCompletion<F>>> {
        let (payload, succeeded, delivered) = self.settle_upload_work(completion)?;
        Ok(AppliedUpload {
            private: payload.private,
            succeeded,
            delivered,
        })
    }

    /// Applies known publication before releasing its credit and namespace fence.
    /// Close any returned descriptor before cleanup. Unknown outcomes must not reach this method.
    #[expect(
        clippy::result_large_err,
        reason = "Rejection retains the inline completion"
    )]
    pub fn apply_publication<F>(
        &mut self,
        completion: PublicationCompletion<F>,
    ) -> Result<AppliedUpload<F>, Rejected<PublicationCompletion<F>>> {
        let (payload, succeeded, delivered) = self.settle_upload_work(completion)?;
        Ok(AppliedUpload {
            private: payload.private,
            succeeded,
            delivered,
        })
    }

    /// Applies known unlink before releasing its credit. Only success releases the garbage charge.
    /// Returns physical success. Failure leaves the entry charged for a later cleanup attempt.
    pub fn apply_cleanup(
        &mut self,
        completion: CleanupCompletion,
    ) -> Result<bool, Rejected<CleanupCompletion>> {
        self.settle_upload_work(completion)
            .map(|(_, succeeded, _)| succeeded)
    }

    fn rollback_upload_work<P>(&mut self, job: Job<P>) -> Result<P, Rejected<Job<P>>> {
        if !matches!(self.preparing(job.id), Ok(Work::Lifecycle(_))) {
            return Err(Rejected { error: OperationError::State, owned: job });
        }

        self.release_operation(job.id);
        Ok(job.payload)
    }

    // Payloads constrain execution, not receipts or physical settlement. All three operations use
    // the same generation, exact-outcome and metadata-before-credit-release checks.
    fn settle_upload_work<P>(
        &mut self,
        completion: Completion<P>,
    ) -> Result<(P, bool, bool), Rejected<Completion<P>>> {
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
        Ok((completion.job.payload, succeeded, delivered))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Limits, Submission};
    use kuna_core::{Config, Key};

    fn issue<P>(engine: &mut Engine, job: Job<P>) -> Job<P> {
        let mut queued = None;
        let id = engine
            .submit(job, |job| {
                queued = Some(job);
                Submission::Accepted
            })
            .unwrap();
        engine.executing(id).unwrap();
        queued.unwrap()
    }

    #[test]
    fn unit_lifecycle_typed_application_rejects_unnotified_and_wrong_exact_outcome() {
        let mut engine = Engine::new(Config::standard(1024), Limits::default()).unwrap();
        let upload = engine.begin_upload(Key::Probe, 0).unwrap();
        let entry = engine.upload(upload).unwrap().entry();
        let job = engine.prepare_setup(upload).unwrap();
        let completion = issue(&mut engine, job)
            .setup(|_| SetupResult::Created(PrivateFile::new(Box::new(123_u32))));
        let before = engine.operations();
        let (error, completion) = engine.apply_setup(completion).err().unwrap().into_parts();
        assert_eq!(error, OperationError::State);
        assert_eq!(engine.operations(), before);
        assert!(engine.finished(completion.receipt()).unwrap());
        let private = engine.apply_setup(completion).unwrap().private.unwrap();
        let owner = &**private.file() as *const u32;

        let job = engine.prepare_publication(upload, private).unwrap();
        let completion = issue(&mut engine, job).publish(|file, _, _| {
            assert_eq!(&**file as *const u32, owner);
            false
        });
        let receipt = completion.receipt();

        // A typed payload cannot certify a copied notification. Exact outcome validation still
        // rejects application if a contradictory notification was recorded.
        let mut wrong = receipt;
        wrong.outcome = Outcome::Lifecycle(true);
        assert!(engine.finished(wrong).unwrap());
        let before = engine.operations();
        let (error, completion) = engine
            .apply_publication(completion)
            .err()
            .unwrap()
            .into_parts();
        assert_eq!(error, OperationError::State);
        assert_eq!(engine.operations(), before);
        assert_eq!(engine.inspect(0).reserved_bytes, 48);
        assert_eq!(engine.lookup(Key::Probe), None);
        assert_eq!(engine.cancel_upload(upload), Err(Failure::State));
        assert_eq!(
            engine.prepare_cleanup(entry).err(),
            Some(OperationError::State)
        );

        // Deliberately lose the rejected outcome. Drop must not settle the contradictory record.
        drop(completion);
        assert_eq!(engine.operations(), before);
    }

    #[test]
    fn unit_lifecycle_cleanup_rollback_and_failed_unlink_retain_charge() {
        let mut engine = Engine::new(Config::standard(1024), Limits::default()).unwrap();
        let upload = engine.begin_upload(Key::Probe, 5).unwrap();
        let job = engine.prepare_setup::<()>(upload).unwrap();
        let id = job.id();
        let (_, job) = engine
            .submit(job, Submission::Rejected)
            .unwrap_err()
            .into_parts();
        assert_eq!(job.id(), id);
        engine.rollback_setup(job).unwrap();
        assert_eq!(engine.inspect(0).reserved_bytes, 53);
        let entry = engine.cancel_upload(upload).unwrap();
        let job = engine.prepare_cleanup(entry).unwrap();
        let id = job.id();
        let (_, job) = engine
            .submit(job, Submission::Rejected)
            .unwrap_err()
            .into_parts();
        assert_eq!(job.id(), id);
        engine.rollback_cleanup(job).unwrap();
        assert_eq!(engine.inspect(0).stored_bytes, 53);
        assert_eq!(engine.operations().available, 8);

        let mut old_receipt = None;
        for succeeded in [false, true] {
            let job = engine.prepare_cleanup(entry).unwrap();
            let job = issue(&mut engine, job);
            if let Some(receipt) = old_receipt {
                assert!(!engine.finished(receipt).unwrap());
            }
            let completion = job.cleanup(|observed| {
                assert_eq!(observed, entry);
                succeeded
            });
            let before = engine.operations();
            let (error, completion) = engine.apply_cleanup(completion).unwrap_err().into_parts();
            assert_eq!(error, OperationError::State);
            assert_eq!(engine.operations(), before);
            let receipt = completion.receipt();
            assert!(engine.finished(receipt).unwrap());
            assert_eq!(engine.inspect(0).stored_bytes, 53);
            assert_eq!(engine.apply_cleanup(completion).unwrap(), succeeded);
            assert!(!engine.finished(receipt).unwrap());
            assert_eq!(
                engine.inspect(0).stored_bytes,
                if succeeded { 0 } else { 53 }
            );
            assert_eq!(engine.operations().available, 8);
            old_receipt = Some(receipt);
        }
    }
}
