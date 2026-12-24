//! Quiet PUTs must resume or settle after disconnect without another request driving them.

use std::sync::mpsc;

use kuna_engine::inspection::NamespaceOwner;
use rustix::net::sockopt::set_socket_send_buffer_size;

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

// Count only bytes accepted by the kernel, not bytes the driver reports reading.
fn send_available(peer: &mut UnixStream, bytes: &[u8]) -> usize {
    let mut sent = 0;
    while sent < bytes.len() {
        match peer.write(&bytes[sent..]) {
            Ok(0) => panic!("sender made no progress on a nonempty write"),
            Ok(count) => sent += count,
            Err(error) if error.kind() == io::ErrorKind::WouldBlock => break,
            Err(error) => panic!("PUT send failed: {error}"),
        }
    }
    sent
}

#[test]
#[ignore = "real Unix socket and held private write: cargo xtask native"]
fn native_stalled_write_unblocks_the_sender_then_restores_backpressure() {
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
    poller.fixture.server.fixed_now_ms = Some(0);
    let mut body = b"abcd".to_vec();
    body.extend((0_u8..251).cycle().take(256 * 1024));
    body.extend_from_slice(b"tail");
    body.extend((0_u8..251).rev().cycle().take(128 * 1024));
    let mut peer = unix_put(&mut poller.connections[0], 'a', body.len());
    peer.write_all(b"abc").unwrap();
    let private = wait_for_upload_prefix(&mut poller, b"abc");
    let upload = upload_progress(&poller.connections[0]).unwrap();
    target.select_write(&mut poller, upload.id, 3);
    peer.write_all(b"d").unwrap();
    poller.until(|_| gate.entered());

    // Fit the initial backlog in one read turn and leave more than a socket's worth beyond
    // the window. Check what the kernel accepts rather than assuming an exact buffer size.
    set_socket_send_buffer_size(&peer, 16 * 1024).unwrap();
    peer.set_nonblocking(true).unwrap();
    let blocked_at = 4 + send_available(&mut peer, &body[4..]);
    assert!(
        blocked_at > 4 && blocked_at <= 4 + 64 * 1024,
        "{blocked_at}"
    );
    poller.fixture.server.fixed_now_ms = Some(1499);
    assert_backpressure(&mut poller, 0, body[4]);
    assert_eq!(send_available(&mut peer, &body[blocked_at..]), 0);

    // Reproduce the old no-read behavior, then restore only read interest at the same instant.
    poller.fixture.server.fixed_now_ms = Some(1500);
    let omitted = sample_poll(&mut poller, 0, true);
    assert!(
        omitted.requested.contains(PollFlags::IN) && omitted.registered.is_empty(),
        "{omitted:?}"
    );
    assert_eq!(send_available(&mut peer, &body[blocked_at..]), 0);

    let restored = sample_poll(&mut poller, 0, false);
    let mut sent = blocked_at + send_available(&mut peer, &body[blocked_at..]);
    assert!(sent > blocked_at, "sender still blocked: {restored:?}");

    poller.until(|p| {
        sent += send_available(&mut peer, &body[sent..]);
        p.connections[0].request.as_ref().unwrap().suffix.len() == 256 * 1024
    });
    assert!(sent < body.len());
    let idle = assert_backpressure(&mut poller, 0, b't');
    assert_eq!(send_available(&mut peer, &body[sent..]), 0);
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
    poller.until(|p| {
        sent += send_available(&mut peer, &body[sent..]);
        p.connections[0].request.is_none()
    });
    assert_eq!(sent, body.len());
    peer.set_nonblocking(false).unwrap();
    assert_created(&mut peer);
    let get = poller.request("GET", b'a', 0, b"");
    assert_download(&poller.response(get), &body);
    poller.until(|p| p.settled(body.len() as u64 + 48).is_ok());
}

fn four_upload_poller(disk_bytes_max: u64, controls: Controls) -> PollFixture {
    let mut fixture = Fixture::new(disk_bytes_max);
    fixture.server.engine = Engine::new(
        Config {
            uploads_max: 4,
            ..fixture.server.engine.config()
        },
        Limits::default(),
    )
    .unwrap();
    PollFixture::start(fixture, controls)
}

fn four_uploads(controls: Controls) -> (PollFixture, [UnixStream; 4]) {
    let mut poller = four_upload_poller(4096, controls);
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

#[test]
#[ignore = "real saved input and private files under one-credit pressure: cargo xtask native"]
fn native_put_keeps_saved_bytes_when_close_takes_the_last_credit_twice() {
    for saved in [65_537, 65_543, 262_143, 262_144] {
        let mut fixture = Fixture::new(512 * 1024);
        fixture.server.engine = Engine::new(
            fixture.server.engine.config(),
            Limits { operations_max: 1, buffers_max: 1 },
        )
        .unwrap();
        fixture.server.fixed_now_ms = Some(0);
        fixture.put(b"A");
        let reader = fixture.open_read();
        let second_reader = fixture.open_read();

        let mut body = b"abc".to_vec();
        body.extend((0_u8..251).cycle().take(saved));
        body.extend_from_slice(b"YZ");
        let (mut request, mut peer) = unix_request();
        let slot = &mut fixture.connections[0];
        fixture
            .server
            .begin_upload(
                &mut request,
                &mut slot.buffer,
                key(),
                body.len() as u64,
                b"abc",
            )
            .unwrap();
        slot.request = Some(request);
        fixture.server.executor.execute_next();
        poll_once(&mut fixture);
        let private = fixture.private_path(fixture.server.engine.uploads().next().unwrap().entry());

        // The write of abc owns the only credit. Leave two more bytes in the peer.
        fixture.server.fixed_now_ms = Some(1500);
        for chunk in body[3..3 + saved].chunks(4096) {
            peer.write_all(chunk).unwrap();
            assert!(poll_once(&mut fixture).events.contains(PollFlags::IN));
        }
        peer.write_all(b"YZ").unwrap();
        fixture.server.retire(Closing::Read(reader)).unwrap();
        assert!(fixture.server.has_close_debt());
        fixture.server.executor.execute_next();
        poll_once(&mut fixture);
        let close = fixture.server.engine.operations().operations[0].unwrap();
        assert_eq!(close.kind, Some(OperationKind::Close));
        let slot = &fixture.connections[0];
        let request = slot.request.as_ref().unwrap();
        let progress = upload_progress(slot).unwrap();
        assert_eq!(progress.written_bytes, 3);
        let mut queued = [0; 2];
        assert_eq!(request.socket.peek(&mut queued).unwrap(), 2);
        let received = [
            &fs::read(&private).unwrap()[48..],
            &slot.buffer[..progress.buffered_bytes],
            &slot.read_ahead[request.suffix.clone()],
            &queued,
        ]
        .concat();
        assert_body_bytes("saved PUT", &received, &body);

        assert_eq!(
            (progress.buffered_bytes, request.suffix.clone()),
            (0, 0..saved),
            "saved {saved} bytes"
        );
        fixture.server.executor.execute_next();
        let retry = poll_once(&mut fixture);
        assert!(
            retry.requested.is_empty() && retry.timeout.tv_nsec == 0,
            "{retry:?}"
        );
        let write = fixture.server.engine.operations().operations[0].unwrap();
        assert_eq!(
            (write.kind, write.offset_bytes, write.count_bytes),
            (None, 3, 65_536)
        );

        // Moving the prefix out of read-ahead must not buy another window.
        fixture.server.fixed_now_ms = Some(3200);
        let delayed = poll_once(&mut fixture);
        let extra = (262_144 - saved).min(2);
        assert_eq!(delayed.requested.contains(PollFlags::IN), extra > 0);
        let request = fixture.connections[0].request.as_ref().unwrap();
        assert_eq!(request.suffix, 65_536..saved + extra);
        fixture.server.executor.execute_next();
        let written = fs::read(private).unwrap();
        assert_body_bytes("private PUT", &written[48..], &body[..3 + 65_536]);

        // Force another refusal after a nonzero saved offset, even with no new peer data.
        fixture.server.retire(Closing::Read(second_reader)).unwrap();
        poll_once(&mut fixture);
        assert_eq!(
            fixture.server.engine.operations().operations[0]
                .unwrap()
                .kind,
            Some(OperationKind::Close)
        );
        let stalled = poll_once(&mut fixture);
        assert!(stalled.requested.is_empty() && stalled.timeout.tv_nsec > 0);
        let slot = &fixture.connections[0];
        assert_eq!(slot.request.as_ref().unwrap().suffix, 65_536..saved + extra);
        assert_eq!(upload_progress(slot).unwrap().buffered_bytes, 0);
        fixture.server.executor.execute_next();
        poll_once(&mut fixture);
        let write = fixture.server.engine.operations().operations[0].unwrap();
        assert_eq!(
            (write.kind, write.offset_bytes, write.count_bytes),
            (None, 65_539, (saved + extra - 65_536).min(65_536))
        );
        fixture.server.executor.execute_next();

        // Three remaining chunks, peer tail, publication and reply.
        for _ in 0..6 {
            poll_once(&mut fixture);
            if fixture.connections[0].request.is_none() {
                break;
            }
            if fixture.server.engine.operations().queued == 1 {
                fixture.server.executor.execute_next();
            }
        }
        assert!(fixture.connections[0].request.is_none());
        assert_created(&mut peer);
        let published = fs::read(fixture.directory.0.join("a".repeat(64))).unwrap();
        assert_body_bytes("published PUT", &published[48..], &body);
        fixture.assert_charges(0, 48 + body.len() as u64);
        let ops = fixture.server.engine.operations();
        assert_eq!((ops.available, ops.buffers_available), (1, 1));
        assert!(fixture.server.engine.readers().next().is_none());
    }
}

fn start_with_prefix(poller: &mut PollFixture, slot: usize, body_bytes: u64) -> UnixStream {
    let key = Key::object(&[b"abcd"[slot]; 64]).unwrap();
    begin_unix_upload(poller, slot, key, body_bytes, b"abc")
}

fn disconnect_after_read_ahead(
    poller: &mut PollFixture,
    mut peers: [UnixStream; 4],
    queued_tail: bool,
) {
    poller.fixture.server.fixed_now_ms = Some(1500);
    let window = vec![b'x'; 256 * 1024];
    for (slot, peer) in peers.iter_mut().enumerate() {
        fill_window(poller, slot, peer, &window);
        if queued_tail {
            peer.write_all(b"tail").unwrap();
            assert_queued_byte(poller, slot, b't');
        }
    }

    poller.fixture.server.fixed_now_ms = Some(3520);
    drop(peers);
    let sample = sample_poll(poller, 0, false);
    assert!(sample.requested.is_empty(), "{sample:?}");
    if queued_tail {
        // With no read interest, poll need not report hangup. The tail hides EOF from peek.
        if sample.events.is_empty() {
            assert_queued_byte(poller, 0, b't');
        } else {
            assert!(poller.connections[0].request.is_none(), "{sample:?}");
        }
        poller.fixture.server.fixed_now_ms = Some(10_000);
        poller.turn();
    }
    assert!(poller.connections.iter().all(|c| c.request.is_none()));
}

fn settle_disconnected_puts(queued_tail: bool) {
    const BODY_BYTES: u64 = 4 * 1024 * 1024 - 48;
    const CHARGE_BYTES: u64 = 4 * (BODY_BYTES + 48);

    let io = Arc::new(Gate::default());
    let closes = Arc::new(Gate::default());
    let held_io = Arc::clone(&io);
    let held_closes = Arc::clone(&closes);
    let callbacks = Arc::new(AtomicUsize::new(0));
    let started = Arc::clone(&callbacks);
    let mut poller = four_upload_poller(
        CHARGE_BYTES,
        Controls {
            after_started: Some(Arc::new(move |_| {
                // Let A's setup and prefix write finish. Check both held groups by job below.
                match started.fetch_add(1, Ordering::Relaxed) {
                    2..=5 => held_io.hold(),
                    6..=9 => held_closes.hold(),
                    _ => {}
                }
            })),
            ..Controls::default()
        },
    );
    let _release_io = Release(Arc::clone(&io));
    let _release_closes = Release(Arc::clone(&closes));

    poller.fixture.server.fixed_now_ms = Some(0);
    let mut a = start_with_prefix(&mut poller, 0, BODY_BYTES);
    let private = wait_for_upload_prefix(&mut poller, b"abc");
    let Phase::Upload(upload) = &poller.connections[0].request.as_ref().unwrap().phase else {
        unreachable!()
    };
    let descriptor = DescriptorObservation::new(upload.file.file(), &private);

    a.write_all(b"d").unwrap();
    let peers = [
        a,
        start_with_prefix(&mut poller, 1, BODY_BYTES),
        start_with_prefix(&mut poller, 2, BODY_BYTES),
        start_with_prefix(&mut poller, 3, BODY_BYTES),
    ];

    // Workers send Started before entering the hook. Wait for all four to claim their I/O
    // ordinals so a close can't claim one ahead of a delayed setup or write.
    poller.until(|p| {
        p.fixture.server.engine.operations().executing == 4
            && callbacks.load(Ordering::Relaxed) == 6
    });
    let held = poller.fixture.server.engine.operations();
    assert_eq!((held.available, held.buffers_available), (4, 7));
    let entries = [0, 1, 2, 3].map(|slot| {
        let request = poller.connections[slot].request.as_ref().unwrap();
        let id = request.pending_operation().unwrap();
        let job = held
            .operations
            .iter()
            .flatten()
            .find(|op| op.operation == id)
            .unwrap();
        assert_eq!(job.kind, (slot != 0).then_some(OperationKind::Setup));
        job.entry
    });
    poller.fixture.assert_charges(CHARGE_BYTES, 0);

    disconnect_after_read_ahead(&mut poller, peers, queued_tail);
    assert_eq!(poller.fixture.server.engine.uploads().count(), 0);
    poller.fixture.assert_charges(0, CHARGE_BYTES);
    for entry in entries {
        let owner = poller.fixture.server.engine.entry(entry).unwrap();
        assert_eq!(owner.state(), EntryState::Garbage);
    }

    // Give idle maintenance a sweep past the original deadlines while all four jobs still own I/O.
    poller.fixture.server.fixed_now_ms = Some(10_820);
    poller.turn();
    assert_eq!(poller.fixture.server.engine.operations(), held);
    poller.fixture.assert_charges(0, CHARGE_BYTES);
    descriptor.assert_open();
    assert_eq!(&fs::read(&private).unwrap()[48..], b"abc");
    for entry in &entries[1..] {
        assert!(!poller.fixture.private_path(*entry).try_exists().unwrap());
    }

    io.release();
    poller.until(|p| {
        let ops = p.fixture.server.engine.operations();
        ops.executing == 4
            && callbacks.load(Ordering::Relaxed) == 10
            && ops
                .operations
                .iter()
                .flatten()
                .all(|op| op.kind == Some(OperationKind::Close))
    });
    poller.fixture.server.fixed_now_ms = Some(10_920);
    poller.turn();
    let ops = poller.fixture.server.engine.operations();
    assert_eq!((ops.available, ops.buffers_available), (4, 8));
    poller.fixture.assert_charges(0, CHARGE_BYTES);
    descriptor.assert_open();
    for (entry, expected) in entries.into_iter().zip([b"abcd".as_slice(), b"", b"", b""]) {
        let close = ops
            .operations
            .iter()
            .flatten()
            .find(|op| op.entry == entry)
            .unwrap();
        assert!(
            ops.namespace_owners
                .contains(&Some(NamespaceOwner::Close(close.operation)))
        );
        let path = poller.fixture.private_path(entry);
        assert_eq!(&fs::read(path).unwrap()[48..], expected);
    }

    closes.release();
    poller.until(|p| p.fixture.server.engine.operations().available == 8);
    descriptor.assert_closed();
    poller.fixture.assert_charges(0, CHARGE_BYTES);

    // Let the next passive sweep unlink the files before making any more requests.
    poller.fixture.server.fixed_now_ms = Some(11_020);
    poller.until(|p| p.settled(0).is_ok());
    assert!(
        entries
            .iter()
            .all(|&entry| poller.fixture.server.engine.entry(entry).is_none())
    );
    let files: Vec<_> = fs::read_dir(&poller.fixture.directory.0)
        .unwrap()
        .map(|entry| entry.unwrap().file_name())
        .collect();
    assert_eq!(files, [".kuna"]);

    let put = poller.request("PUT", b'a', 5, b"fresh");
    assert_eq!(poller.response(put), CREATED);
    let get = poller.request("GET", b'a', 0, b"");
    assert_download(&poller.response(get), b"fresh");
    poller.until(|p| p.settled(53).is_ok());
}

#[test]
#[ignore = "real Unix peers, worker returns and passive cleanup: cargo xtask native"]
fn native_disconnected_puts_settle_a_late_write_and_three_setups_without_traffic() {
    for queued_tail in [false, true] {
        settle_disconnected_puts(queued_tail);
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

    // Keep the pending write younger than the read-ahead delay while the other peers retire.
    poller.fixture.server.fixed_now_ms = Some(0);
    peers[0].write_all(b"abc").unwrap();
    poller.until(|p| {
        p.connections.iter().zip([3, 0, 0, 0]).all(|(c, count)| {
            upload_progress(c).is_some_and(|upload| upload.written_bytes == count)
        })
    });
    let upload = upload_progress(&poller.connections[0]).unwrap();
    let private = poller.fixture.private_path(upload.entry);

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
        resume_ms: None,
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
