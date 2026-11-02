//! Concrete disk work and returned resources. Workers receive no Core or request-slot authority.

use std::{fs::File, sync::Arc};

use kuna_engine::{
    CloseCompletion, CloseJob, EvictionCompletion, EvictionJob, LifecycleCompletion, LifecycleJob,
    OperationId, PrivateFile, ReadCompletion, ReadJob, Receipt, SetupResult, WriteCompletion,
    WriteJob,
};

use crate::files::{self, Files};

/// The owned jobs accepted by the native executor. No variant borrows connection storage.
pub(crate) enum DiskJob {
    Setup(LifecycleJob<File>),
    Write(WriteJob<File>),
    #[cfg(test)]
    Publish(LifecycleJob<File>),
    PublishClosed(LifecycleJob<File>),
    Cleanup(LifecycleJob<File>),
    Open(ReadJob<File>),
    Read(ReadJob<File>),
    Evict(EvictionJob),
    Close(CloseJob<File>),
}

/// Known physical outcomes. A panic or lost result cannot be encoded as an I/O failure here.
pub(crate) enum DiskCompletion {
    Lifecycle(LifecycleCompletion<File>),
    Write(WriteCompletion<File>),
    Read(ReadCompletion<File>),
    Eviction(EvictionCompletion),
    Close(CloseCompletion),
}

/// A returned completion keeps the store locked while it owns descriptors awaiting application.
/// Field order closes those descriptors before releasing this store reference on drop.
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
        executor: &mut super::Executor,
    ) -> Result<OperationId, (kuna_engine::OperationError, Self)> {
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
            #[cfg(test)]
            Self::Publish(job) => offer!(job, Publish),
            Self::PublishClosed(job) => offer!(job, PublishClosed),
            Self::Cleanup(job) => offer!(job, Cleanup),
            Self::Open(job) => offer!(job, Open),
            Self::Read(job) => offer!(job, Read),
            Self::Evict(job) => offer!(job, Evict),
            Self::Close(job) => offer!(job, Close),
        }
    }

    #[cfg(test)]
    pub(crate) fn controlled(
        self,
        engine: &mut kuna_engine::Engine,
        store: Arc<Files>,
    ) -> Returned {
        macro_rules! accept {
            ($job:expr, $variant:ident) => {{
                let mut queued = None;
                let id = engine
                    .submit($job, |job| {
                        queued = Some(Self::$variant(job));
                        kuna_engine::Submission::Accepted
                    })
                    .unwrap();
                engine.executing(id).unwrap();
                queued.unwrap()
            }};
        }
        let job = match self {
            Self::Setup(job) => accept!(job, Setup),
            Self::Write(job) => accept!(job, Write),
            Self::Publish(job) => accept!(job, Publish),
            Self::PublishClosed(job) => accept!(job, PublishClosed),
            Self::Cleanup(job) => accept!(job, Cleanup),
            Self::Open(job) => accept!(job, Open),
            Self::Read(job) => accept!(job, Read),
            Self::Evict(job) => accept!(job, Evict),
            Self::Close(job) => accept!(job, Close),
        };
        job.execute(store)
    }

    pub(crate) fn id(&self) -> OperationId {
        match self {
            Self::Setup(job) | Self::PublishClosed(job) | Self::Cleanup(job) => job.id(),
            #[cfg(test)]
            Self::Publish(job) => job.id(),
            Self::Write(job) => job.id(),
            Self::Open(job) | Self::Read(job) => job.id(),
            Self::Evict(job) => job.id(),
            Self::Close(job) => job.id(),
        }
    }

    /// Executes only physical effects after accepted submission. The owner applies Started before
    /// recording this result, not necessarily before the worker physically starts.
    pub(crate) fn execute(self, store: Arc<Files>) -> Returned {
        let operation = self.id();
        let completion = match self {
            Self::Setup(job) => DiskCompletion::Lifecycle(job.setup(|entry| {
                let Ok(file) = store.create(entry) else {
                    return SetupResult { private: None, succeeded: false };
                };
                let mut private = PrivateFile::new(file);
                let succeeded = files::write_initial_envelope(private.file_mut()).is_ok();
                SetupResult { private: Some(private), succeeded }
            })),
            Self::Write(job) => DiskCompletion::Write(job.execute(files::write_private)),
            #[cfg(test)]
            Self::Publish(job) => DiskCompletion::Lifecycle(
                job.publish(|file, entry, value| store.publish(file, entry, value).is_ok()),
            ),
            Self::PublishClosed(job) => DiskCompletion::Lifecycle(
                job.publish(|file, entry, value| store.publish(file, entry, value).is_ok())
                    .close_publication_file(),
            ),
            Self::Cleanup(job) => {
                DiskCompletion::Lifecycle(job.cleanup(|entry| store.remove_private(entry).is_ok()))
            }
            Self::Open(job) => DiskCompletion::Read(job.open(|value| store.open_value(value))),
            Self::Read(job) => DiskCompletion::Read(
                job.read(|file, bytes, offset| files::read_at(file, bytes, offset)),
            ),
            Self::Evict(job) => {
                DiskCompletion::Eviction(job.evict(|value| store.evict(value.key()).is_ok()))
            }
            Self::Close(job) => DiskCompletion::Close(job.close()),
        };
        Returned { operation, completion, store }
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
            DiskCompletion::Lifecycle(completion) => completion.receipt(),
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
