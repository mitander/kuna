//! These methods inspect Core metadata and let callers reserve, seal and cancel uploads without
//! performing I/O. [`Engine::begin_upload`] never evicts. Looking up a key doesn't pin the file.
//! Use Engine jobs to open or evict it.
//!
//! Only startup recovery can restore a complete, verified value directly. It requires exclusive
//! access to the store.

use kuna_core::{
    Config, Digest, EntryDescription, EntryId, Failure, Key, ReaderDescription, ReaderId,
    UploadDescription, UploadId, inspection::CoreSnapshot,
};

use crate::Engine;

impl Engine {
    /// Copies configured Core bounds without exposing mutable metadata.
    pub fn config(&self) -> Config {
        self.core.config()
    }

    /// Copies a bounded, nonmutating Core observation at the current applied state.
    pub fn inspect(&self, first_slot: usize) -> CoreSnapshot {
        self.core.inspect(first_slot)
    }

    /// Iterates copied entry facts. Revalidate identities before later I/O.
    pub fn entries(&self) -> impl ExactSizeIterator<Item = EntryDescription> + '_ {
        self.core.entries()
    }

    /// Observes a reusable entry slot, including Free state, without granting mutation authority.
    pub fn entry_at(&self, slot: usize) -> Option<EntryDescription> {
        self.core.entry_at(slot)
    }

    /// Copies generation-checked entry facts, returning None for an obsolete identity.
    pub fn entry(&self, id: EntryId) -> Option<EntryDescription> {
        self.core.entry(id)
    }

    /// Iterates active upload facts without lending operation or pool records to adapters.
    pub fn uploads(&self) -> impl Iterator<Item = UploadDescription> + '_ {
        self.core.uploads()
    }

    /// Observes an active upload's identity and acknowledged progress.
    pub fn upload(&self, id: UploadId) -> Option<UploadDescription> {
        self.core.upload(id)
    }

    /// Iterates copied active-reader identities and entry pins.
    pub fn readers(&self) -> impl Iterator<Item = ReaderDescription> + '_ {
        self.core.readers()
    }

    /// Observes one active generation-checked reader pin.
    pub fn reader(&self, id: ReaderId) -> Option<ReaderDescription> {
        self.core.reader(id)
    }

    /// Looks up visible metadata. A lookup alone does not pin or open a file.
    pub fn lookup(&self, key: Key) -> Option<EntryId> {
        self.core.lookup(key)
    }

    /// Reserves the full body and envelope before storage creation. Issued work keeps a cancelled
    /// private entry charged and unavailable for reuse, even when its upload slot is reusable.
    /// A pending namespace operation on this key or an active pressure admission returns
    /// [`Failure::Busy`]. Pressure admission owns reclaimed capacity until its full reservation or
    /// cancellation settles. Other failures follow [`kuna_core::Core::begin_upload`]. No eviction
    /// is attempted here.
    pub fn begin_upload(&mut self, key: Key, body_bytes: u64) -> Result<UploadId, Failure> {
        if self.admission.is_some() || self.has_namespace_conflict(key) {
            return Err(Failure::Busy);
        }
        self.core.begin_upload(key, body_bytes)
    }

    /// Records the supplied body digest after exactly the declared length has been applied.
    /// Rejects pending entry work with [`Failure::Busy`]. The caller supplies the digest of the
    /// actual written bytes. This method checks progress and phase but does not hash or publish.
    pub fn seal(&mut self, upload: UploadId, digest: Digest) -> Result<(), Failure> {
        let has_pending_entry_work = self
            .core
            .upload(upload)
            .is_some_and(|description| self.has_pending_entry(description.entry()));
        if has_pending_entry_work {
            return Err(Failure::Busy);
        }

        self.core.seal(upload, digest)
    }

    /// Cancels a request, retaining the full garbage charge and every pending physical operation.
    /// Publishing is not cancellable. Cleanup remains ineligible while issued writes are unsettled.
    pub fn cancel_upload(&mut self, upload: UploadId) -> Result<EntryId, Failure> {
        self.core.cancel_upload(upload)
    }

    /// Reports whether no pending operation can still affect this private entry.
    /// Close returned descriptors before preparing cleanup. This does not validate the entry's
    /// identity or Garbage state, establish descriptor closure, or prove unlink success.
    pub fn can_cleanup(&self, entry: EntryId) -> bool {
        !self.has_pending_entry(entry)
    }

    /// Reconstructs one already verified complete value during exclusive startup recovery only.
    /// Do not serve from partial recovery or use this to acknowledge new private writes.
    pub fn recover_value(
        &mut self,
        key: Key,
        body_bytes: u64,
        digest: Digest,
    ) -> Result<(), Failure> {
        let upload = self.core.begin_upload(key, body_bytes)?;
        self.core.wrote(upload, 0, body_bytes)?;
        self.core.seal(upload, digest)?;
        self.core.start_publish(upload)?;
        self.core.published(upload)
    }
}
