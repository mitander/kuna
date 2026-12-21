//! A disk job carries the resources its worker needs. The worker returns the result and resources
//! to the driver without touching Core or a connection slot.

use std::{fs::File, sync::Arc};

use kuna_engine::{
    CleanupCompletion, CleanupJob, CloseCompletion, CloseJob, EvictionCompletion, EvictionJob,
    OperationId, PrivateFile, PublicationCompletion, PublicationJob, ReadCompletion, ReadJob,
    Receipt, SetupCompletion, SetupJob, SetupResult, WriteCompletion, WriteJob,
};

use crate::files::{self, Files};

/// The owned jobs accepted by the native executor. No variant borrows connection storage.
pub(crate) enum DiskJob {
    /// Create and initialize a private file.
    Setup(SetupJob<File>),
    /// Write an owned body prefix to the private descriptor.
    Write(WriteJob<File>),
    /// Publish a sealed file and close the returned descriptor on the worker.
    PublishClosed(PublicationJob<File>),
    /// Unlink an abandoned private file.
    Cleanup(CleanupJob),
    /// Open a pinned value and check its envelope against metadata. Later reads verify the body.
    Open(ReadJob<File>),
    /// Verify or stream a body chunk from an open descriptor.
    Read(ReadJob<File>),
    /// Unlink the selected live or named corrupt value.
    Evict(EvictionJob),
    /// Physically close a descriptor before metadata settlement.
    Close(CloseJob<File>),
}

/// Known physical outcomes. A panic or lost result cannot be encoded as an I/O failure here.
pub(crate) enum DiskCompletion {
    /// Known setup result with any created descriptor.
    Setup(SetupCompletion<File>),
    /// Known publication result after the worker closed its descriptor.
    Publication(PublicationCompletion<File>),
    /// Known result of removing an abandoned private file.
    Cleanup(CleanupCompletion),
    /// Private descriptor and observed write progress.
    Write(WriteCompletion<File>),
    /// Known open or chunk result retaining the read owner.
    Read(ReadCompletion<File>),
    /// Known unlink result for the fenced victim.
    Eviction(EvictionCompletion),
    /// Evidence the worker closed the descriptor.
    Close(CloseCompletion),
}

/// A returned completion keeps the store locked while it owns descriptors awaiting application.
/// Field order closes those descriptors before releasing this store reference on drop.
#[must_use = "apply the disk result through the driver, dropping it does not settle Engine work"]
pub(crate) struct Returned {
    operation: OperationId,
    completion: DiskCompletion,
    store: Arc<Files>,
}

impl DiskJob {
    /// Offers the concrete payload through Engine. Rejection preserves Preparing ownership and
    /// returns the exact job, allowing a bounded driver continuation rather than blocking.
    #[expect(
        clippy::result_large_err,
        reason = "Rejection returns the inline unissued job"
    )]
    pub(crate) fn submit(
        self,
        engine: &mut kuna_engine::Engine,
        executor: &mut super::DiskExecutor,
    ) -> Result<OperationId, (kuna_engine::OperationError, Self)> {
        #[cfg(test)]
        if let Some(observe) = &executor.observe_offer {
            observe(engine, self.id());
        }

        macro_rules! offer {
            ($job:expr, $variant:ident) => {
                engine
                    .submit($job, |job| match executor.try_submit(Self::$variant(job)) {
                        Ok(()) => kuna_engine::Submission::Accepted,
                        Err((_, Self::$variant(job))) => kuna_engine::Submission::Rejected(job),
                        Err(_) => unreachable!("executor returns the unchanged offered job"),
                    })
                    .map_err(|rejected| {
                        let (error, job) = rejected.into_parts();
                        (error, Self::$variant(job))
                    })
            };
        }
        match self {
            Self::Setup(job) => offer!(job, Setup),
            Self::Write(job) => offer!(job, Write),
            Self::PublishClosed(job) => offer!(job, PublishClosed),
            Self::Cleanup(job) => offer!(job, Cleanup),
            Self::Open(job) => offer!(job, Open),
            Self::Read(job) => offer!(job, Read),
            Self::Evict(job) => offer!(job, Evict),
            Self::Close(job) => offer!(job, Close),
        }
    }

    /// Identifies the Engine operation across submission, notification and result routing.
    pub(crate) fn id(&self) -> OperationId {
        match self {
            Self::Setup(job) => job.id(),
            Self::PublishClosed(job) => job.id(),
            Self::Cleanup(job) => job.id(),
            Self::Write(job) => job.id(),
            Self::Open(job) | Self::Read(job) => job.id(),
            Self::Evict(job) => job.id(),
            Self::Close(job) => job.id(),
        }
    }

    /// Executes only physical effects after accepted submission. The owner applies Started before
    /// recording this result, not necessarily before the worker physically starts.
    /// An error means publication is unknown. Latch worker failure instead of settling the job.
    pub(crate) fn execute(self, store: Arc<Files>) -> Result<Returned, rustix::io::Errno> {
        let operation = self.id();
        let completion = match self {
            Self::Setup(job) => DiskCompletion::Setup(job.setup(|entry| {
                let Ok(file) = store.create(entry) else {
                    return SetupResult::Failed { private: None };
                };
                let mut private = PrivateFile::new(file);
                match files::write_initial_envelope(private.file_mut()) {
                    Ok(()) => SetupResult::Created(private),
                    Err(_) => SetupResult::Failed { private: Some(private) },
                }
            })),
            Self::Write(job) => DiskCompletion::Write(job.execute(files::write_private)),
            Self::PublishClosed(job) => {
                let published =
                    job.try_publish(|file, entry, value| store.try_publish(file, entry, value))?;
                DiskCompletion::Publication(published.close_publication_file())
            }
            Self::Cleanup(job) => {
                DiskCompletion::Cleanup(job.cleanup(|entry| store.remove_private(entry).is_ok()))
            }
            Self::Open(job) => DiskCompletion::Read(job.open(|value| store.open_value(value))),
            Self::Read(job) => DiskCompletion::Read(
                job.read(|file, bytes, offset| files::read_at(file, bytes, offset)),
            ),
            Self::Evict(job) => DiskCompletion::Eviction(job.evict(|key| store.evict(key).is_ok())),
            Self::Close(job) => DiskCompletion::Close(job.close()),
        };
        Ok(Returned { operation, completion, store })
    }
}

impl Returned {
    /// Identifies the original operation for pending-request routing, not permission to settle it.
    /// Engine still validates the owned completion and its independent receipt before application.
    pub(crate) fn id(&self) -> OperationId {
        self.operation
    }

    /// Copies a notification without moving descriptors or releasing the store reference.
    pub(crate) fn receipt(&self) -> Receipt {
        match &self.completion {
            DiskCompletion::Setup(completion) => completion.receipt(),
            DiskCompletion::Publication(completion) => completion.receipt(),
            DiskCompletion::Cleanup(completion) => completion.receipt(),
            DiskCompletion::Write(completion) => completion.receipt(),
            DiskCompletion::Read(completion) => completion.receipt(),
            DiskCompletion::Eviction(completion) => completion.receipt(),
            DiskCompletion::Close(completion) => completion.receipt(),
        }
    }

    /// Transfers completion and store ownership together. Keep the store reference until all
    /// returned descriptors are closed or transferred to another owner that retains the store.
    pub(crate) fn into_parts(self) -> (DiskCompletion, Arc<Files>) {
        (self.completion, self.store)
    }
}
