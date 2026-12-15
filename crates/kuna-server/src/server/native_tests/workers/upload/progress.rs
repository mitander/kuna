//! A quiet PUT must resume on its own socket or worker, without another request driving it.

use std::sync::mpsc;

use super::*;

const BODIES: [&[u8]; 4] = [b"abcdefgh", b"bravo", b"charlie", b"delta"];

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum Schedule {
    SuffixFirst,
    CompletionFirst,
    NoWakeHint,
    OmitReadInterest,
}

fn unix_put(connection: &mut Connection, key: char, declared: usize) -> UnixStream {
    let (request, mut peer) = unix_request();
    connection.request = Some(request);
    let name = key.to_string().repeat(64);
    write!(peer, "PUT /rust-ci/v1/{key}/{key}/{key}/{name} HTTP/1.1\r\nHost: localhost\r\nContent-Length: {declared}\r\n\r\n").unwrap();
    peer
}

#[test]
#[ignore = "real Unix socket and held private write: cargo xtask native"]
fn native_stalled_write_reads_one_bounded_suffix_then_restores_backpressure() {
    let target = OperationTarget::default();
    let gate = Arc::new(Gate::default());
    let mut poller = PollFixture::start(
        Fixture::new(512 * 1024),
        Controls {
            after_started: Some(target.hold(&gate)),
            ..Controls::default()
        },
    );
    let _release = Release(Arc::clone(&gate));
    let mut body = b"abcd".to_vec();
    body.extend((0_u8..251).cycle().take(256 * 1024));
    body.extend_from_slice(b"tail");
    let mut peer = unix_put(&mut poller.connections[0], 'a', body.len());
    peer.write_all(b"abc").unwrap();
    let private = wait_for_upload_prefix(&mut poller, b"abc");
    let upload = upload_progress(&poller.connections[0]).unwrap();
    target.select_write(&mut poller, upload.id, 3);
    peer.write_all(b"d").unwrap();
    poller.until(|_| gate.entered());

    poller.fixture.server.started -= Duration::from_millis(1500);
    fill_window(&mut poller, 0, &mut peer, &body[4..4 + 256 * 1024]);
    peer.write_all(b"tail").unwrap();
    let idle = assert_backpressure(&mut poller, 0, b't');
    assert!(idle.timeout.tv_nsec > 0, "{idle:?}");

    let server = &poller.fixture.server;
    let connection = &poller.connections[0];
    assert_eq!(connection.request.as_ref().unwrap().suffix, 0..256 * 1024);
    assert_eq!(
        server
            .connection_view(0, connection)
            .unwrap()
            .transferred_bytes,
        3
    );
    assert_eq!(&fs::read(private).unwrap()[48..], b"abc");
    let ops = server.engine.operations();
    assert_eq!((ops.available, ops.buffers_available), (7, 7));

    gate.release();
    poller.until(|p| p.connections[0].request.is_none());
    assert_created(&mut peer);
    let get = poller.request("GET", b'a', 0, b"");
    let reply = poller.response(get);
    assert!(reply.starts_with(b"HTTP/1.1 200 "));
    assert!(reply.ends_with(&body));
    poller.until(|p| p.settled(body.len() as u64 + 48).is_ok());
}

fn four_uploads(controls: Controls) -> (PollFixture, [UnixStream; 4]) {
    let mut fixture = Fixture::new(4096);
    fixture.server.engine = Engine::new(
        Config {
            uploads_max: 4,
            ..fixture.server.engine.config()
        },
        Limits::default(),
    )
    .unwrap();
    let mut poller = PollFixture::start(fixture, controls);
    let peers = std::array::from_fn(|i| {
        unix_put(
            &mut poller.connections[i],
            char::from(b"abcd"[i]),
            BODIES[i].len(),
        )
    });
    (poller, peers)
}

fn upload_progress(connection: &Connection) -> Option<UploadProgress> {
    match &connection.request.as_ref()?.phase {
        Phase::Upload(upload) => Some(upload.progress),
        _ => None,
    }
}

fn waiting_for_suffix(poller: &PollFixture) -> bool {
    upload_progress(&poller.connections[0]).is_some_and(|upload| upload.written_bytes == 4)
}

fn assert_release_poll(sample: PollSample, suppress_wake: bool) {
    assert!(
        sample.requested.is_empty() && sample.events.is_empty(),
        "{sample:?}"
    );
    assert!(sample.timeout.tv_nsec > 0);
    if sample.ready != 0 {
        assert_eq!(sample.ready, 1, "unexpected wake: {sample:?}");
        assert!(
            !suppress_wake && sample.wake.contains(PollFlags::IN),
            "unexpected wake: {sample:?}"
        );
    }
}

/// Runs ordinary poll turns independently of the client. A real idle poll with the suffix known
/// readable before the turn is a lost opportunity, not a duration-based latency assertion.
fn finish_tail(
    poller: &mut PollFixture,
    mut applied: Option<mpsc::SyncSender<()>>,
    suppress_wake: bool,
) -> Option<PollSample> {
    let deadline = Instant::now() + WAIT;
    let mut saw_readable = false;
    while let Some(request) = &poller.connections[0].request {
        let suffix_ready =
            waiting_for_suffix(poller) && matches!(request.socket.peek(&mut [0]), Ok(1));
        let probe = poller.fixture.server.poll_probe.as_ref().unwrap();
        let releasing = probe.before_first_wait.is_some();
        assert!(
            Instant::now() < deadline,
            "PUT did not retire: {:?}",
            probe.last
        );

        poller.turn();
        let awaiting_suffix = waiting_for_suffix(poller);
        if awaiting_suffix && let Some(sender) = applied.take() {
            sender.send(()).unwrap();
        }
        let Some(sample) = poller.fixture.server.poll_probe.as_ref().unwrap().last else {
            assert!(
                !releasing,
                "interrupted release poll: wake source not observed"
            );
            continue;
        };
        if releasing {
            assert_release_poll(sample, suppress_wake);
        }
        saw_readable |= sample.events.contains(PollFlags::IN);
        if suffix_ready && sample.ready == 0 && sample.timeout.tv_nsec > 0 && awaiting_suffix {
            return Some(sample);
        }
    }
    assert!(saw_readable, "no socket readiness for the final body bytes");
    None
}

fn exercise(schedule: Schedule) {
    let gate = Arc::new(Gate::default());
    let held = Arc::clone(&gate);
    let target = OperationTarget::default();
    let (worker, held_operation) = mpsc::sync_channel(1);
    let suppress_wake = schedule == Schedule::NoWakeHint;
    let (mut poller, mut peers) = four_uploads(Controls {
        after_execute: Some(target.on_match(move |operation| {
            worker.send(operation).unwrap();
            held.hold();
        })),
        suppress_wake,
        ..Controls::default()
    });
    let _release = Release(Arc::clone(&gate));

    peers[0].write_all(b"abc").unwrap();
    poller.until(|p| {
        p.connections.iter().zip([3, 0, 0, 0]).all(|(c, count)| {
            upload_progress(c).is_some_and(|upload| upload.written_bytes == count)
        })
    });
    let upload = upload_progress(&poller.connections[0]).unwrap();
    let private = poller.fixture.private_path(upload.entry);

    // This history needs a pending write younger than the read-ahead delay. Keep elapsed
    // server time at zero through the gate's real-time wait, even if the peers retire slowly.
    poller.fixture.server.started = Instant::now() + WAIT;
    target.select_write(&mut poller, upload.id, 3);
    peers[0].write_all(b"d").unwrap();
    poller.until(|_| gate.entered());
    assert_eq!(
        poller.connections[0]
            .request
            .as_ref()
            .unwrap()
            .pending_operation(),
        Some(held_operation.recv_timeout(WAIT).unwrap())
    );
    for (peer, body) in peers[1..].iter_mut().zip(&BODIES[1..]) {
        peer.write_all(body).unwrap();
    }
    poller.until(|p| p.connections[1..].iter().all(|c| c.request.is_none()));
    for peer in &mut peers[1..] {
        assert_created(peer);
    }
    let visible = poller.fixture.directory.0.join("a".repeat(64));
    let assert_prefix_is_private = || {
        assert!(!visible.try_exists().unwrap());
        assert_eq!(&fs::read(&private).unwrap()[48..], b"abcd");
    };
    assert_prefix_is_private();

    let peer = &mut peers[0];
    let completion_first = schedule == Schedule::CompletionFirst;
    if !completion_first {
        peer.write_all(b"efgh").unwrap();
        assert_queued_byte(&poller, 0, b'e');
    }
    poller.fixture.server.poll_probe = Some(PollProbe {
        slot: 0,
        omit_read_interest: schedule == Schedule::OmitReadInterest,
        before_first_wait: Some(Box::new(move || gate.release())),
        requested: PollFlags::empty(),
        last: None,
    });
    let (applied, receive) = mpsc::sync_channel(1);
    let stalled = std::thread::scope(|scope| {
        let signal = completion_first.then_some(applied);
        let driver = scope.spawn(|| finish_tail(&mut poller, signal, suppress_wake));
        if completion_first {
            receive.recv_timeout(WAIT).unwrap();
            peer.write_all(b"efgh").unwrap();
        }
        driver.join().unwrap()
    });
    if schedule == Schedule::OmitReadInterest {
        let sample = stalled.expect("the idle turn must detect the lost continuation");
        assert!(
            sample.requested.contains(PollFlags::IN)
                && sample.registered.is_empty()
                && sample.events.is_empty(),
            "{sample:?}"
        );
        assert_prefix_is_private();
        peer.set_nonblocking(true).unwrap();
        assert_eq!(
            peer.read(&mut [0]).unwrap_err().kind(),
            io::ErrorKind::WouldBlock
        );
        peer.set_nonblocking(false).unwrap();

        // Restore only the interest. No new bytes, request, or inspection can rescue the PUT.
        poller
            .fixture
            .server
            .poll_probe
            .as_mut()
            .unwrap()
            .omit_read_interest = false;
        assert!(finish_tail(&mut poller, None, false).is_none());
    } else {
        assert!(stalled.is_none(), "lost continuation: {stalled:?}");
    }
    assert_created(peer);
    for (key, body) in "abcd".chars().zip(BODIES) {
        let path = poller.fixture.directory.0.join(key.to_string().repeat(64));
        assert_eq!(&fs::read(path).unwrap()[48..], body);
    }
    assert_eq!(poller.settled(4 * 48 + 8 + 5 + 7 + 5), Ok(()));
}

#[test]
#[ignore = "real Unix streams, worker notifications and idle polling: cargo xtask native"]
fn native_quiet_put_resumes_after_its_peers_retire_in_either_input_order() {
    for schedule in [
        Schedule::SuffixFirst,
        Schedule::CompletionFirst,
        Schedule::NoWakeHint,
        Schedule::OmitReadInterest,
    ] {
        exercise(schedule);
    }
}
