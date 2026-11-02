//! Concrete disk work and returned resources. Workers receive no Core or request-slot authority.

use std::{fs::File, sync::Arc};

use kuna_engine::{
    EvictionCompletion, EvictionJob, LifecycleCompletion, LifecycleJob, OperationId, PrivateFile,
    ReadCompletion, ReadJob, Receipt, SetupResult, WriteCompletion, WriteJob,
};

use crate::files::{self, Files};

/// The owned jobs accepted by the native executor. No variant borrows connection storage.
pub(crate) enum DiskJob {
    Setup(LifecycleJob<File>),
    Write(WriteJob<File>),
    Publish(LifecycleJob<File>),
    Cleanup(LifecycleJob<File>),
    Open(ReadJob<File>),
    Read(ReadJob<File>),
    Evict(EvictionJob),
}

/// Known physical outcomes. A panic or lost result cannot be encoded as an I/O failure here.
pub(crate) enum DiskCompletion {
    Lifecycle(LifecycleCompletion<File>),
    Write(WriteCompletion<File>),
    Read(ReadCompletion<File>),
    Eviction(EvictionCompletion),
}

/// A returned completion keeps the store locked while it owns descriptors awaiting application.
/// Field order closes those descriptors before releasing this store reference on drop.
pub(crate) struct Returned {
    operation: OperationId,
    completion: DiskCompletion,
    store: Arc<Files>,
}

impl DiskJob {
    pub(super) fn id(&self) -> OperationId {
        match self {
            Self::Setup(job) | Self::Publish(job) | Self::Cleanup(job) => job.id(),
            Self::Write(job) => job.id(),
            Self::Open(job) | Self::Read(job) => job.id(),
            Self::Evict(job) => job.id(),
        }
    }

    /// Executes only physical effects after accepted submission. The owner applies Started before
    /// recording this result, not necessarily before the worker physically starts.
    pub(super) fn execute(self, store: Arc<Files>) -> Returned {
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
            Self::Publish(job) => DiskCompletion::Lifecycle(
                job.publish(|file, entry, value| store.publish(file, entry, value).is_ok()),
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
        }
    }

    /// Transfers completion and store ownership together. Keep the store reference until all
    /// returned descriptors are closed or transferred to another owner that retains the store.
    pub(crate) fn into_parts(self) -> (DiskCompletion, Arc<Files>) {
        (self.completion, self.store)
    }
}
