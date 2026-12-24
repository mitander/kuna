//! Independent expected values, pins, charges and operation owners for a seeded history.
//!
//! Expectations come from the history's semantic intent, never the executor's resource inventory
//! or Engine's observed counters. Checking a snapshot cannot authorize or settle physical work.

use kuna_core::{Failure, inspection::CoreSnapshot};
use kuna_engine::{
    Engine,
    inspection::{AdmissionView, EngineSnapshot, NamespaceOwner, OperationKind, OperationPhase},
};

use super::super::operations::check_credits_with_lifecycles;
use super::{
    CloseIntent, EXPECTED_ENVELOPE_BYTES, Error, MODEL_CONFIG, Model, PRESSURE_BODY_BYTES,
    PendingIo, Phase, SEEDED_ENGINE_LIMITS, SIGNATURE_PRIME, key_for, require, value_digest,
};

#[derive(Default)]
struct Occupied {
    entries: usize,
    uploads: usize,
    reserved_bytes: u64,
    stored_bytes: u64,
}

impl Model {
    fn occupied(&self) -> Occupied {
        let mut used = Occupied::default();
        for value in self.live.iter().flatten() {
            used.entries += 1;
            used.stored_bytes += value.body_bytes + EXPECTED_ENVELOPE_BYTES;
        }
        for request in self.pending.iter().flatten() {
            used.entries += 1;
            let charge = request.value.body_bytes + EXPECTED_ENVELOPE_BYTES;
            if request.phase == Phase::Cancelled {
                used.stored_bytes += charge;
            } else {
                used.uploads += 1;
                used.reserved_bytes += charge;
            }
        }
        for (index, reader) in self.pinned.iter().enumerate() {
            let Some(pin) = reader else { continue };
            // Two readers can share one retired entry. A linked version was counted above.
            let is_linked = self.live[usize::from(pin.key_index)]
                .is_some_and(|value| value.version == pin.value.version);
            let is_counted = self.pinned[..index].iter().flatten().any(|other| {
                other.key_index == pin.key_index && other.value.version == pin.value.version
            });
            if !is_linked && !is_counted {
                used.entries += 1;
                used.stored_bytes += pin.value.body_bytes + EXPECTED_ENVELOPE_BYTES;
            }
        }
        used
    }

    /// Direct reservations must respect conflicts first. Several limits can then bind at once.
    pub(super) fn upload_blockers(&self, key_index: u8, body_bytes: u64) -> [Option<Failure>; 3] {
        let has_writer = self
            .pending
            .iter()
            .flatten()
            .any(|request| request.phase != Phase::Cancelled && request.key_index == key_index);
        if self.admission.is_some() || self.is_fenced(usize::from(key_index)) || has_writer {
            return [Some(Failure::Busy), None, None];
        }
        let used = self.occupied();
        let total = used.stored_bytes + used.reserved_bytes + body_bytes + EXPECTED_ENVELOPE_BYTES;
        [
            (total > MODEL_CONFIG.disk_bytes_max).then_some(Failure::Capacity),
            (used.entries == MODEL_CONFIG.entries_max).then_some(Failure::MetadataFull),
            (used.uploads == MODEL_CONFIG.uploads_max).then_some(Failure::UploadsFull),
        ]
    }

    /// Verifies modeled values and charges, folding expected live digests into the run signature.
    pub(super) fn check(&self, state: &Engine, signature: &mut u64) -> Result<(), Error> {
        let used = self.occupied();
        require(
            state.uploads().count() == used.uploads,
            "upload/model bijection",
        )?;
        for request in self.pending.iter().flatten() {
            let entry = state
                .entry(request.entry)
                .ok_or(Error::Check("missing owned entry"))?;
            let expected_state = if request.phase == Phase::Cancelled {
                kuna_core::EntryState::Garbage
            } else {
                kuna_core::EntryState::Private
            };
            require(
                entry.state() == expected_state
                    && entry.value().key() == key_for(request.key_index)
                    && entry.value().body_bytes() == request.value.body_bytes,
                "owned entry identity",
            )?;

            if request.phase == Phase::Cancelled {
                require(
                    state.upload(request.upload).is_none(),
                    "cancelled request retains upload slot",
                )?;
            } else {
                let upload = state
                    .upload(request.upload)
                    .ok_or(Error::Check("missing upload owner"))?;
                let expected_phase = match request.phase {
                    Phase::Writing => kuna_core::UploadState::Receiving,
                    Phase::Sealed => kuna_core::UploadState::Ready,
                    Phase::Publishing => kuna_core::UploadState::Publishing,
                    Phase::Cancelled => unreachable!("cancelled requests have no upload"),
                };
                require(
                    upload.entry() == request.entry
                        && upload.written_bytes() == request.written_bytes
                        && upload.state() == expected_phase,
                    "private operation correspondence",
                )?;
            }
        }

        self.check_pins(&state.inspect(0))?;

        for (index, expected) in self.live.iter().enumerate() {
            let found = state.lookup(key_for(
                u8::try_from(index).expect("model key indices are below eight"),
            ));
            require(expected.is_some() == found.is_some(), "lookup presence")?;
            let signature_digest = if let Some(value) = expected {
                let observed = state
                    .entry(found.ok_or(Error::Check("missing live entry"))?)
                    .ok_or(Error::Check("stale live entry"))?
                    .value();
                let expected_digest = value_digest(*value);
                require(
                    observed.digest() == expected_digest
                        && observed.body_bytes() == value.body_bytes,
                    "lookup value",
                )?;
                expected_digest
            } else {
                [0; 32]
            };

            for byte in signature_digest {
                *signature = (*signature ^ u64::from(byte)).wrapping_mul(SIGNATURE_PRIME);
            }
        }

        for pin in self.pinned.iter().flatten() {
            let actual = state
                .reader(pin.reader)
                .ok_or(Error::Check("missing pinned reader"))?;
            require(actual.entry() == pin.entry, "pinned read identity")?;
            let value = state
                .entry(actual.entry())
                .ok_or(Error::Check("missing pinned entry"))?
                .value();
            require(
                value.key() == key_for(pin.key_index)
                    && value.digest() == value_digest(pin.value)
                    && value.body_bytes() == pin.value.body_bytes,
                "pinned value",
            )?;
        }

        let capture = state.inspect(0);
        require(
            used.reserved_bytes == capture.reserved_bytes,
            "model reservation sum",
        )?;
        require(
            used.stored_bytes == capture.stored_bytes,
            "model storage sum",
        )
    }

    /// Checks that each modeled job has exactly one matching operation record, with its expected
    /// identity and phase. Also checks namespace owners and credit totals.
    pub(super) fn check_operations(&self, capture: &EngineSnapshot) -> Result<(), Error> {
        self.check_credits(capture)?;
        self.check_namespace(capture)?;

        let mut count = 0;
        for request in self.pending.iter().flatten() {
            let Some(io) = request.pending_io else {
                continue;
            };
            count += 1;
            let (id, phase, kind, offset, bytes) = match io {
                PendingIo::Write { operation, count_bytes } => (
                    operation,
                    OperationPhase::Queued,
                    None,
                    request.written_bytes,
                    usize::try_from(count_bytes)
                        .expect("modeled write chunks are at most 17 bytes"),
                ),
                PendingIo::Publish { operation, stage } => {
                    (operation, stage.phase(), Some(OperationKind::Publish), 0, 0)
                }
            };
            let view = capture
                .operations
                .iter()
                .flatten()
                .find(|view| view.operation == id)
                .ok_or(Error::Check("missing operation identity"))?;
            require(
                view.entry == request.entry
                    && view.upload == Some(request.upload)
                    && view.phase == phase
                    && view.kind == kind
                    && view.offset_bytes == offset
                    && view.count_bytes == bytes,
                "pending operation identity",
            )?;
        }

        for pin in self.pinned.iter().flatten() {
            let Some((operation, phase)) = pin.close.and_then(CloseIntent::operation) else {
                continue;
            };
            count += 1;
            let view = capture
                .operations
                .iter()
                .flatten()
                .find(|view| view.operation == operation)
                .ok_or(Error::Check("missing close operation"))?;
            require(
                view.entry == pin.entry
                    && view.reader == Some(pin.reader)
                    && view.upload.is_none()
                    && view.request.is_none()
                    && view.kind == Some(OperationKind::Close)
                    && view.phase == phase
                    && view.offset_bytes == 0
                    && view.count_bytes == 0,
                "close operation identity",
            )?;
        }
        if let Some(unlink) = self.admission.and_then(|owner| owner.unlink) {
            count += 1;
            require(
                capture.operations.iter().flatten().any(|view| {
                    view.operation == unlink.operation
                        && view.entry == unlink.entry
                        && view.phase == unlink.phase
                        && view.kind == Some(OperationKind::Evict)
                        && view.request.is_none()
                        && view.upload.is_none()
                        && view.reader.is_none()
                        && view.offset_bytes == 0
                        && view.count_bytes == 0
                }),
                "pressure victim identity",
            )?;
        }
        require(
            capture.operations.iter().flatten().count() == count,
            "extra operation identity",
        )
    }

    /// Checks reader-to-version ownership against a complete Core snapshot. A truncated capture
    /// cannot establish the absence of an extra reader.
    pub(super) fn check_pins(&self, capture: &CoreSnapshot) -> Result<(), Error> {
        require(
            !capture.transfers_truncated && capture.next_slot.is_none(),
            "incomplete pin observation",
        )?;
        require(
            capture.readers.iter().flatten().count() == self.pinned.iter().flatten().count(),
            "reader/model bijection",
        )?;
        for pin in self.pinned.iter().flatten() {
            let reader = capture
                .readers
                .iter()
                .flatten()
                .find(|reader| reader.request_id == pin.request)
                .ok_or(Error::Check("missing pinned reader"))?;
            require(
                reader.active && reader.entry == pin.entry,
                "pinned read identity",
            )?;
            let entry =
                capture.entries[pin.entry.slot()].ok_or(Error::Check("missing pinned entry"))?;
            let linked = self.live[pin.key_index as usize] == Some(pin.value);
            let expected_state = if linked {
                kuna_core::EntryState::Live
            } else {
                kuna_core::EntryState::Retired
            };
            let expected_pins = self
                .pinned
                .iter()
                .flatten()
                .filter(|other| other.entry == pin.entry)
                .count();
            require(
                entry.generation == pin.entry.generation()
                    && entry.body_bytes == pin.value.body_bytes
                    && entry.state == expected_state
                    && entry.reader_count as usize == expected_pins,
                "pinned entry ownership",
            )?;
        }
        Ok(())
    }

    /// Checks operation and buffer ownership against modeled work, not observed counters.
    pub(super) fn check_credits(&self, capture: &EngineSnapshot) -> Result<(), Error> {
        check_credits_with_lifecycles(
            capture,
            [0, self.queued_writes(), 0, 0],
            self.lifecycle_phases(),
            SEEDED_ENGINE_LIMITS,
        )?;
        require(capture.retired == 0, "unexpected credit owner")?;
        let expected = self.admission.map(|owner| AdmissionView {
            admission: owner.id,
            body_bytes: PRESSURE_BODY_BYTES,
            scan_remaining: MODEL_CONFIG.entries_max - usize::from(owner.visits),
            pending: owner.unlink.map(|unlink| unlink.operation),
            is_cancelled: owner.cancelled,
        });
        require(
            capture.pressure_admission == expected,
            "pressure admission owner",
        )
    }

    /// Checks the exact publication and eviction operations holding namespace fences.
    pub(super) fn check_namespace(&self, capture: &EngineSnapshot) -> Result<(), Error> {
        let mut expected = 0;
        for request in self.pending.iter().flatten() {
            if let Some(PendingIo::Publish { operation, .. }) = request.pending_io {
                expected += 1;
                require(
                    capture
                        .namespace_owners
                        .contains(&Some(NamespaceOwner::Publication(operation))),
                    "publication namespace owners",
                )?;
            }
        }
        if let Some(unlink) = self.admission.and_then(|owner| owner.unlink) {
            expected += 1;
            require(
                capture
                    .namespace_owners
                    .contains(&Some(NamespaceOwner::Eviction(unlink.operation))),
                "eviction namespace owner",
            )?;
        }
        require(
            capture.namespace_owners.iter().flatten().count() == expected,
            "publication namespace owners",
        )
    }

    /// Counts modeled writes still in their queued phase, including the current write if queued.
    pub(super) fn queued_writes(&self) -> usize {
        self.pending
            .iter()
            .flatten()
            .filter(|request| matches!(request.pending_io, Some(PendingIo::Write { .. })))
            .count()
    }

    /// Counts credits from publication, eviction and close intents in Preparing, Queued, Executing
    /// and AwaitingApplication order. Physical completion still holds an Executing credit until
    /// notification.
    pub(super) fn lifecycle_phases(&self) -> [usize; 4] {
        let phase_index = |phase| match phase {
            OperationPhase::Preparing => 0,
            OperationPhase::Queued => 1,
            OperationPhase::Executing => 2,
            OperationPhase::AwaitingApplication => 3,
        };

        let mut phases = [0; 4];
        if let Some(unlink) = self.admission.and_then(|owner| owner.unlink) {
            phases[phase_index(unlink.phase)] += 1;
        }
        for request in self.pending.iter().flatten() {
            if let Some(PendingIo::Publish { stage, .. }) = request.pending_io {
                phases[phase_index(stage.phase())] += 1;
            }
        }
        for pin in self.pinned.iter().flatten() {
            if let Some((_, phase)) = pin.close.and_then(CloseIntent::operation) {
                phases[phase_index(phase)] += 1;
            }
        }
        phases
    }

    /// Predicts credit availability from modeled work without consulting Engine.
    pub(super) fn has_credit(&self) -> bool {
        self.queued_writes() + self.lifecycle_phases().iter().sum::<usize>()
            < SEEDED_ENGINE_LIMITS.operations_max
    }

    /// Predicts whether publication or eviction fences the selected fixture key.
    pub(super) fn is_fenced(&self, key_index: usize) -> bool {
        self.admission
            .and_then(|owner| owner.unlink)
            .is_some_and(|unlink| usize::from(unlink.key_index) == key_index)
            || self.pending.iter().flatten().any(|request| {
                request.key_index as usize == key_index
                    && matches!(request.pending_io, Some(PendingIo::Publish { .. }))
            })
    }
}
