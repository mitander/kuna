//! Block an inspection response in the kernel and check that the operator slot still expires
//! at the original deadline.

use std::{
    fs,
    io::{Read as _, Write as _},
    net::{Ipv4Addr, TcpListener, TcpStream},
    os::unix::{fs::PermissionsExt as _, net::UnixStream},
    path::PathBuf,
    sync::{
        Arc,
        atomic::{AtomicU64, Ordering},
    },
    time::{Duration, Instant},
};

use kuna_core::Config;
use kuna_engine::{Engine, Limits};

use super::*;
use crate::{executor::DiskExecutor, files::Files};

static SEQUENCE: AtomicU64 = AtomicU64::new(0);

struct Directory(PathBuf);
impl Drop for Directory {
    fn drop(&mut self) {
        fs::remove_dir_all(&self.0).unwrap();
    }
}

#[test]
#[ignore = "real Unix socket backpressure and owner polling: cargo xtask native"]
fn native_operator_retires_physically_blocked_output_at_its_absolute_deadline() {
    let directory = Directory(std::env::temp_dir().join(format!(
        "kuna-output-{}-{}",
        std::process::id(),
        SEQUENCE.fetch_add(1, Ordering::Relaxed)
    )));
    fs::create_dir(&directory.0).unwrap();
    fs::set_permissions(&directory.0, fs::Permissions::from_mode(0o700)).unwrap();
    let storage = Arc::new(Files::open(&directory.0).unwrap());
    let engine = Engine::new(Config::standard(1024), Limits::default()).unwrap();
    let executor = DiskExecutor::controlled(Arc::clone(&storage));
    let mut server = Server::new(engine, storage, executor);
    let mut connections = std::array::from_fn(|_| Connection::new());
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
    listener.set_nonblocking(true).unwrap();
    let address = listener.local_addr().unwrap();
    let listener = Listener::Tcp(listener);
    let mut operator = Operator::bind(&directory.0.join("operator.sock")).unwrap();
    let (producer, mut consumer) = UnixStream::pair().unwrap();
    producer.set_nonblocking(true).unwrap();
    consumer.set_nonblocking(true).unwrap();
    rustix::net::sockopt::set_socket_send_buffer_size(&producer, 4096).unwrap();

    // Construct a maximum bounded response at its actual owner. This test controls only transport
    // setup, not metadata or the scheduler. Literal body size is independent of capture encoding.
    let owner_deadline_ms = server.now_ms() + 1000;
    let mut request = OperatorRequest::new(producer, owner_deadline_ms);
    request
        .respond(
            &mut operator.connections[0].buffer,
            response::inspection(&[b'x'; 16384]),
        )
        .unwrap();
    let OperatorPhase::Response(output) = &request.phase else {
        panic!("response phase")
    };
    let total_bytes = output.used_bytes;
    operator.connections[0].request = Some(request);
    server.operator = Some(operator);

    let core_before = server.engine.inspect(0);
    let operations_before = server.engine.operations();
    let poll_started_at = Instant::now();
    loop {
        server.poll_turn(&listener, &mut connections).unwrap();
        let operator = server.operator.as_ref().unwrap();
        let request = operator.connections[0]
            .request
            .as_ref()
            .expect("output must not expire before observing backpressure");
        let OperatorPhase::Response(output) = &request.phase else {
            panic!("response phase")
        };
        let mut fd = [PollFd::new(&request.socket, PollFlags::OUT)];
        poll(&mut fd, Some(&Timespec { tv_sec: 0, tv_nsec: 0 })).unwrap();
        if !fd[0].revents().contains(PollFlags::OUT) {
            assert!(output.sent_bytes > 0);
            assert!(
                output.sent_bytes < total_bytes,
                "must independently observe unsent output"
            );
            break;
        }
        assert!(poll_started_at.elapsed() < Duration::from_millis(500));
    }

    // Kernel output really is blocked, yet the production poll loop still services a data peer.
    let mut data = TcpStream::connect(address).unwrap();
    data.write_all(
        b"PROPFIND / HTTP/1.1\r\nHost: localhost\r\nDepth: 0\r\nContent-Length: 0\r\n\r\n",
    )
    .unwrap();
    data.set_nonblocking(true).unwrap();
    let mut data_bytes = Vec::new();
    loop {
        server.poll_turn(&listener, &mut connections).unwrap();
        let mut buffer = [0; 4096];
        match data.read(&mut buffer) {
            Ok(0) => break,
            Ok(count) => data_bytes.extend_from_slice(&buffer[..count]),
            Err(error) if error.kind() == io::ErrorKind::WouldBlock => {}
            Err(error) => panic!("data response failed: {error}"),
        }
        assert!(poll_started_at.elapsed() < Duration::from_secs(1));
    }
    assert!(data_bytes.starts_with(b"HTTP/1.1 207 "));

    while server.operator.as_ref().unwrap().connections[0]
        .request
        .is_some()
    {
        assert!(poll_started_at.elapsed() < Duration::from_secs(2));
        server.poll_turn(&listener, &mut connections).unwrap();
    }
    let mut received = Vec::new();
    consumer.read_to_end(&mut received).unwrap();
    assert!(received.starts_with(b"HTTP/1.1 200 "));
    assert!(
        received.len() < total_bytes,
        "expiry must drop the independently observed unsent suffix"
    );
    assert_eq!(server.engine.inspect(0), core_before);
    assert_eq!(server.engine.operations(), operations_before);
}
