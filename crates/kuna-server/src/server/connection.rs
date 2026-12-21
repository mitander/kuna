//! Transport buffers allocated at startup and resources owned by each request phase.
//!
//! Even an error response can still hold an upload or reader. When the connection closes, the
//! server schedules workers to close any remaining files. It must apply the close results before
//! releasing the corresponding pins or allowing private file cleanup.
//!
//! Diagnostic phase tags describe the request. They don't control what it does next.

use std::{fs::File, mem, ops::Range};

use kuna_core::{EntryId, Key, ReaderId, UploadId};
use kuna_engine::{AdmissionId, OperationId, PinnedRead, PrivateFile};

use super::{Error, fatal_invariant, response, transport::Socket};
use crate::{
    files::TRANSFER_BYTES,
    inspection::{ConnectionPhase, ConnectionView},
    protocol::HEADER_BYTES_MAX,
};

// Delay spending the request's one window until a wait lasts long enough. Draining immediately can
// fill the window long before the upstream sender needs its next writable event.
const READ_AHEAD_DELAY_MS: u64 = 1_500;
const READ_AHEAD_BYTES: usize = 256 * 1024;

/// One reusable socket slot with fixed buffers retained across requests.
/// The prefix holds the head and any body bytes buffered with it.
pub(super) struct Connection {
    /// Active request, or none when the reusable slot is available.
    pub(super) request: Option<Request>,
    /// Input region retaining the head and any body prefix read with it.
    pub(super) request_prefix: Box<[u8]>,
    /// Transfer storage reused by the active phase.
    pub(super) buffer: Box<[u8]>,
    /// Storage for the active request's unissued PUT suffix. Jobs never borrow it.
    pub(super) read_ahead: Box<[u8]>,
}

/// An accepted socket with phase-owned resources and an absolute deadline since server startup.
/// Input and phase changes never renew the deadline. Dropping a request doesn't release Core pins.
pub(super) struct Request {
    /// Accepted nonblocking peer socket.
    pub(super) socket: Socket,
    /// Absolute expiration in milliseconds since server startup.
    pub(super) deadline_ms: u64,
    /// Unread range in the slot's read-ahead buffer. Copying bytes to transfer storage advances
    /// the start before the driver prepares a disk write.
    pub(super) suffix: Range<usize>,
    /// Exclusive end for delayed reads. Moving bytes to transfer storage doesn't refund them.
    pub(super) suffix_limit: usize,
    /// Current phase and its request-owned resources.
    pub(super) phase: Phase,
}

/// State and resources for each request phase, separate from diagnostic tags.
/// Pending phases retain cancellation identities while the driver owns the operation continuation.
/// The used prefix bytes include any body bytes buffered with the head.
pub(super) enum Phase {
    /// Read the head into the request-prefix buffer before routing.
    Headers { used_bytes: usize },
    /// Wait for reservation or advance pressure reclamation.
    Admitting(Admission),
    /// A validated GET awaiting namespace settlement, with no issued read, pin or credit.
    OpeningRead(Key),
    /// Retain a reservation while waiting to prepare private-file setup.
    CreatingUpload(UploadProgress),
    /// Receive or write body bytes with the private descriptor locally owned.
    Upload(Upload),
    /// Wait for the driver to submit the job or apply its result.
    Pending {
        operation: OperationId,
        request: PendingRequest,
    },
    /// Hold the pin for verification or error handling. A failed open can leave it without a file.
    Verify(PinnedRead<File>),
    /// Send verified data and retain the descriptor for subsequent chunks.
    Send(Download),
    /// Send a buffered reply while retaining any resources needed for cleanup.
    Response(Response),
}

/// Operation-specific cancellation and diagnostic facts, separate from the driver's disk owner.
/// Publication leaves progress and rollback ownership with the driver's pending record.
pub(super) enum PendingRequest {
    /// Private-file creation can still be cancelled by upload identity.
    Setup { upload: UploadId },
    /// Body write in flight. The copied progress excludes this write.
    Write {
        upload: UploadId,
        written_bytes: u64,
    },
    /// Publication can roll back until the executor accepts it. After that, disconnect only
    /// suppresses the reply.
    Publication,
    /// File open in flight. The reader identity remains available for cancellation.
    ReadOpen { reader: ReaderId },
    /// Verification chunk in flight. Progress excludes the outstanding chunk.
    Verification {
        reader: ReaderId,
        verified_bytes: u64,
    },
    /// Streaming chunk in flight. Progress excludes the outstanding chunk.
    Streaming {
        reader: ReaderId,
        streamed_bytes: u64,
    },
    /// Victim unlink in flight under a cancellable pressure-admission identity.
    Admission { admission: AdmissionId },
}

impl PendingRequest {
    fn owner(&self) -> Owner {
        match *self {
            Self::Setup { upload } | Self::Write { upload, .. } => Owner::Reservation(upload),
            Self::ReadOpen { reader }
            | Self::Verification { reader, .. }
            | Self::Streaming { reader, .. } => Owner::Reader(reader),
            Self::Admission { admission } => Owner::Admission(admission),
            Self::Publication => Owner::None,
        }
    }

    fn tag(&self) -> ConnectionPhase {
        match self {
            Self::Setup { .. } | Self::ReadOpen { .. } | Self::Admission { .. } => {
                ConnectionPhase::Headers
            }
            Self::Write { .. } | Self::Publication => ConnectionPhase::Upload,
            Self::Verification { .. } => ConnectionPhase::Verify,
            Self::Streaming { .. } => ConnectionPhase::Send,
        }
    }

    fn transferred_bytes(&self) -> Option<u64> {
        match *self {
            Self::Write { written_bytes, .. } => Some(written_bytes),
            Self::Verification { verified_bytes, .. } => Some(verified_bytes),
            Self::Streaming { streamed_bytes, .. } => Some(streamed_bytes),
            Self::Setup { .. } | Self::ReadOpen { .. } | Self::Admission { .. } => Some(0),
            Self::Publication => None,
        }
    }
}

/// Admission continuation. Engine owns the pressure lease and its bounded reclamation budget.
pub(super) struct Admission {
    /// Target key for the upload being admitted.
    pub(super) key: Key,
    /// Full declared body length, excluding the envelope.
    pub(super) body_bytes: u64,
    /// Body bytes held in transfer storage, including any moved from the suffix at resumption.
    pub(super) initial_bytes: usize,
    /// Only reclamation has an Engine owner to resume or cancel.
    pub(super) state: AdmissionState,
}

/// The worker wait precedes the first attempt. It never suspends an existing pressure claim.
pub(super) enum AdmissionState {
    /// Ordinary admission, possibly behind close debt or another pressure claim.
    Waiting,
    /// No reservation or claim. The timestamp identifies the stalled jobs and starts read-ahead.
    Deferred { since_ms: u64 },
    /// Exclusive reclamation claim to advance or cancel.
    Reclaiming(AdmissionId),
}

impl Admission {
    /// Identity of the pressure claim held by this request, not by a competing admission.
    pub(super) fn pressure(&self) -> Option<AdmissionId> {
        match self.state {
            AdmissionState::Reclaiming(id) => Some(id),
            AdmissionState::Waiting | AdmissionState::Deferred { .. } => None,
        }
    }

    /// Bytes still needed before the body is complete, including during victim unlink.
    pub(super) fn remaining_input(&self, suffix: &Range<usize>) -> u64 {
        self.body_bytes - self.initial_bytes as u64 - suffix.len() as u64
    }
}

/// Driver-side upload identity and progress, retained with the idle file or its continuation.
#[derive(Clone, Copy)]
pub(super) struct UploadProgress {
    /// Reservation identity used to resume or cancel the upload.
    pub(super) id: UploadId,
    /// Private entry that retains the reservation.
    pub(super) entry: EntryId,
    /// Full declared body length, excluding the envelope.
    pub(super) body_bytes: u64,
    /// Body bytes already acknowledged by write application.
    pub(super) written_bytes: u64,
    /// Transfer prefix awaiting preparation or write application, excluding the unissued suffix.
    pub(super) buffered_bytes: usize,
}

impl UploadProgress {
    /// EOF matters only for bytes not already in the transfer prefix or unissued suffix.
    pub(super) fn remaining_input(&self, suffix: &Range<usize>) -> u64 {
        self.body_bytes - self.written_bytes - self.buffered_bytes as u64 - suffix.len() as u64
    }
}

/// Bounds one read by the missing input, socket turn and unused lifetime allowance.
pub(super) fn read_ahead_range(
    suffix_end: usize,
    suffix_limit: usize,
    remaining_bytes: u64,
    pending_ms: u64,
) -> Option<Range<usize>> {
    if pending_ms < READ_AHEAD_DELAY_MS {
        return None;
    }
    let limit = (suffix_limit - suffix_end).min(TRANSFER_BYTES);
    let count = usize::try_from(remaining_bytes.min(limit as u64))
        .expect("the read-ahead limit fits in the connection buffer");
    (count > 0).then_some(suffix_end..suffix_end + count)
}

/// Private file, reservation identity and acknowledged write progress.
/// Successful prefixes, including those before a write failure, are applied before returning to
/// this phase. A completion still owned by Engine has not yet advanced these counters.
/// Cancellation keeps the full charge.
pub(super) struct Upload {
    /// Progress to transfer to the driver continuation when submitting a write.
    pub(super) progress: UploadProgress,
    /// Descriptor to transfer to the next job or retire on cancellation.
    pub(super) file: PrivateFile<File>,
}

/// Second-pass streaming through the same verified descriptor, preserving its pin until close.
pub(super) struct Download {
    /// Verified descriptor and pin used for subsequent streaming chunks.
    pub(super) read: PinnedRead<File>,
    /// Encoded or streamed bytes waiting for socket delivery.
    pub(super) output: Output,
}

/// A buffered response that can still own resources while waiting to send its output.
pub(super) struct Response {
    /// Buffered reply and its socket-write cursor.
    pub(super) output: Output,
    /// Resource to cancel or retire when the response ends.
    pub(super) retained: Owner,
    /// Applied request progress retained for inspection during the reply.
    pub(super) transferred_bytes: u64,
}

/// Resources that still need a Core transition to release them.
/// A pending open or create owns a cancellation identity while its descriptor belongs to the job.
pub(super) enum Owner {
    /// No request-owned resource needs a cancellation or close transition.
    None,
    /// Pressure claim to cancel, even if victim work must still settle.
    Admission(AdmissionId),
    /// Upload reservation whose descriptor is not owned by the request.
    Reservation(UploadId),
    /// Upload reservation and locally owned private descriptor.
    Upload(Upload),
    /// Read identity to cancel while the job owns physical resources.
    Reader(ReaderId),
    /// Locally owned pinned read to retire through Engine.
    Read(PinnedRead<File>),
}

/// One bounded buffer's pending socket output. A short write advances only `sent_bytes`.
/// The driver maintains `sent_bytes <= used_bytes <= buffer.len()` and preserves unsent bytes.
pub(super) struct Output {
    /// Initialized bytes in the current output buffer range.
    pub(super) used_bytes: usize,
    /// Prefix of that range already accepted by the socket.
    pub(super) sent_bytes: usize,
}

impl Connection {
    /// Allocates the slot's fixed buffers once, without accepting a socket or admitting work.
    pub(super) fn new() -> Self {
        Self {
            request: None,
            request_prefix: vec![0; HEADER_BYTES_MAX].into_boxed_slice(),
            buffer: vec![0; TRANSFER_BYTES].into_boxed_slice(),
            read_ahead: vec![0; READ_AHEAD_BYTES].into_boxed_slice(),
        }
    }
}

impl Request {
    /// Starts reading headers on an already nonblocking socket.
    /// The deadline is measured from server startup.
    pub(super) fn new(socket: impl Into<Socket>, deadline_ms: u64) -> Self {
        Self {
            socket: socket.into(),
            deadline_ms,
            suffix: 0..0,
            suffix_limit: READ_AHEAD_BYTES,
            phase: Phase::Headers { used_bytes: 0 },
        }
    }

    /// Replaces the current phase. Transfer any owned resources to the job or continuation first.
    /// The pending phase retains cancellation identities, not descriptors. Publication uses no
    /// cancellable upload owner.
    pub(super) fn wait(&mut self, operation: OperationId, request: PendingRequest) {
        self.phase = Phase::Pending { operation, request };
    }

    /// Identifies the driver continuation this request is waiting for. The driver still owns
    /// settlement if the request stops waiting or disconnects.
    pub(super) fn pending_operation(&self) -> Option<OperationId> {
        match self.phase {
            Phase::Pending { operation, .. } => Some(operation),
            _ => None,
        }
    }

    /// Encodes a response, then transfers any upload or reader to it until the connection closes.
    /// Encoding failure leaves resources with the old phase for cleanup. Discard partial bytes.
    /// The body is borrowed only during encoding, not while sending the response. An in-flight
    /// publication can respond only through result application.
    pub(super) fn respond(
        &mut self,
        buffer: &mut [u8],
        message: response::Message<'_>,
    ) -> Result<(), Error> {
        let transferred_bytes = self.phase.transferred_bytes().ok_or(Error::State)?;
        let mut response = Response::encode(buffer, message)?;
        response.transferred_bytes = transferred_bytes;

        // Don't return while moving these resources. Dropping them would leave Core records active.
        let previous = mem::replace(&mut self.phase, Phase::Headers { used_bytes: 0 });
        response.retained = previous.into_owner();
        self.phase = Phase::Response(response);
        Ok(())
    }

    /// Takes the upload for an owned body-write or publication job. Other phases are rejected
    /// unchanged. Success leaves empty header state. Restore the returned resources or settle the
    /// upload before polling or inspection. A namespace result must be applied before conflicting
    /// same-key namespace work, even on failure.
    pub(super) fn take_upload(&mut self) -> Result<Upload, Error> {
        match mem::replace(&mut self.phase, Phase::Headers { used_bytes: 0 }) {
            Phase::Upload(upload) => Ok(upload),
            other => {
                self.phase = other;
                Err(Error::State)
            }
        }
    }

    /// Takes an idle read for a verification or streaming job. Other phases keep their resources.
    /// Success leaves an empty header phase. Restore the read, transfer it to a job, or retire it
    /// before another turn.
    pub(super) fn take_read(&mut self) -> Result<PinnedRead<File>, Error> {
        match mem::replace(&mut self.phase, Phase::Headers { used_bytes: 0 }) {
            Phase::Verify(read) => Ok(read),
            Phase::Send(download) => Ok(download.read),
            other => {
                self.phase = other;
                Err(Error::State)
            }
        }
    }

    /// Starts response streaming with the file and pin after Engine records complete verification.
    /// Does not rehash the body. A wrong phase or unverified read keeps its resources unchanged.
    pub(super) fn start_send(&mut self, output: Output) -> Result<(), Error> {
        match mem::replace(&mut self.phase, Phase::Headers { used_bytes: 0 }) {
            Phase::Verify(read) if read.is_verified() => {
                self.phase = Phase::Send(Download { read, output });
                Ok(())
            }
            other => {
                self.phase = other;
                Err(Error::State)
            }
        }
    }

    /// Copies redacted request facts, resolving pending publication progress through its owner.
    pub(super) fn view(
        &self,
        slot: usize,
        publication_written_bytes: impl FnOnce(OperationId) -> u64,
    ) -> ConnectionView {
        let (phase, upload, reader) = match &self.phase {
            Phase::Headers { .. } | Phase::OpeningRead(_) => (ConnectionPhase::Headers, None, None),
            Phase::Admitting(_) => (ConnectionPhase::Headers, None, None),
            Phase::CreatingUpload(upload) => (ConnectionPhase::Headers, Some(upload.id), None),
            Phase::Upload(upload) => (ConnectionPhase::Upload, Some(upload.progress.id), None),
            Phase::Pending { request, .. } => {
                let (upload, reader) = request.owner().identities();
                (request.tag(), upload, reader)
            }
            Phase::Verify(read) => (ConnectionPhase::Verify, None, Some(read.reader())),
            Phase::Send(download) => (ConnectionPhase::Send, None, Some(download.read.reader())),
            Phase::Response(response) => {
                let (upload, reader) = match &response.retained {
                    Owner::None | Owner::Admission(_) => (None, None),
                    Owner::Reservation(upload) => (Some(*upload), None),
                    Owner::Upload(upload) => (Some(upload.progress.id), None),
                    Owner::Reader(reader) => (None, Some(*reader)),
                    Owner::Read(read) => (None, Some(read.reader())),
                };
                (ConnectionPhase::Response, upload, reader)
            }
        };

        let transferred_bytes = self.phase.transferred_bytes().unwrap_or_else(|| {
            let Some(operation) = self.pending_operation() else {
                fatal_invariant();
            };
            publication_written_bytes(operation)
        });
        ConnectionView {
            slot,
            phase,
            upload,
            reader,
            transferred_bytes,
            deadline_ms: self.deadline_ms,
        }
    }
}

impl Phase {
    /// Takes resources out of a phase without closing files or applying Core transitions.
    /// The server must schedule private closure before permitting cleanup and settle read closure
    /// before releasing its pin.
    pub(super) fn into_owner(self) -> Owner {
        match self {
            Self::Headers { .. } | Self::OpeningRead(_) => Owner::None,
            Self::Admitting(admission) => {
                admission.pressure().map_or(Owner::None, Owner::Admission)
            }
            Self::CreatingUpload(upload) => Owner::Reservation(upload.id),
            Self::Upload(upload) => Owner::Upload(upload),
            Self::Pending { request, .. } => request.owner(),
            Self::Verify(read) => Owner::Read(read),
            Self::Send(download) => Owner::Read(download.read),
            Self::Response(response) => response.retained,
        }
    }

    /// Reports request-local progress. Returns `None` for pending publication, whose progress
    /// lives in the driver.
    fn transferred_bytes(&self) -> Option<u64> {
        match self {
            Self::Headers { .. } | Self::OpeningRead(_) | Self::Admitting(_) => Some(0),
            Self::CreatingUpload(upload) => Some(upload.written_bytes),
            Self::Pending { request, .. } => request.transferred_bytes(),
            Self::Upload(upload) => Some(upload.progress.written_bytes),
            Self::Verify(read) => Some(read.verified_bytes()),
            Self::Send(download) => Some(download.read.streamed_bytes()),
            Self::Response(response) => Some(response.transferred_bytes),
        }
    }
}

impl Owner {
    fn identities(&self) -> (Option<UploadId>, Option<ReaderId>) {
        match self {
            Self::None | Self::Admission(_) => (None, None),
            Self::Reservation(upload) => (Some(*upload), None),
            Self::Upload(upload) => (Some(upload.progress.id), None),
            Self::Reader(reader) => (None, Some(*reader)),
            Self::Read(read) => (None, Some(read.reader())),
        }
    }
}

impl Response {
    /// Encodes a message into the caller's buffer without taking an upload or reader.
    /// Discard partial bytes if the buffer is too small. [`Request::respond`] transfers request
    /// resources only after successful encoding.
    pub(super) fn encode(buffer: &mut [u8], message: response::Message<'_>) -> Result<Self, Error> {
        let used_bytes = message.encode(buffer)?;
        Ok(Self {
            output: Output { used_bytes, sent_bytes: 0 },
            retained: Owner::None,
            transferred_bytes: 0,
        })
    }
}

#[cfg(test)]
mod tests {
    use kuna_core::Config;
    use kuna_engine::{AdmissionStart, Engine, Limits};

    use super::*;

    #[test]
    fn unit_read_ahead_waits_for_each_job_but_spends_one_allowance_per_request() {
        let mut engine = Engine::new(Config::standard(524_288), Limits::default()).unwrap();
        let id = engine.begin_upload(Key::Probe, 400_000).unwrap();
        let mut upload = UploadProgress {
            id,
            entry: engine.upload(id).unwrap().entry(),
            body_bytes: 400_000,
            written_bytes: 0,
            buffered_bytes: 7,
        };
        let range = |upload: UploadProgress, suffix: &Range<usize>, age| {
            read_ahead_range(
                suffix.end,
                READ_AHEAD_BYTES,
                upload.remaining_input(suffix),
                age,
            )
        };
        assert_eq!(range(upload, &(0..0), 1499), None);
        assert_eq!(range(upload, &(0..0), 1500), Some(0..65_536));

        // The first chunk has moved into a new write. Its space can't be spent twice.
        upload.written_bytes = 7;
        upload.buffered_bytes = 65_536;
        let suffix = 65_536..260_000;
        assert_eq!(range(upload, &suffix, 10), None);
        assert_eq!(range(upload, &suffix, 1500), Some(260_000..262_144));
        assert_eq!(range(upload, &(65_536..262_144), 2000), None);

        upload.written_bytes = 400_000 - 260_000 - 3;
        assert_eq!(range(upload, &suffix, 1500), Some(260_000..260_003));
        assert_eq!(range(upload, &(65_536..260_003), 1500), None);
    }

    #[test]
    fn unit_pending_request_mapping_retains_cancellation_and_progress() {
        let mut engine = Engine::new(Config::standard(1024), Limits::default()).unwrap();
        let upload = engine.begin_upload(Key::Probe, 10).unwrap();
        let key = Key::object(&[b'a'; 64]).unwrap();
        engine.recover_value(key, 10, [1; 32]).unwrap();
        let open = engine.prepare_read::<()>(key).unwrap().unwrap();
        let reader = open.reader();
        let mut admission_engine = Engine::new(Config::standard(58), Limits::default()).unwrap();
        admission_engine.recover_value(key, 10, [1; 32]).unwrap();
        let AdmissionStart::Reclaim(admission) =
            admission_engine.begin_admission(Key::Probe, 10).unwrap()
        else {
            panic!("the full store must start reclamation");
        };
        let cases = [
            (
                PendingRequest::Setup { upload },
                ConnectionPhase::Headers,
                Some(0),
                Owner::Reservation(upload),
            ),
            (
                PendingRequest::Write { upload, written_bytes: 4 },
                ConnectionPhase::Upload,
                Some(4),
                Owner::Reservation(upload),
            ),
            (
                PendingRequest::Publication,
                ConnectionPhase::Upload,
                None,
                Owner::None,
            ),
            (
                PendingRequest::ReadOpen { reader },
                ConnectionPhase::Headers,
                Some(0),
                Owner::Reader(reader),
            ),
            (
                PendingRequest::Verification { reader, verified_bytes: 6 },
                ConnectionPhase::Verify,
                Some(6),
                Owner::Reader(reader),
            ),
            (
                PendingRequest::Streaming { reader, streamed_bytes: 8 },
                ConnectionPhase::Send,
                Some(8),
                Owner::Reader(reader),
            ),
            (
                PendingRequest::Admission { admission },
                ConnectionPhase::Headers,
                Some(0),
                Owner::Admission(admission),
            ),
        ];
        for (request, tag, transferred_bytes, owner) in cases {
            assert_eq!(request.tag(), tag);
            let phase = Phase::Pending { operation: open.id(), request };
            assert_eq!(phase.transferred_bytes(), transferred_bytes);
            match (phase.into_owner(), owner) {
                (Owner::None, Owner::None) => {}
                (Owner::Reservation(actual), Owner::Reservation(expected)) => {
                    assert_eq!(actual, expected);
                }
                (Owner::Reader(actual), Owner::Reader(expected)) => assert_eq!(actual, expected),
                (Owner::Admission(actual), Owner::Admission(expected)) => {
                    assert_eq!(actual, expected)
                }
                _ => panic!("incorrect cancellation owner"),
            }
        }
        assert!(engine.rollback_read(open).unwrap().is_none());
        admission_engine.cancel_admission(admission).unwrap();
    }
}
