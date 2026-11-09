//! HTTP routing and bounded progression of data requests on the existing Server owner.
//!
//! Request phases prepare Engine jobs and retain their resources under pressure. Completion routing
//! stays in jobs, while polling supplies readiness, deadlines and opportunities to make progress.

use kuna_core::{Failure, Key};
use kuna_engine::{AdmissionProgress, OperationError};
use rustix::event::PollFlags;

use super::{
    Admission, CONNECTION_COUNT, Connection, ConnectionAction, ConnectionPhase, ConnectionView,
    DiskJob, Download, Error, Output, Owner, Phase, Request, Server, Upload, UploadStart,
    jobs::Continuation, operation_error, read_rejection, receive, response, send, upload_rejection,
};
use crate::{
    files::TRANSFER_BYTES,
    protocol::{self, HEADER_BYTES_MAX, Method, Route},
};

const ADMISSION_SCAN_MAX: usize = 16;
const COLLECTION_BODY_BYTES_MAX: u64 = 1024;

impl Server {
    fn handle_request(
        &mut self,
        request: &mut Request,
        received: &[u8],
        head_bytes: usize,
        buffer: &mut [u8],
        views: &[Option<ConnectionView>; CONNECTION_COUNT],
    ) -> Result<(), Error> {
        let head = match protocol::parse(&received[..head_bytes]) {
            Ok(head) => head,
            Err(_) => return request.respond(buffer, response::INVALID_REQUEST),
        };
        let route = match protocol::route(head.target) {
            Ok(route) => route,
            Err(_) => return request.respond(buffer, response::NOT_FOUND),
        };
        let body_bytes = head.content_length.unwrap_or(0);
        match route {
            Route::Inspection(slot) => {
                if head.method != Method::Get || body_bytes != 0 {
                    return request.respond(buffer, response::METHOD_NOT_ALLOWED);
                }
                self.respond_inspection(
                    request,
                    buffer,
                    slot,
                    views,
                    self.operator.as_ref().map(super::operator::Operator::view),
                )
            }
            Route::Collection => {
                if body_bytes > COLLECTION_BODY_BYTES_MAX {
                    return request.respond(buffer, response::COLLECTION_TOO_LARGE);
                }
                if body_bytes as usize > HEADER_BYTES_MAX - head_bytes {
                    return request.respond(buffer, response::HEAD_TOO_LARGE);
                }
                if received.len() - head_bytes < body_bytes as usize {
                    return Ok(());
                }
                if head.method != Method::Propfind {
                    return request.respond(buffer, response::METHOD_NOT_ALLOWED);
                }
                let mut output = [0; response::COLLECTION_BYTES_MAX];
                let message = response::collection(&mut output, head.target)?;
                request.respond(buffer, message)
            }
            Route::Object(key) => match head.method {
                Method::Put => {
                    let Some(body_bytes) = head.content_length else {
                        return request.respond(buffer, response::LENGTH_REQUIRED);
                    };
                    let initial = &received[head_bytes..];
                    if initial.len() as u64 > body_bytes {
                        return request.respond(buffer, response::INVALID_BODY);
                    }
                    self.begin_upload(request, buffer, key, body_bytes, initial)
                }
                Method::Get => {
                    if body_bytes != 0 {
                        return request.respond(buffer, response::INVALID_BODY);
                    }
                    self.begin_read(request, buffer, key)
                }
                _ => request.respond(buffer, response::METHOD_NOT_ALLOWED),
            },
        }
    }

    /// Retains the initial body prefix while admission or private-file setup waits for capacity.
    pub(super) fn begin_upload(
        &mut self,
        request: &mut Request,
        buffer: &mut [u8],
        key: Key,
        body_bytes: u64,
        initial: &[u8],
    ) -> Result<(), Error> {
        buffer[..initial.len()].copy_from_slice(initial);
        request.phase = Phase::Admitting(Admission {
            key,
            body_bytes,
            initial_bytes: initial.len(),
            pressure: None,
        });
        self.continue_admission(request, buffer)
    }

    fn continue_admission(
        &mut self,
        request: &mut Request,
        buffer: &mut [u8],
    ) -> Result<(), Error> {
        if self.has_close_debt() {
            return Ok(());
        }
        let Phase::Admitting(admission) = &mut request.phase else {
            return Err(Error::State);
        };
        let reserved = if let Some(owner) = admission.pressure {
            match self.engine.progress_admission(owner, ADMISSION_SCAN_MAX) {
                Ok(AdmissionProgress::Reserved(upload)) => Some(upload),
                Ok(AdmissionProgress::Evict(job)) => {
                    let Phase::Admitting(admission) =
                        std::mem::replace(&mut request.phase, Phase::Headers { used_bytes: 0 })
                    else {
                        return Err(Error::State);
                    };
                    request.wait(
                        job.id(),
                        Owner::Admission(owner),
                        0,
                        ConnectionPhase::Headers,
                    );
                    return self.enqueue(DiskJob::Evict(job), Continuation::Admission(admission));
                }
                Ok(AdmissionProgress::Continue) | Err(OperationError::OperationsFull) => {
                    return Ok(());
                }
                Err(OperationError::Core(failure)) => {
                    admission.pressure = None;
                    return request.respond(buffer, upload_rejection(failure.into())?);
                }
                Err(error) => return Err(operation_error(error)),
            }
        } else {
            if self.engine.admission_owner().is_some() {
                return Ok(());
            }
            match self
                .engine
                .begin_upload(admission.key, admission.body_bytes)
            {
                Ok(upload) => Some(upload),
                Err(Failure::Capacity | Failure::MetadataFull)
                    if self
                        .engine
                        .config()
                        .upload_fits_empty_store(admission.body_bytes) =>
                {
                    match self
                        .engine
                        .prepare_admission(admission.key, admission.body_bytes)
                    {
                        Ok(owner) => admission.pressure = Some(owner),
                        Err(failure) => {
                            return request.respond(buffer, upload_rejection(failure.into())?);
                        }
                    }
                    None
                }
                Err(failure) => return request.respond(buffer, upload_rejection(failure.into())?),
            }
        };
        if let Some(id) = reserved {
            let Phase::Admitting(admission) = &request.phase else {
                return Err(Error::State);
            };
            request.phase = Phase::CreatingUpload(UploadStart {
                id,
                entry: self.engine.upload(id).ok_or(Error::State)?.entry(),
                body_bytes: admission.body_bytes,
                written_bytes: 0,
                buffered_bytes: admission.initial_bytes,
            });
            self.create_upload(request)?;
        }
        Ok(())
    }

    fn create_upload(&mut self, request: &mut Request) -> Result<(), Error> {
        let Phase::CreatingUpload(start) = request.phase else {
            return Err(Error::State);
        };
        let job = match self.engine.prepare_setup(start.id) {
            Ok(job) => job,
            Err(OperationError::OperationsFull) => return Ok(()),
            Err(error) => return Err(operation_error(error)),
        };
        request.wait(
            job.id(),
            Owner::Reservation(start.id),
            0,
            ConnectionPhase::Headers,
        );
        self.enqueue(DiskJob::Setup(job), Continuation::Setup(start))
    }

    /// Prepares a pinned open or waits for a same-key fence without claiming a pin or credit.
    pub(super) fn begin_read(
        &mut self,
        request: &mut Request,
        buffer: &mut [u8],
        key: Key,
    ) -> Result<(), Error> {
        let job = match self.engine.prepare_read(key) {
            Ok(Some(job)) => job,
            Ok(None) => return request.respond(buffer, response::OBJECT_NOT_FOUND),
            Err(OperationError::Core(Failure::Busy)) => {
                // Even two startup-probe GETs can overlap a key's open fence. Keep the existing
                // slot and deadline until settlement permits preparation, without claiming a pin
                // or credit. Worker wakes and the bounded idle poll drive another attempt.
                request.phase = Phase::OpeningRead(key);
                return Ok(());
            }
            Err(OperationError::OperationsFull | OperationError::BuffersFull) => {
                return request.respond(buffer, response::READ_UNAVAILABLE);
            }
            Err(OperationError::Core(failure)) => {
                return request.respond(buffer, read_rejection(failure)?);
            }
            Err(error) => return Err(operation_error(error)),
        };
        request.wait(
            job.id(),
            Owner::Reader(job.reader()),
            0,
            ConnectionPhase::Headers,
        );
        self.enqueue(DiskJob::Open(job), Continuation::Open)
    }

    /// Transfers the private file into a write job, retaining it and its buffered prefix under pressure.
    pub(super) fn write_upload_chunk(
        &mut self,
        request: &mut Request,
        buffer: &mut [u8],
        count_bytes: usize,
    ) -> Result<(), Error> {
        let mut upload = request.take_upload()?;
        upload.buffered_bytes = count_bytes;
        let start = UploadStart {
            id: upload.id,
            entry: upload.entry,
            body_bytes: upload.body_bytes,
            written_bytes: upload.written_bytes,
            buffered_bytes: count_bytes,
        };
        let job = match self
            .engine
            .prepare_write(upload.id, upload.file, &buffer[..count_bytes])
        {
            Ok(job) => job,
            Err(rejected) => {
                let (error, file) = rejected.into_parts();
                upload.file = file;
                request.phase = Phase::Upload(upload);
                return if pressure(error) {
                    Ok(())
                } else {
                    Err(operation_error(error))
                };
            }
        };
        request.wait(
            job.id(),
            Owner::Reservation(start.id),
            start.written_bytes,
            ConnectionPhase::Upload,
        );
        self.enqueue(DiskJob::Write(job), Continuation::Write(start))
    }

    /// Prepares publication only after close debt settles. Rejection restores the private owner.
    pub(super) fn publish_upload(&mut self, request: &mut Request) -> Result<(), Error> {
        if self.has_close_debt() {
            return Ok(());
        }
        let upload = request.take_upload()?;
        let job = match self.engine.prepare_publication(upload.id, upload.file) {
            Ok(job) => job,
            Err(rejected) => {
                let (error, file) = rejected.into_parts();
                request.phase = Phase::Upload(Upload {
                    file: file.ok_or(Error::State)?,
                    ..upload
                });
                return if pressure(error) || error == OperationError::Core(Failure::Busy) {
                    Ok(())
                } else {
                    Err(operation_error(error))
                };
            }
        };
        request.wait(
            job.id(),
            Owner::None,
            upload.written_bytes,
            ConnectionPhase::Upload,
        );
        self.enqueue(
            DiskJob::PublishClosed(job),
            Continuation::Publish {
                upload: upload.id,
                entry: upload.entry,
                written_bytes: upload.written_bytes,
            },
        )
    }

    /// Advances one bounded request turn. Polling owns deadlines, disconnects and final closure.
    pub(super) fn step_connection(
        &mut self,
        connection: &mut Connection,
        events: PollFlags,
        views: &[Option<ConnectionView>; CONNECTION_COUNT],
    ) -> Result<ConnectionAction, Error> {
        self.event_position = self.event_position.saturating_add(1);
        let request = connection.request.as_mut().ok_or(Error::State)?;
        let buffer = &mut connection.buffer;
        match &mut request.phase {
            Phase::Headers { used_bytes } => {
                if !events.contains(PollFlags::IN) {
                    return Ok(ConnectionAction::KeepOpen);
                }
                let Some(count) = receive(
                    &request.socket,
                    &mut connection.request_prefix[*used_bytes..],
                )?
                else {
                    return Ok(ConnectionAction::KeepOpen);
                };
                if count == 0 {
                    return Ok(ConnectionAction::Close);
                }
                *used_bytes += count;
                let received = &connection.request_prefix[..*used_bytes];
                if let Some(head_bytes) = protocol::complete_head_bytes(received) {
                    self.handle_request(request, received, head_bytes, buffer, views)?;
                } else if *used_bytes == HEADER_BYTES_MAX {
                    request.respond(buffer, response::HEAD_TOO_LARGE)?;
                }
            }
            Phase::Admitting(_) => self.continue_admission(request, buffer)?,
            Phase::OpeningRead(key) => {
                let key = *key;
                self.begin_read(request, buffer, key)?;
            }
            Phase::CreatingUpload(_) => self.create_upload(request)?,
            Phase::Upload(upload) => {
                if upload.written_bytes == upload.body_bytes {
                    self.publish_upload(request)?;
                } else if upload.buffered_bytes > 0 {
                    let count = upload.buffered_bytes;
                    self.write_upload_chunk(request, buffer, count)?;
                } else if events.contains(PollFlags::IN) {
                    let wanted = (upload.body_bytes - upload.written_bytes)
                        .min(TRANSFER_BYTES as u64) as usize;
                    let Some(count) = receive(&request.socket, &mut buffer[..wanted])? else {
                        return Ok(ConnectionAction::KeepOpen);
                    };
                    if count == 0 {
                        return Ok(ConnectionAction::Close);
                    }
                    self.write_upload_chunk(request, buffer, count)?;
                }
            }
            Phase::Verify(_) => {
                let read = request.take_read()?;
                let progress = read.verified_bytes();
                let reader = read.reader();
                let job = match self.engine.prepare_verification(read) {
                    Ok(job) => job,
                    Err(rejected) => {
                        let (error, read) = rejected.into_parts();
                        request.phase = Phase::Verify(read);
                        return if pressure(error) {
                            Ok(ConnectionAction::KeepOpen)
                        } else {
                            Err(operation_error(error))
                        };
                    }
                };
                request.wait(
                    job.id(),
                    Owner::Reader(reader),
                    progress,
                    ConnectionPhase::Verify,
                );
                self.enqueue(DiskJob::Read(job), Continuation::Verify)?;
            }
            Phase::Send(download) => {
                if !events.contains(PollFlags::OUT) {
                    return Ok(ConnectionAction::KeepOpen);
                }
                if download.output.sent_bytes < download.output.used_bytes {
                    return send(&request.socket, buffer, &mut download.output);
                }
                if download.read.streamed_bytes() == download.read.body_bytes() {
                    return Ok(ConnectionAction::Close);
                }
                let read = request.take_read()?;
                let progress = read.streamed_bytes();
                let reader = read.reader();
                let job = match self.engine.prepare_stream(read) {
                    Ok(job) => job,
                    Err(rejected) => {
                        let (error, read) = rejected.into_parts();
                        request.phase = Phase::Send(Download {
                            read,
                            output: Output { used_bytes: 0, sent_bytes: 0 },
                        });
                        return if pressure(error) {
                            Ok(ConnectionAction::KeepOpen)
                        } else {
                            Err(operation_error(error))
                        };
                    }
                };
                request.wait(
                    job.id(),
                    Owner::Reader(reader),
                    progress,
                    ConnectionPhase::Send,
                );
                self.enqueue(DiskJob::Read(job), Continuation::Stream)?;
            }
            Phase::Response(response) => {
                if !events.contains(PollFlags::OUT) {
                    return Ok(ConnectionAction::KeepOpen);
                }
                if response.output.sent_bytes == response.output.used_bytes {
                    return Ok(ConnectionAction::Close);
                }
                return send(&request.socket, buffer, &mut response.output);
            }
            Phase::Pending { .. } => {}
        }
        Ok(ConnectionAction::KeepOpen)
    }
}

fn pressure(error: OperationError) -> bool {
    matches!(
        error,
        OperationError::OperationsFull | OperationError::BuffersFull
    )
}
