//! Metadata observations and transitional read-open/eviction settlement.
//!
//! Engine fences each namespace operation until its physical result is applied. Read and eviction
//! execution remain synchronous adapter responsibilities. Owned upload operations share this fence.

use kuna_core::{
    Config, Digest, EntryDescription, EntryId, Failure, Key, ReaderDescription, ReaderId,
    UploadDescription, UploadId, inspection::CoreSnapshot,
};

use crate::{Engine, Namespace};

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

    /// Observes a reusable entry slot, including Free state, without granting authority to mutate it.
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

    /// Reserves the full body and envelope before creating storage. Cancelled private entries stay
    /// charged and cannot be reused while issued work remains, even if their upload slot is reusable.
    pub fn begin_upload(&mut self, key: Key, body_bytes: u64) -> Result<UploadId, Failure> {
        if self.namespace.is_some() {
            return Err(Failure::Busy);
        }
        self.core.begin_upload(key, body_bytes)
    }

    /// Records the digest only after all private-write work for this upload has settled.
    pub fn seal(&mut self, upload: UploadId, digest: Digest) -> Result<(), Failure> {
        let has_pending_write = self
            .core
            .upload(upload)
            .is_some_and(|description| self.has_pending_entry(description.entry()));
        if has_pending_write {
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
    /// Close returned descriptors before preparing cleanup. This does not establish unlink success.
    pub fn can_cleanup(&self, entry: EntryId) -> bool {
        !self.has_pending_entry(entry)
    }

    /// Pins visible metadata and fences the namespace until `read_opened` applies the open result.
    /// A missing value takes no fence. Open failure still requires `read_opened`, then pin release.
    pub fn begin_read(&mut self, key: Key) -> Result<Option<ReaderId>, Failure> {
        if self.namespace.is_some() {
            return Err(Failure::Busy);
        }
        let reader = self.core.begin_read(key)?;
        if let Some(reader) = reader {
            self.namespace = Some(Namespace::ReadOpen(reader));
        }
        Ok(reader)
    }

    /// Applies completion of a known read-open, successful or failed, before releasing its fence.
    /// The caller retains the pin until the returned descriptor has closed, including error replies.
    pub fn read_opened(&mut self, reader: ReaderId) -> Result<(), Failure> {
        if self.namespace != Some(Namespace::ReadOpen(reader)) {
            return Err(Failure::State);
        }
        self.namespace = None;
        Ok(())
    }

    /// Releases a pin after its descriptor is closed, including error-response readers.
    pub fn end_read(&mut self, reader: ReaderId) -> Result<(), Failure> {
        if self.namespace == Some(Namespace::ReadOpen(reader)) {
            return Err(Failure::Busy);
        }
        self.core.end_read(reader)
    }

    /// Selects a bounded eviction candidate. Selection, unlink and evicted must stay serialized.
    pub fn eviction_candidate(&mut self, scan_max: usize) -> Option<EntryId> {
        if self.namespace.is_some() {
            return None;
        }
        let entry = self.core.eviction_candidate(scan_max);
        if let Some(entry) = entry {
            self.namespace = Some(Namespace::Eviction(entry));
        }
        entry
    }

    /// Applies a successful synchronous eviction. Failed or unknown unlink cannot release the charge.
    pub fn evicted(&mut self, entry: EntryId) -> Result<(), Failure> {
        if self.namespace != Some(Namespace::Eviction(entry)) {
            return Err(Failure::State);
        }
        self.core.evicted(entry)?;
        self.namespace = None;
        Ok(())
    }

    /// Applies an observed failed eviction unlink, retaining its entry/charge and releasing the fence.
    /// Unknown or lost outcomes must not use this method.
    pub fn eviction_failed(&mut self, entry: EntryId) -> Result<(), Failure> {
        if self.namespace != Some(Namespace::Eviction(entry)) {
            return Err(Failure::State);
        }
        self.namespace = None;
        Ok(())
    }

    /// Reconstructs one already verified complete value during exclusive startup recovery only.
    /// The adapter must not serve from partial recovery or use this to acknowledge new private writes.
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
