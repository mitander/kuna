//! Startup-owned transport buffers and phase-specific request resources.
//!
//! A response can still own an upload or reader after an error. Moving into response state never
//! settles that ownership. The server closes descriptors and applies the matching core transition
//! when the connection closes. Diagnostic phases are projections, not executable request state.

use std::{fs::File, mem, net::TcpStream};

use kuna_core::{Digest, EntryId, ReaderId, UploadId};
use sha2::Sha256;

use super::{Error, response};
use crate::{
    files::TRANSFER_BYTES,
    inspection::{ConnectionPhase, ConnectionView},
    protocol::HEADER_BYTES_MAX,
};

/// One reusable socket slot with request-prefix and transfer buffers retained across requests.
/// The prefix holds the head and any body bytes buffered with it.
pub(super) struct Connection {
    pub(super) request: Option<Request>,
    pub(super) request_prefix: Box<[u8]>,
    pub(super) buffer: Box<[u8]>,
}

/// One accepted socket and its resource-owning phase. Its absolute server-relative deadline is never
/// renewed by input or phase changes. Dropping the request alone cannot settle core pins.
pub(super) struct Request {
    pub(super) socket: TcpStream,
    pub(super) deadline_ms: u64,
    pub(super) phase: Phase,
}

/// Request lifecycle payloads, independent of diagnostic tag spelling.
/// Setup phases must settle before returning to the poll loop, even when the syscall fails.
/// Prefix occupancy includes any body bytes buffered with the head.
pub(super) enum Phase {
    Headers { used_bytes: usize },
    CreatingUpload(UploadId),
    Upload(Upload),
    OpeningRead(ReaderId),
    Verify(Verification),
    Send(Download),
    Response(Response),
}

/// Private descriptor, reservation identity and acknowledged write progress.
/// After a failed write, the file can contain an unacknowledged prefix. Cancellation retains its full charge.
pub(super) struct Upload {
    pub(super) id: UploadId,
    pub(super) entry: EntryId,
    pub(super) file: File,
    pub(super) body_bytes: u64,
    pub(super) written_bytes: u64,
    pub(super) hasher: Sha256,
}

/// Open value descriptor paired with the core pin that retains its entry incarnation.
/// Close the descriptor before releasing the pin. Dropping this record does not notify the core.
pub(super) struct PinnedFile {
    pub(super) reader: ReaderId,
    pub(super) file: File,
    pub(super) body_bytes: u64,
}

/// Bounded first-pass body verification before any HTTP 200 response is sent.
pub(super) struct Verification {
    pub(super) read: PinnedFile,
    pub(super) expected_digest: Digest,
    pub(super) verified_bytes: u64,
    pub(super) hasher: Sha256,
}

/// Second-pass streaming through the same verified descriptor, preserving its pin until close.
pub(super) struct Download {
    pub(super) read: PinnedFile,
    pub(super) read_bytes: u64,
    pub(super) output: Output,
}

/// Complete buffered response whose pending output can outlive unsettled resource ownership.
pub(super) struct Response {
    pub(super) output: Output,
    pub(super) retained: Owner,
    pub(super) transferred_bytes: u64,
}

/// Resources still requiring core settlement. A pending open/create owns a record without a file.
pub(super) enum Owner {
    None,
    Reservation(UploadId),
    Upload(Upload),
    Reader(ReaderId),
    Read(PinnedFile),
}

/// One bounded buffer's pending socket output. A short write advances only `sent_bytes`.
/// The driver maintains `sent_bytes <= used_bytes <= buffer.len()` and preserves unsent bytes.
pub(super) struct Output {
    pub(super) used_bytes: usize,
    pub(super) sent_bytes: usize,
}

impl Connection {
    /// Allocates the slot's two fixed buffers once, without accepting a socket or admitting work.
    pub(super) fn new() -> Self {
        Self {
            request: None,
            request_prefix: vec![0; HEADER_BYTES_MAX].into_boxed_slice(),
            buffer: vec![0; TRANSFER_BYTES].into_boxed_slice(),
        }
    }

    /// Copies a redacted phase/owner observation, or `None` when the supplied slot is vacant.
    pub(super) fn view(&self, slot: usize) -> Option<ConnectionView> {
        self.request.as_ref().map(|request| request.view(slot))
    }
}

impl Request {
    /// Takes an already nonblocking socket and an absolute server-relative deadline into header state.
    pub(super) fn new(socket: TcpStream, deadline_ms: u64) -> Self {
        Self {
            socket,
            deadline_ms,
            phase: Phase::Headers { used_bytes: 0 },
        }
    }

    /// Encodes before moving ownership, retaining any upload or reader through response transmission.
    /// Encoding failure leaves the old phase available for close, but invalidates partial buffer bytes.
    /// The message borrows its body only during encoding, not while the response is sent.
    pub(super) fn respond(
        &mut self,
        buffer: &mut [u8],
        message: response::Message<'_>,
    ) -> Result<(), Error> {
        let mut response = Response::encode(buffer, message)?;
        response.transferred_bytes = self.phase.transferred_bytes();

        // An early return during this transfer would drop resources without settling core ownership.
        let previous = mem::replace(&mut self.phase, Phase::Headers { used_bytes: 0 });
        response.retained = previous.into_owner();
        self.phase = Phase::Response(response);
        Ok(())
    }

    /// Moves the private file into the synchronous publication scope. The caller must apply its
    /// physical result before polling, inspection or another namespace operation, even on failure.
    /// Rejects other phases without changing them. Success leaves empty header state during this scope.
    pub(super) fn take_upload(&mut self) -> Result<Upload, Error> {
        match mem::replace(&mut self.phase, Phase::Headers { used_bytes: 0 }) {
            Phase::Upload(upload) => Ok(upload),
            other => {
                self.phase = other;
                Err(Error::State)
            }
        }
    }

    /// Transfers the descriptor and pin to response streaming after the caller has verified the body.
    /// Checks the phase, not the digest or length. Wrong-phase failure preserves existing ownership.
    pub(super) fn start_send(&mut self, output: Output) -> Result<(), Error> {
        match mem::replace(&mut self.phase, Phase::Headers { used_bytes: 0 }) {
            Phase::Verify(verification) => {
                self.phase = Phase::Send(Download {
                    read: verification.read,
                    read_bytes: 0,
                    output,
                });
                Ok(())
            }
            other => {
                self.phase = other;
                Err(Error::State)
            }
        }
    }

    fn view(&self, slot: usize) -> ConnectionView {
        let (phase, upload, reader) = match &self.phase {
            Phase::Headers { .. } => (ConnectionPhase::Headers, None, None),
            Phase::CreatingUpload(upload) => (ConnectionPhase::Headers, Some(*upload), None),
            Phase::Upload(upload) => (ConnectionPhase::Upload, Some(upload.id), None),
            Phase::OpeningRead(reader) => (ConnectionPhase::Headers, None, Some(*reader)),
            Phase::Verify(verification) => (
                ConnectionPhase::Verify,
                None,
                Some(verification.read.reader),
            ),
            Phase::Send(download) => (ConnectionPhase::Send, None, Some(download.read.reader)),
            Phase::Response(response) => {
                let (upload, reader) = match &response.retained {
                    Owner::None => (None, None),
                    Owner::Reservation(upload) => (Some(*upload), None),
                    Owner::Upload(upload) => (Some(upload.id), None),
                    Owner::Reader(reader) => (None, Some(*reader)),
                    Owner::Read(read) => (None, Some(read.reader)),
                };
                (ConnectionPhase::Response, upload, reader)
            }
        };

        ConnectionView {
            slot,
            phase,
            upload,
            reader,
            transferred_bytes: self.phase.transferred_bytes(),
            deadline_ms: self.deadline_ms,
        }
    }
}

impl Phase {
    /// Moves outstanding resources out of a consumed phase without closing or settling them.
    /// The server must close any descriptors before applying cancellation or pin release.
    pub(super) fn into_owner(self) -> Owner {
        match self {
            Self::Headers { .. } => Owner::None,
            Self::CreatingUpload(upload) => Owner::Reservation(upload),
            Self::Upload(upload) => Owner::Upload(upload),
            Self::OpeningRead(reader) => Owner::Reader(reader),
            Self::Verify(verification) => Owner::Read(verification.read),
            Self::Send(download) => Owner::Read(download.read),
            Self::Response(response) => response.retained,
        }
    }

    fn transferred_bytes(&self) -> u64 {
        match self {
            Self::Headers { .. } | Self::CreatingUpload(_) | Self::OpeningRead(_) => 0,
            Self::Upload(upload) => upload.written_bytes,
            Self::Verify(verification) => verification.verified_bytes,
            Self::Send(download) => download.read_bytes,
            Self::Response(response) => response.transferred_bytes,
        }
    }
}

impl Response {
    /// Encodes a declared message into caller-owned storage without acquiring request resources.
    /// Returns a resource-free response on success. Too-small output invalidates all partial bytes.
    /// [`Request::respond`] attaches existing ownership only after encoding succeeds.
    pub(super) fn encode(buffer: &mut [u8], message: response::Message<'_>) -> Result<Self, Error> {
        let used_bytes = message.encode(buffer)?;
        Ok(Self {
            output: Output {
                used_bytes,
                sent_bytes: 0,
            },
            retained: Owner::None,
            transferred_bytes: 0,
        })
    }
}
