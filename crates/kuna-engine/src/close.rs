//! Descriptor retirement on the shared credit lifecycle. Physical close precedes pin release.

use kuna_core::{EntryId, ReaderId};

use crate::{
    Engine, OperationError, PinnedRead, PrivateFile, Rejected,
    operation::{Completion, Job, Outcome, Work},
};

#[derive(Clone, Copy)]
pub(crate) struct CloseWork {
    pub(crate) entry: EntryId,
    pub(crate) reader: Option<ReaderId>,
}

/// Resources awaiting physical descriptor closure. An unissued rejection returns them unchanged.
pub enum Closing<F> {
    /// A private descriptor whose charge must not be cleaned up before closure.
    Private(EntryId, PrivateFile<F>),
    /// An idle read whose pin stays active until close application, or descriptor-free preparation.
    Read(PinnedRead<F>),
}

/// An owned descriptor-close job using a credit but no transfer buffer.
pub type CloseJob<F> = Job<Closing<F>>;
/// Evidence that the executor finished dropping the descriptor, not just that closure was requested.
pub type CloseCompletion = Completion<()>;

impl<F> Job<Closing<F>> {
    /// Drops the descriptor on the executing thread. The returned completion still retains its
    /// credit and any read pin. A panic or missing outcome cannot authorize releasing either.
    pub fn close(self) -> CloseCompletion {
        drop(self.payload);
        Completion {
            job: Job { id: self.id, payload: () },
            outcome: Outcome::Close,
        }
    }
}

impl Engine {
    /// Claims a close credit for an idle descriptor. A read without a descriptor releases its pin
    /// immediately and returns None, without claiming a credit or issuing physical work.
    /// Pending read or private work rejects the exact owner. On pressure, retain it and retry
    /// without permitting private cleanup in the meantime.
    #[expect(
        clippy::result_large_err,
        reason = "Rejection returns inline descriptor ownership"
    )]
    pub fn prepare_close<F>(
        &mut self,
        closing: Closing<F>,
    ) -> Result<Option<CloseJob<F>>, Rejected<Closing<F>>> {
        let preparation = (|| {
            let record = match &closing {
                Closing::Private(entry, _) => CloseWork { entry: *entry, reader: None },
                Closing::Read(read) => {
                    let reader = self
                        .core
                        .reader(read.reader())
                        .ok_or(OperationError::State)?;
                    CloseWork {
                        entry: reader.entry(),
                        reader: Some(read.reader()),
                    }
                }
            };
            if self.core.entry(record.entry).is_none()
                || self.has_pending_entry(record.entry) && record.reader.is_none()
            {
                return Err(OperationError::State);
            }
            if record.reader.is_some_and(|reader| self.operations.iter().any(|operation| {
                matches!(operation.phase.work(), Some(Work::Read(work)) if work.reader == reader)
                    || matches!(operation.phase.work(), Some(Work::Close(work)) if work.reader == Some(reader))
            })) {
                return Err(OperationError::State);
            }
            Ok(record)
        })();
        let record = match preparation {
            Ok(record) => record,
            Err(error) => return Err(Rejected { error, owned: closing }),
        };
        if let Closing::Read(read) = &closing
            && read.file().is_none()
        {
            self.core
                .end_read(read.reader())
                .expect("idle descriptor-free read retains its pin");
            return Ok(None);
        }

        let slot = match self.available_operation() {
            Ok(slot) => slot,
            Err(error) => return Err(Rejected { error, owned: closing }),
        };
        let id = self.prepare_operation(slot, Work::Close(record));
        Ok(Some(Job { id, payload: closing }))
    }

    /// Applies observed closure, then releases the pin and credit exactly once. No filesystem work
    /// occurs here. Unknown closure retains the credit and pin until recovery.
    pub fn apply_close(
        &mut self,
        completion: CloseCompletion,
    ) -> Result<(), Rejected<CloseCompletion>> {
        let Ok(Work::Close(record)) = self.awaiting(&completion) else {
            return Err(Rejected {
                error: OperationError::State,
                owned: completion,
            });
        };
        if let Some(reader) = record.reader {
            self.core
                .end_read(reader)
                .expect("close operation retains its reader pin");
        }
        self.release_operation(completion.job.id);
        Ok(())
    }
}
