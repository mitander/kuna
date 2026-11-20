//! Independently bounded, read-only operator admission on the same metadata owner.
//!
//! Each turn accepts at most one peer and performs one socket operation per occupied slot. No file
//! resources or Engine credits enter this lane. Deadlines expire even when consumers never read.

use std::io;

use rustix::event::{PollFd, PollFlags, Timespec, poll};

use super::{
    Connection, ConnectionAction, Error, Output, Server, fatal_invariant, receive, response, send,
    transport::{Listener, Socket},
};
use crate::{
    configuration,
    inspection::{CAPTURE_BYTES_MAX, CONNECTION_COUNT, OperatorView},
    protocol::{self, HEADER_BYTES_MAX, Method, Route},
};

#[cfg(test)]
mod native_tests;

const CONNECTIONS_MAX: usize = 2;
const LIFETIME_MS: u64 = 1_000;

// Allow room for the HTTP head in addition to a full inspection capture.
const OUTPUT_BYTES: usize = CAPTURE_BYTES_MAX + 1024;

/// Fixed operator buffers and transport state, with no data-request resource owners.
struct OperatorConnection {
    request: Option<OperatorRequest>,
    request_prefix: Box<[u8]>,
    buffer: Box<[u8]>,
}

struct OperatorRequest {
    socket: Socket,
    deadline_ms: u64,
    phase: OperatorPhase,
}

/// Operator requests cannot enter upload, pinned-read or pending-job phases.
enum OperatorPhase {
    Headers { used_bytes: usize },
    Response(Output),
}

impl OperatorRequest {
    fn new(socket: impl Into<Socket>, deadline_ms: u64) -> Self {
        Self {
            socket: socket.into(),
            deadline_ms,
            phase: OperatorPhase::Headers { used_bytes: 0 },
        }
    }

    /// Begins output only after successful encoding. On failure, discard partial buffer bytes.
    fn respond(&mut self, buffer: &mut [u8], message: response::Message<'_>) -> Result<(), Error> {
        let used_bytes = message.encode(buffer)?;
        self.phase = OperatorPhase::Response(Output { used_bytes, sent_bytes: 0 });
        Ok(())
    }
}

/// Dedicated listener and fixed peer slots, independent of data admission and disk credits.
pub(super) struct Operator {
    listener: Listener,
    connections: [OperatorConnection; CONNECTIONS_MAX],
    rejected_count: u64,
}

impl Server {
    /// Services one operator turn, capturing data connections only for an accepted inspection.
    /// An absent listener is a no-op. The caller decides whether to keep it after a turn error.
    pub(super) fn service_operator(
        &mut self,
        connections: &[Connection; CONNECTION_COUNT],
    ) -> Result<(), Error> {
        let Some(mut operator) = self.operator.take() else {
            return Ok(());
        };
        let result = operator.turn(self, connections);
        self.operator = Some(operator);
        result
    }
}

impl Operator {
    /// Binds a trusted-proxy Unix endpoint with the same directory/group checks as the data socket.
    /// Allocates two fixed input/output pairs once. Existing paths are never replaced.
    pub(super) fn bind(path: &std::path::Path) -> io::Result<Self> {
        Ok(Self {
            listener: Listener::bind(&configuration::Endpoint::Unix(path.to_owned()))?,
            connections: std::array::from_fn(|_| OperatorConnection {
                request: None,
                request_prefix: vec![0; HEADER_BYTES_MAX].into_boxed_slice(),
                buffer: vec![0; OUTPUT_BYTES].into_boxed_slice(),
            }),
            rejected_count: 0,
        })
    }

    /// Includes all operator descriptors in the serving poll without adding another scheduler.
    pub(super) fn poll_fds(&self) -> [PollFd<'_>; CONNECTIONS_MAX + 1] {
        std::array::from_fn(|index| {
            if index == 0 {
                return PollFd::new(&self.listener, PollFlags::IN);
            }
            match &self.connections[index - 1].request {
                None => PollFd::new(&self.listener, PollFlags::empty()),
                Some(request) => PollFd::new(
                    &request.socket,
                    if matches!(request.phase, OperatorPhase::Response(_)) {
                        PollFlags::OUT
                    } else {
                        PollFlags::IN
                    },
                ),
            }
        })
    }

    /// Reports operator occupancy and rejection counts without advancing either listener.
    pub(super) fn view(&self) -> OperatorView {
        OperatorView {
            connections_max: CONNECTIONS_MAX,
            connections_used: self
                .connections
                .iter()
                .filter(|c| c.request.is_some())
                .count(),
            request_lifetime_ms: LIFETIME_MS,
            rejected_count: self.rejected_count,
        }
    }

    /// Services a bounded quantum against immutable applied metadata. Ordinary peer failures close
    /// only that slot, without logging or touching authoritative state. Listener failure propagates.
    fn turn(
        &mut self,
        server: &Server,
        connections: &[Connection; CONNECTION_COUNT],
    ) -> Result<(), Error> {
        let now_ms = server.now_ms();
        for connection in &mut self.connections {
            if connection
                .request
                .as_ref()
                .is_some_and(|r| now_ms >= r.deadline_ms)
            {
                connection.request = None;
            }
        }

        // Operator descriptors wake the serving poll, but this turn samples readiness after
        // expiry. During drain there is no serving poll.
        let mut fds = self.poll_fds();
        match poll(&mut fds, Some(&Timespec { tv_sec: 0, tv_nsec: 0 })) {
            Ok(_) => {}
            Err(rustix::io::Errno::INTR) => return Ok(()),
            Err(_) => return Err(Error::Io),
        }
        let accept = fds[0].revents().contains(PollFlags::IN);
        let events: [PollFlags; CONNECTIONS_MAX] =
            std::array::from_fn(|index| fds[index + 1].revents());

        if accept {
            match self.listener.accept() {
                Ok(socket) => {
                    if let Some(connection) =
                        self.connections.iter_mut().find(|c| c.request.is_none())
                    {
                        connection.request = Some(OperatorRequest::new(
                            socket,
                            now_ms.saturating_add(LIFETIME_MS),
                        ));
                    } else {
                        self.rejected_count = self.rejected_count.saturating_add(1);
                    }
                }
                Err(error)
                    if matches!(
                        error.kind(),
                        io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted
                    ) => {}
                Err(_) => return Err(Error::Io),
            }
        }

        let operator = self.view();
        for (connection, events) in self.connections.iter_mut().zip(events) {
            if connection.request.is_none() {
                continue;
            }
            let action = Self::step(server, connection, events, connections, operator);
            if matches!(action, Err(Error::State | Error::Core(_))) {
                fatal_invariant();
            }
            if !matches!(action, Ok(ConnectionAction::KeepOpen))
                || events.intersects(PollFlags::ERR | PollFlags::NVAL | PollFlags::HUP)
            {
                // This lane cannot acquire resource-bearing phases.
                connection.request = None;
            }
        }
        Ok(())
    }

    fn step(
        server: &Server,
        connection: &mut OperatorConnection,
        events: PollFlags,
        connections: &[Connection; CONNECTION_COUNT],
        operator: OperatorView,
    ) -> Result<ConnectionAction, Error> {
        let request = connection.request.as_mut().ok_or(Error::State)?;
        match &mut request.phase {
            OperatorPhase::Headers { used_bytes } if events.contains(PollFlags::IN) => {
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
                    let inspection = match protocol::parse(&received[..head_bytes]) {
                        Err(_) => Err(response::INVALID_REQUEST),
                        Ok(head) => match protocol::route(head.target) {
                            Ok(Route::Inspection(slot)) => {
                                if head.method != Method::Get
                                    || head.content_length.unwrap_or(0) != 0
                                {
                                    Err(response::METHOD_NOT_ALLOWED)
                                } else if received.len() != head_bytes {
                                    Err(response::INVALID_BODY)
                                } else {
                                    Ok(slot)
                                }
                            }
                            _ => Err(response::NOT_FOUND),
                        },
                    };

                    match inspection {
                        Ok(slot) => {
                            let views = std::array::from_fn(|slot| {
                                server.connection_view(slot, &connections[slot])
                            });
                            let mut capture = [0; CAPTURE_BYTES_MAX];
                            let body = server.encode_inspection(
                                &mut capture,
                                slot,
                                &views,
                                Some(operator),
                            )?;
                            request.respond(&mut connection.buffer, response::inspection(body))?;
                        }
                        Err(message) => request.respond(&mut connection.buffer, message)?,
                    }
                } else if *used_bytes == HEADER_BYTES_MAX {
                    request.respond(&mut connection.buffer, response::HEAD_TOO_LARGE)?;
                }
            }
            OperatorPhase::Response(output) if events.contains(PollFlags::OUT) => {
                if output.sent_bytes == output.used_bytes {
                    return Ok(ConnectionAction::Close);
                }
                return send(&request.socket, &connection.buffer, output);
            }
            OperatorPhase::Headers { .. } | OperatorPhase::Response(_) => {}
        }
        Ok(ConnectionAction::KeepOpen)
    }
}
