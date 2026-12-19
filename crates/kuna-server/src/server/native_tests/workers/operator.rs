//! Operator progress through the production poll loop, independently of data slots and credits.

mod protected;

use std::os::unix::{fs::PermissionsExt as _, net::UnixStream};

use super::*;

/// Binds the fixture's operator listener inside its private store directory.
pub(super) fn enable(poller: &mut PollFixture) -> PathBuf {
    fs::set_permissions(
        &poller.fixture.directory.0,
        fs::Permissions::from_mode(0o700),
    )
    .unwrap();
    let path = poller.fixture.directory.0.join("operator.sock");
    poller.fixture.server.operator = Some(crate::server::operator::Operator::bind(&path).unwrap());
    path
}

fn request(path: &std::path::Path, target: &str) -> UnixStream {
    let mut peer = UnixStream::connect(path).unwrap();
    write!(peer, "GET {target} HTTP/1.1\r\nHost: localhost\r\n\r\n").unwrap();
    peer.set_nonblocking(true).unwrap();
    peer
}

fn response(poller: &mut PollFixture, mut peer: UnixStream) -> Vec<u8> {
    let mut bytes = Vec::new();
    let started = Instant::now();
    poller.until(|_| {
        loop {
            let mut buffer = [0; 32768];
            match peer.read(&mut buffer) {
                Ok(0) => return true,
                Ok(count) => bytes.extend_from_slice(&buffer[..count]),
                Err(error) if error.kind() == io::ErrorKind::WouldBlock => return false,
                Err(error) => panic!("operator response failed: {error}"),
            }
        }
    });
    assert!(
        started.elapsed() < Duration::from_secs(1),
        "operator exceeded native observation bound"
    );
    bytes
}

/// Drives the real poll loop until a successful inspection response reaches the peer.
pub(super) fn capture(poller: &mut PollFixture, path: &std::path::Path) -> serde_json::Value {
    let bytes = response(poller, request(path, "/_inspect"));
    assert!(bytes.starts_with(b"HTTP/1.1 200 "));
    let head_bytes = protocol::complete_head_bytes(&bytes).unwrap();
    serde_json::from_slice(&bytes[head_bytes..]).unwrap()
}

#[test]
#[ignore = "real Unix socket operator routing: cargo xtask native"]
fn native_operator_releases_the_slot_on_the_last_write() {
    let mut poller = PollFixture::new(Controls::default());
    poller.fixture.server.fixed_now_ms = Some(0);
    let path = enable(&mut poller);
    let mut peer = request(&path, "/missing");
    let expected = b"HTTP/1.1 404 Result\r\nContent-Length: 10\r\nContent-Type: text/plain\r\nConnection: close\r\n\r\nnot found\n";
    let mut received = Vec::new();
    poller.until(|_| match peer.read_to_end(&mut received) {
        Ok(_) => true,
        Err(error) if error.kind() == io::ErrorKind::WouldBlock => received.len() >= expected.len(),
        Err(error) => panic!("operator response failed: {error}"),
    });

    // Don't drive another operator turn to get EOF.
    assert_eq!(received, expected);
    let operator = poller.fixture.server.operator.as_ref().unwrap();
    assert_eq!(operator.view().connections_used, 0);
    assert_eq!(peer.read(&mut [0]).unwrap(), 0);
}

#[test]
#[ignore = "real Unix socket operator routing: cargo xtask native"]
fn native_operator_complete_head_selects_page_or_first_rejection() {
    let mut poller = PollFixture::new(Controls::default());
    let path = enable(&mut poller);
    let bytes = response(&mut poller, request(&path, "/_inspect?slot=2"));
    assert!(bytes.starts_with(b"HTTP/1.1 200 "));
    let head_bytes = protocol::complete_head_bytes(&bytes).unwrap();
    let page: serde_json::Value = serde_json::from_slice(&bytes[head_bytes..]).unwrap();
    assert_eq!(page["core"]["entries"][0]["slot"], 2);

    for (input, status, body) in [
        (
            "POST / HTTP/1.1\r\nContent-Length: bad\r\n\r\nx",
            400,
            "invalid request\n",
        ),
        (
            "POST / HTTP/1.1\r\nContent-Length: 1\r\n\r\nx",
            404,
            "not found\n",
        ),
        ("GET /_inspect?slot=no HTTP/1.1\r\n\r\n", 404, "not found\n"),
        ("POST /_inspect HTTP/1.1\r\n\r\nx", 405, ""),
        (
            "GET /_inspect HTTP/1.1\r\nContent-Length: 1\r\n\r\nx",
            405,
            "",
        ),
        (
            "GET /_inspect HTTP/1.1\r\nContent-Length: 0\r\n\r\nx",
            400,
            "",
        ),
    ] {
        let mut peer = UnixStream::connect(&path).unwrap();
        peer.write_all(input.as_bytes()).unwrap();
        peer.set_nonblocking(true).unwrap();
        let bytes = response(&mut poller, peer);
        assert!(
            bytes.starts_with(format!("HTTP/1.1 {status} ").as_bytes()),
            "{input:?}"
        );
        let head_bytes = protocol::complete_head_bytes(&bytes).unwrap();
        assert_eq!(&bytes[head_bytes..], body.as_bytes(), "{input:?}");
    }
}

#[test]
#[ignore = "real fragmented operator input and applied upload progress: cargo xtask native"]
fn native_operator_partial_inspection_captures_current_data_at_header_completion() {
    let mut poller = PollFixture::new(Controls::default());
    let path = enable(&mut poller);
    let mut peer = UnixStream::connect(&path).unwrap();
    peer.write_all(b"GET /_inspect HTTP/1.1\r\n").unwrap();
    peer.set_nonblocking(true).unwrap();
    poller.until(|p| {
        p.fixture
            .server
            .operator
            .as_ref()
            .unwrap()
            .view()
            .connections_used
            == 1
    });

    let upload = poller.request("PUT", b'a', 7, b"new");
    poller.until(|p| {
        matches!(
            p.connections[0].request.as_ref().map(|request| &request.phase),
            Some(Phase::Upload(upload)) if upload.progress.written_bytes == 3
        )
    });
    let deadline_ms = poller.connections[0].request.as_ref().unwrap().deadline_ms;
    let core_before = poller.fixture.server.engine.inspect(0);
    let operations_before = poller.fixture.server.engine.operations();
    assert_eq!(
        peer.read(&mut [0]).unwrap_err().kind(),
        io::ErrorKind::WouldBlock
    );

    peer.write_all(b"\r\n").unwrap();
    let bytes = response(&mut poller, peer);
    assert!(bytes.starts_with(b"HTTP/1.1 200 "));
    let head_bytes = protocol::complete_head_bytes(&bytes).unwrap();
    let view: serde_json::Value = serde_json::from_slice(&bytes[head_bytes..]).unwrap();
    let mut expected_connections = vec![serde_json::Value::Null; 16];
    expected_connections[0] = serde_json::json!({
        "slot": 0,
        "phase": "upload",
        "upload": {"slot": 0, "generation": 1},
        "reader": null,
        "transferred_bytes": 3,
        "deadline_ms": deadline_ms,
    });
    assert_eq!(view["connections"], serde_json::json!(expected_connections));
    assert_eq!(view["core"]["reserved_bytes"], 55);
    assert_eq!(view["engine"]["available"], 8);
    assert_eq!(
        view["operator"],
        serde_json::json!({
            "connections_max": 2,
            "connections_used": 1,
            "request_lifetime_ms": 1000,
            "rejected_count": 0,
        })
    );
    assert_eq!(poller.fixture.server.engine.inspect(0), core_before);
    assert_eq!(poller.fixture.server.engine.operations(), operations_before);

    drop(upload);
    poller.until(|p| p.settled(0).is_ok());
    let view = capture(&mut poller, &path);
    assert_eq!(
        view["connections"],
        serde_json::json!(vec![serde_json::Value::Null; 16])
    );
    assert_eq!(view["readiness"], "ready");
    assert_eq!(view["core"]["reserved_bytes"], 0);
    assert_eq!(view["core"]["stored_bytes"], 0);
}

#[test]
#[ignore = "real saturated data admission and operator sockets: cargo xtask native"]
fn native_operator_survives_all_data_slots_and_preserves_state_then_data_reuses() {
    let mut poller = PollFixture::new(Controls::default());
    let path = enable(&mut poller);
    let baseline = capture(&mut poller, &path);
    assert_eq!(baseline["readiness"], "ready");
    let mut holders = Vec::new();
    for _ in 0..16 {
        let mut peer = TcpStream::connect(poller.address).unwrap();
        peer.write_all(b"GET /").unwrap();
        holders.push(peer);
    }
    poller.until(|p| p.connections.iter().all(|c| c.request.is_some()));
    let core_before = poller.fixture.server.engine.inspect(0);
    let operations_before = poller.fixture.server.engine.operations();
    let view = capture(&mut poller, &path);
    assert_eq!(view["readiness"], "saturated");
    assert_eq!(view["data_admission_open"], true);
    assert_eq!(view["engine"]["available"], 8);
    assert_eq!(
        view["connections"]
            .as_array()
            .unwrap()
            .iter()
            .filter(|v| !v.is_null())
            .count(),
        16
    );
    assert_eq!(view["operator"]["connections_max"], 2);
    assert_eq!(poller.fixture.server.engine.inspect(0), core_before);
    assert_eq!(poller.fixture.server.engine.operations(), operations_before);

    // Only the owned lock and socket exist. Inspection cannot create cache files.
    assert_eq!(
        fs::read_dir(&poller.fixture.directory.0).unwrap().count(),
        2
    );

    drop(holders);
    poller.until(|p| p.connections.iter().all(|c| c.request.is_none()));
    let put = poller.request("PUT", b'a', 7, b"healthy");
    assert!(poller.response(put).starts_with(b"HTTP/1.1 201 "));
    let get = poller.request("GET", b'a', 0, b"");
    assert!(poller.response(get).ends_with(b"\r\n\r\nhealthy"));
    poller.until(|p| p.settled(55).is_ok());
    assert_eq!(
        &fs::read(poller.fixture.directory.0.join("a".repeat(64))).unwrap()[48..],
        b"healthy"
    );
}

#[test]
#[ignore = "real exhausted credits, held results and operator admission: cargo xtask native"]
fn native_operator_survives_queued_and_physically_completed_work_at_zero_credits() {
    let mut fixture = Fixture::new(4096);
    fixture.server.engine = Engine::new(
        Config {
            entries_max: 32,
            uploads_max: 16,
            readers_max: 16,
            disk_bytes_max: 4096,
        },
        Limits::default(),
    )
    .unwrap();
    let before = Arc::new(Gate::default());
    let after = Arc::new(Gate::default());
    let before_worker = Arc::clone(&before);
    let after_worker = Arc::clone(&after);
    let completed = Arc::new(AtomicUsize::new(0));
    let worker_completed = Arc::clone(&completed);
    let mut poller = PollFixture::start(
        fixture,
        Controls {
            before_dequeue: Some(Arc::new(move || before_worker.hold())),
            after_execute: Some(Arc::new(move |_| {
                worker_completed.fetch_add(1, Ordering::Release);
                after_worker.hold();
            })),
            ..Controls::default()
        },
    );
    let _release_before = Release(Arc::clone(&before));
    let _release_after = Release(Arc::clone(&after));
    let path = enable(&mut poller);
    let mut holders = Vec::new();
    for key in b'a'..=b'f' {
        holders.push(poller.request("PUT", key, 2, b"x"));
    }
    for key in b'0'..=b'1' {
        holders.push(poller.request("PUT", key, 2, b"x"));
    }
    poller.until(|p| p.fixture.server.engine.operations().available == 0);
    for _ in 0..8 {
        let mut peer = TcpStream::connect(poller.address).unwrap();
        peer.write_all(b"GET /").unwrap();
        holders.push(peer);
    }
    poller.until(|p| p.connections.iter().all(|c| c.request.is_some()));
    let view = capture(&mut poller, &path);
    assert_eq!(view["readiness"], "saturated");
    assert_eq!(view["engine"]["available"], 0);
    assert_eq!(view["engine"]["queued"], 8);
    assert_eq!(view["core"]["reserved_bytes"], 400);
    assert_eq!(
        fs::read_dir(&poller.fixture.directory.0).unwrap().count(),
        2
    );

    before.release();
    poller.until(|_| completed.load(Ordering::Acquire) == 4);
    let core_before = poller.fixture.server.engine.inspect(0);
    let view = capture(&mut poller, &path);

    // Physical setup has finished on four workers, but no result has returned to the owner.
    assert_eq!(view["engine"]["available"], 0);
    assert_eq!(view["engine"]["executing"], 4);
    assert_eq!(view["core"]["reserved_bytes"], 400);
    assert_eq!(poller.fixture.server.engine.inspect(0), core_before);
    assert_eq!(
        fs::read_dir(&poller.fixture.directory.0).unwrap().count(),
        6
    );
    drop(holders);
    after.release();
    poller.until(|p| p.settled(0).is_ok());
    assert_eq!(capture(&mut poller, &path)["readiness"], "ready");
    let put = poller.request("PUT", b'a', 7, b"healthy");
    assert!(poller.response(put).starts_with(b"HTTP/1.1 201 "));
    let get = poller.request("GET", b'a', 0, b"");
    assert!(poller.response(get).ends_with(b"\r\n\r\nhealthy"));
    poller.until(|p| p.settled(55).is_ok());
}

#[test]
#[ignore = "real trickled headers and absolute operator deadline: cargo xtask native"]
fn native_operator_trickled_headers_do_not_renew_the_acceptance_deadline() {
    let mut poller = PollFixture::new(Controls::default());
    let path = enable(&mut poller);
    let mut peer = UnixStream::connect(&path).unwrap();
    peer.write_all(b"GET /").unwrap();
    peer.set_nonblocking(true).unwrap();
    poller.until(|p| {
        p.fixture
            .server
            .operator
            .as_ref()
            .unwrap()
            .view()
            .connections_used
            == 1
    });
    let before = poller.fixture.server.engine.inspect(0);
    let started = Instant::now();
    let mut trickled_bytes = 0;
    loop {
        poller.turn();
        if poller
            .fixture
            .server
            .operator
            .as_ref()
            .unwrap()
            .view()
            .connections_used
            == 0
        {
            break;
        }
        peer.write_all(b"x").unwrap();
        trickled_bytes += 1;
        poller.turn();
        assert!(
            started.elapsed() < Duration::from_secs(2),
            "trickle renewed the lifetime"
        );
    }
    assert!(
        trickled_bytes >= 5,
        "must observe continued input across idle poll turns"
    );
    assert!(started.elapsed() < Duration::from_secs(2));
    assert_eq!(peer.read(&mut [0]).unwrap(), 0);
    assert_eq!(poller.fixture.server.engine.inspect(0), before);
    assert_eq!(capture(&mut poller, &path)["readiness"], "ready");
}

#[test]
#[ignore = "real read-only operator routing and deadline: cargo xtask native"]
fn native_operator_refuses_data_routes_and_retires_stalled_peers_without_blocking_data() {
    let mut poller = PollFixture::new(Controls::default());
    let path = enable(&mut poller);
    let core_before = poller.fixture.server.engine.inspect(0);
    for target in [
        "/",
        "/rust-ci/v1/a/a/a/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "/_ready",
    ] {
        assert!(response(&mut poller, request(&path, target)).starts_with(b"HTTP/1.1 404 "));
    }

    let mut slow = UnixStream::connect(&path).unwrap();
    slow.write_all(b"GET /").unwrap();
    slow.set_nonblocking(true).unwrap();
    poller.until(|p| {
        p.fixture
            .server
            .operator
            .as_ref()
            .unwrap()
            .view()
            .connections_used
            == 1
    });
    assert_eq!(capture(&mut poller, &path)["readiness"], "ready");
    let mut unread = request(&path, "/_inspect");
    poller.until(|p| {
        p.fixture
            .server
            .operator
            .as_ref()
            .unwrap()
            .view()
            .connections_used
            == 2
    });
    let mut overflow = request(&path, "/_inspect");
    poller.until(|p| {
        p.fixture
            .server
            .operator
            .as_ref()
            .unwrap()
            .view()
            .rejected_count
            == 1
    });
    match overflow.read(&mut [0]) {
        Ok(0) => {}
        Err(error) => assert_eq!(error.kind(), io::ErrorKind::ConnectionReset),
        other => panic!("overflow peer was not closed: {other:?}"),
    }
    assert_eq!(poller.fixture.server.engine.inspect(0), core_before);

    let put = poller.request("PUT", b'a', 7, b"healthy");
    assert!(poller.response(put).starts_with(b"HTTP/1.1 201 "));

    // No new traffic is needed to expire the stalled operator's absolute deadline.
    poller.until(|p| {
        p.fixture
            .server
            .operator
            .as_ref()
            .unwrap()
            .view()
            .connections_used
            == 0
    });
    assert_eq!(slow.read(&mut [0]).unwrap(), 0);

    let mut output = Vec::new();
    unread.read_to_end(&mut output).unwrap();
    assert!(output.starts_with(b"HTTP/1.1 200 "));

    // The full response is bounded by the capture size plus 1 KiB for HTTP framing.
    assert!(output.len() <= CAPTURE_BYTES_MAX + 1024);
    poller.until(|p| p.settled(55).is_ok());
}
