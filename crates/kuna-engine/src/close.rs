//! A worker closes the descriptor. Engine releases the operation credit and any reader pin only
//! when it applies the close result. A read that never acquired a descriptor needs no close job.

use kuna_core::{EntryId, ReaderId};

use crate::{
    Engine, OperationError, PinnedRead, PrivateFile, Rejected,
    operation::{Completion, Job, Outcome, Work},
};

/// The entry and optional read pin retained by an outstanding descriptor close.
/// A private close has no read pin but fences the entry's key until application.
#[derive(Clone, Copy)]
pub(super) struct CloseWork {
    /// Entry whose descriptor is retiring.
    pub(super) entry: EntryId,
    /// Read pin to release on application, or none for a private close.
    pub(super) reader: Option<ReaderId>,
}

/// Resources awaiting physical descriptor closure. An unissued rejection returns them unchanged.
///
/// Wrapping a read for closure does not submit or apply that closure:
///
/// ```compile_fail
/// #![deny(unused_must_use)]
/// use kuna_engine::{Closing, PinnedRead};
/// fn discard(read: PinnedRead<()>) {
///     Closing::Read(read);
/// }
/// ```
#[must_use = "prepare and apply closure through the Engine, dropping this owner does not release its pin or authorize cleanup"]
pub enum Closing<F> {
    /// Supply the file's own entry ID so the close fences the right key. Engine checks the
    /// entry and outstanding work, not which file the descriptor refers to.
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
    ///
    /// A private close uses the entry to identify its key until application. Close any descriptor
    /// returned by publication before preparing other work that could remove or replace that
    /// entry. Preparing the close does not stop work on a different entry that was already issued
    /// or prepared for the same key.
    ///
    /// This modeled read keeps its pin until the close completion is applied:
    ///
    /// ```
    /// #![deny(unused_must_use)]
    /// use kuna_core::{Config, Key};
    /// use kuna_engine::{Closing, Engine, Job, Limits, OpenResult, Submission};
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
    /// engine.recover_value(Key::Probe, 0, [0; 32]).unwrap();
    /// let job = engine.prepare_read(Key::Probe).unwrap().unwrap();
    /// let completion = issue(&mut engine, job).open(|_| OpenResult::Opened(()));
    /// engine.finished(completion.receipt()).unwrap();
    /// let read = engine.apply_read(completion, &mut []).unwrap().read;
    /// let job = engine.prepare_close(Closing::Read(read)).unwrap().unwrap();
    /// let completion = issue(&mut engine, job).close();
    /// assert_eq!(engine.readers().count(), 1);
    /// engine.finished(completion.receipt()).unwrap();
    /// engine.apply_close(completion).unwrap();
    /// assert_eq!(engine.readers().count(), 0);
    /// assert_eq!(engine.operations().available, 8);
    /// ```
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

            if self.core.entry(record.entry).is_none() {
                return Err(OperationError::State);
            }
            let has_pending_entry_work = self.has_pending_entry(record.entry);
            let has_conflict = match record.reader {
                None => has_pending_entry_work,
                Some(reader) => self.operations.iter().any(|operation| {
                    matches!(
                        operation.phase.work(),
                        Some(Work::Read(work)) if work.reader == reader
                    ) || matches!(
                        operation.phase.work(),
                        Some(Work::Close(work)) if work.reader == Some(reader)
                    )
                }),
            };
            if has_conflict {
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
