//! Transport buffers allocated at startup and resources owned by each request phase.
//!
//! An error response can still own an upload or reader. Changing to response state doesn't release
//! those resources. When the connection closes, the server closes files and applies the matching
//! Core transition. Diagnostic phase tags report state but do not drive the request.

use std::{fs::File, mem, net::TcpStream};

use kuna_core::{Digest, EntryId, ReaderId, UploadId};
use kuna_engine::PrivateFile;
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

/// An accepted socket and the phase that owns its resources. The deadline is measured from server
/// startup and never renewed by input or phase changes. Dropping the request doesn't release Core pins.
pub(super) struct Request {
    pub(super) socket: TcpStream,
    pub(super) deadline_ms: u64,
    pub(super) phase: Phase,
}

/// State and resources for each request phase, separate from diagnostic tags.
/// Setup must finish and its outcome be applied before returning to the poll loop, even on failure.
/// The used prefix bytes include any body bytes buffered with the head.
pub(super) enum Phase {
    Headers { used_bytes: usize },
    CreatingUpload(UploadId),
    Upload(Upload),
    OpeningRead(ReaderId),
    Verify(Verification),
    Send(Download),
    Response(Response),
}

/// Private file, reservation identity and acknowledged write progress.
/// A failed write can leave bytes that Core hasn't acknowledged. Cancellation keeps the full charge.
pub(super) struct Upload {
    pub(super) id: UploadId,
    pub(super) entry: EntryId,
    pub(super) file: PrivateFile<File>,
    pub(super) body_bytes: u64,
    pub(super) written_bytes: u64,
}

/// An open value file and the Core pin that keeps its entry charged.
/// Close the file before releasing the pin. Dropping this record does not notify Core.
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

/// A buffered response that can still own resources while waiting to send its output.
pub(super) struct Response {
    pub(super) output: Output,
    pub(super) retained: Owner,
    pub(super) transferred_bytes: u64,
}

/// Resources that still need a Core transition to release them.
/// A pending open or create owns a record but has no file yet.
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

    /// Copies the phase and resource identities without sensitive data.
    /// Returns `None` for an empty slot.
    pub(super) fn view(&self, slot: usize) -> Option<ConnectionView> {
        self.request.as_ref().map(|request| request.view(slot))
    }
}

impl Request {
    /// Starts reading headers on an already nonblocking socket.
    /// The deadline is measured from server startup.
    pub(super) fn new(socket: TcpStream, deadline_ms: u64) -> Self {
        Self {
            socket,
            deadline_ms,
            phase: Phase::Headers { used_bytes: 0 },
        }
    }

    /// Encodes the response before moving resources.
    /// Keeps any upload or reader until the connection closes.
    /// If encoding fails, the old phase still owns its resources for cleanup. Discard partial bytes.
    /// The message borrows its body only during encoding, not while the response is sent.
    pub(super) fn respond(
        &mut self,
        buffer: &mut [u8],
        message: response::Message<'_>,
    ) -> Result<(), Error> {
        let mut response = Response::encode(buffer, message)?;
        response.transferred_bytes = self.phase.transferred_bytes();

        // Don't return while moving these resources. Dropping them would leave Core records active.
        let previous = mem::replace(&mut self.phase, Phase::Headers { used_bytes: 0 });
        response.retained = previous.into_owner();
        self.phase = Phase::Response(response);
        Ok(())
    }

    /// Takes the private file for synchronous publication. Apply its physical result before polling,
    /// inspection or another namespace operation, even on failure.
    /// Other phases are rejected unchanged. Success leaves empty header state until publication finishes.
    pub(super) fn take_upload(&mut self) -> Result<Upload, Error> {
        match mem::replace(&mut self.phase, Phase::Headers { used_bytes: 0 }) {
            Phase::Upload(upload) => Ok(upload),
            other => {
                self.phase = other;
                Err(Error::State)
            }
        }
    }

    /// Moves the file and pin into response streaming. The caller must have verified the body first.
    /// Checks only the phase, not the digest or length. A wrong phase leaves resource ownership unchanged.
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
    /// Takes resources out of a phase without closing files or applying Core transitions.
    /// The server must close any files before cancelling the upload or releasing the pin.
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
    /// Encodes a message into the caller's buffer without taking any request resources.
    /// The returned response owns no upload or reader. Discard partial bytes if the buffer is too small.
    /// [`Request::respond`] moves existing resources into the response only after encoding succeeds.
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
