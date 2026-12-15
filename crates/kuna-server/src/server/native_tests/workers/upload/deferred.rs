//! Real worker stalls before PUT reservation. Advance server time only after observing Started.

use std::sync::mpsc;

use super::*;
use crate::server::connection::AdmissionState;

fn object(byte: u8) -> Key {
    Key::object(&[byte; 64]).unwrap()
}

fn deferred(poller: &PollFixture, slot: usize) -> bool {
    matches!(
        poller.connections[slot].request.as_ref().map(|r| &r.phase),
        Some(Phase::Admitting(Admission {
            state: AdmissionState::Deferred { .. },
            ..
        }))
    )
}

fn one_stalled_setup(mut fixture: Fixture) -> (PollFixture, TcpStream, Release) {
    let target = OperationTarget::default();
    let gate = Arc::new(Gate::default());
    fixture.server.started = Instant::now() + WAIT;
    let mut poller = PollFixture::start_settings(
        fixture,
        Settings { workers_max: 1, ..Settings::default() },
        Controls {
            after_started: Some(target.hold(&gate)),
            ..Controls::default()
        },
    );
    let release = Release(Arc::clone(&gate));
    target.select_key(&mut poller, OperationKind::Setup, object(b'c'));
    let holder = poller.request("PUT", b'c', 1, b"x");
    poller.until(|p| gate.entered() && p.fixture.server.engine.operations().executing == 1);
    assert!(!poller.fixture.server.uploads_stalled_at(1999));
    assert!(poller.fixture.server.uploads_stalled_at(2000));
    poller.fixture.server.started = Instant::now().checked_sub(Duration::from_secs(2)).unwrap();
    (poller, holder, release)
}

// Leave queued data untouched until the first turn that can admit the waiter.
fn apply_setup_return(poller: &mut PollFixture, release: &Release) {
    release.0.release();
    let deadline = Instant::now() + WAIT;
    let server = &mut poller.fixture.server;
    while server.engine.operations().executing != 0 {
        assert!(Instant::now() < deadline);
        server.progress_jobs(&mut poller.connections).unwrap();
        std::thread::yield_now();
    }
}

// Supply the exact parsed body prefix separately so stream segmentation can't choose the boundary.
fn unix_waiter(poller: &mut PollFixture, slot: usize, declared: u64) -> UnixStream {
    let (mut request, peer) = unix_request();
    let connection = &mut poller.connections[slot];
    assert!(connection.request.is_none());
    poller
        .fixture
        .server
        .begin_upload(
            &mut request,
            &mut connection.buffer,
            object(b'd'),
            declared,
            b"abc",
        )
        .unwrap();
    connection.request = Some(request);
    assert!(deferred(poller, slot));
    peer
}

#[test]
#[ignore = "real job turnover, cancellation and competing PUTs: cargo xtask native"]
fn native_deferred_wait_tracks_started_id_not_queue_age_or_replacement_job() {
    let dequeue = Arc::new(Gate::default());
    let first = Arc::new(Gate::default());
    let second = Arc::new(Gate::default());
    let before = Arc::clone(&dequeue);
    let target_a = OperationTarget::default();
    let target_b = OperationTarget::default();
    let hold_a = target_a.hold(&first);
    let hold_b = Arc::clone(&second);
    let (tx, rx) = mpsc::sync_channel(1);
    let on_b = target_b.on_match(move |id| {
        tx.send(id).unwrap();
        hold_b.hold();
    });
    let mut poller = PollFixture::start_settings(
        Fixture::new(4096),
        Settings {
            workers_max: 1,
            queue_max: 1,
            ..Settings::default()
        },
        Controls {
            before_dequeue: Some(Arc::new(move || before.hold())),
            after_started: Some(Arc::new(move |id| {
                hold_a(id);
                on_b(id);
            })),
            ..Controls::default()
        },
    );
    let _release_dequeue = Release(Arc::clone(&dequeue));
    let _release_a = Release(Arc::clone(&first));
    let _release_b = Release(Arc::clone(&second));
    target_a.select_key(&mut poller, OperationKind::Setup, key());
    let a = poller.request("PUT", b'a', 1, b"");
    poller.until(|p| p.fixture.server.engine.operations().queued == 1);
    target_b.select_key(&mut poller, OperationKind::Setup, object(b'b'));
    poller.fixture.server.started -= Duration::from_secs(2);
    let b = poller.request("PUT", b'b', 1, b"b");
    poller.until(|p| p.fixture.server.engine.operations().preparing == 1);
    poller.fixture.server.started -= Duration::from_secs(2);
    let server = &poller.fixture.server;
    assert!(!server.uploads_stalled_at(server.now_ms()));
    dequeue.release();
    poller.until(|p| first.entered() && p.fixture.server.engine.operations().executing == 1);
    let server = &poller.fixture.server;
    assert!(!server.uploads_stalled_at(server.now_ms()));

    // Disconnect frees A's request, but the same worker still owes the setup result.
    drop(a);
    poller.until(|p| p.connections[0].request.is_none());
    poller.fixture.server.started -= Duration::from_secs(2);
    poller.fixture.assert_charges(49, 49);
    let d = poller.request("PUT", b'd', 1, b"d");
    let duplicate = poller.request("PUT", b'd', 1, b"d");
    poller.until(|p| deferred(p, 0) && deferred(p, 2));
    for (name, declared, code) in [(b'b', 1, 409), (b'c', 67_108_865, 413), (b'e', 4049, 507)] {
        let peer = poller.request("PUT", name, declared, b"");
        let reply = poller.response(peer);
        assert!(reply.starts_with(format!("HTTP/1.1 {code} ").as_bytes()));
        if code == 507 {
            assert!(reply.ends_with(b"\r\n\r\nupload rejected\n"));
        }
    }
    poller.fixture.assert_charges(49, 49);
    assert!(poller.fixture.server.engine.admission_owner().is_none());

    // Apply A's completion and B's start without a connection turn. Even if B is now stalled,
    // the two waiters must get their ordinary admission decisions against current ownership.
    first.release();
    assert_eq!(rx.recv_timeout(WAIT).unwrap(), *target_b.id.get().unwrap());
    let server = &mut poller.fixture.server;
    server.progress_jobs(&mut poller.connections).unwrap();
    server.started -= Duration::from_secs(2);
    assert!(server.uploads_stalled_at(server.now_ms()));
    poller.turn();
    assert!(!deferred(&poller, 0));
    assert!(poller.response(duplicate).starts_with(b"HTTP/1.1 409 "));
    poller.fixture.assert_charges(98, 49);
    second.release();
    for peer in [b, d] {
        assert!(poller.response(peer).starts_with(b"HTTP/1.1 201 "));
    }
    poller.until(|p| p.settled(98).is_ok());
}

#[test]
#[ignore = "held setup and write with real read-ahead and queued GET: cargo xtask native"]
fn native_deferred_puts_share_no_credits_and_keep_one_window_through_setup() {
    let mut fixture = Fixture::new(512 * 1024);
    fixture.server.engine = Engine::new(
        Config {
            uploads_max: 8,
            entries_max: 8,
            ..fixture.server.engine.config()
        },
        Limits::default(),
    )
    .unwrap();
    fixture.put(b"seed");
    let write = Arc::new(Gate::default());
    let setup = Arc::new(Gate::default());
    let resumed = Arc::new(Gate::default());
    let target_write = OperationTarget::default();
    let target_setup = OperationTarget::default();
    let target_resumed = OperationTarget::default();
    let holds =
        [target_write.hold(&write), target_setup.hold(&setup), target_resumed.hold(&resumed)];
    let mut poller = PollFixture::start_settings(
        fixture,
        Settings { workers_max: 2, ..Settings::default() },
        Controls {
            after_started: Some(Arc::new(move |id| {
                for hold in &holds {
                    hold(id);
                }
            })),
            ..Controls::default()
        },
    );
    let _release_write = Release(Arc::clone(&write));
    let _release_setup = Release(Arc::clone(&setup));
    let _release_resumed = Release(Arc::clone(&resumed));
    target_write.select(&mut poller, |op, _| op.kind.is_none());
    let b = poller.request("PUT", b'b', 1, b"b");
    poller.until(|p| write.entered() && p.fixture.server.engine.operations().executing == 1);
    poller.fixture.server.started -= Duration::from_secs(2);
    target_setup.select_key(&mut poller, OperationKind::Setup, object(b'c'));
    let c = poller.request("PUT", b'c', 1, b"c");
    poller.until(|p| setup.entered() && p.fixture.server.engine.operations().executing == 2);
    let server = &poller.fixture.server;
    assert!(!server.uploads_stalled_at(server.now_ms()));
    poller.fixture.server.started -= Duration::from_secs(2);

    let suffix: Vec<_> = (0_u8..251).cycle().take(262_144).collect();
    let body = [b"abc".as_slice(), &suffix, b"tail", b"last"].concat();
    target_resumed.select_key(&mut poller, OperationKind::Setup, object(b'd'));
    let mut d = unix_waiter(&mut poller, 2, body.len() as u64);
    let empty = poller.request("PUT", b'e', 0, b"");
    poller.until(|p| deferred(p, 3));
    d.write_all(&suffix[..1]).unwrap();
    let idle = assert_backpressure(&mut poller, 2, 0);
    assert!(idle.timeout.tv_nsec > 0, "{idle:?}");
    poller.fixture.server.started -= Duration::from_millis(1500);
    poller.until(|p| p.connections[2].request.as_ref().unwrap().suffix.end == 1);
    fill_window(&mut poller, 2, &mut d, &suffix[1..]);
    d.write_all(b"tail").unwrap();
    let idle = assert_backpressure(&mut poller, 2, b't');
    assert!(idle.timeout.tv_nsec > 0, "{idle:?}");
    let server = &poller.fixture.server;
    let ops = server.engine.operations();
    assert_eq!((ops.available, ops.buffers_available), (6, 7));
    poller.fixture.assert_charges(98, 52);
    assert!(server.engine.admission_owner().is_none());
    assert!(target_resumed.id.get().is_none());
    for slot in [2, 3] {
        let view = server
            .connection_view(slot, &poller.connections[slot])
            .unwrap();
        assert_eq!(view.phase, ConnectionPhase::Headers);
        assert_eq!((view.upload, view.transferred_bytes), (None, 0));
    }
    let get = poller.request("GET", b'a', 0, b"");
    poller.until(|p| p.fixture.server.engine.operations().queued == 1);
    assert_eq!(poller.fixture.server.engine.readers().count(), 1);

    write.release();
    poller.until(|_| resumed.entered());
    let connection = &poller.connections[2];
    let request = connection.request.as_ref().unwrap();
    assert!(connection.read_ahead[request.suffix.clone()].ends_with(b"tail"));
    let view = poller
        .fixture
        .server
        .connection_view(2, connection)
        .unwrap();
    assert_eq!(view.transferred_bytes, 0);
    d.write_all(b"last").unwrap();
    poller.fixture.server.started -= Duration::from_millis(1500);

    // GET verification can require an immediate turn. Compaction must not restore D's interest.
    assert_backpressure(&mut poller, 2, b'l');
    assert_eq!(
        poller.connections[2].request.as_ref().unwrap().deadline_ms,
        REQUEST_LIFETIME_MS
    );
    resumed.release();
    setup.release();
    assert!(poller.response(get).ends_with(b"\r\n\r\nseed"));
    for peer in [b, c, empty] {
        assert!(poller.response(peer).starts_with(b"HTTP/1.1 201 "));
    }
    poller.until(|p| p.connections[2].request.is_none());
    assert_created(&mut d);
    let get = poller.request("GET", b'd', 0, b"");
    let reply = poller.response(get);
    assert!(reply.starts_with(b"HTTP/1.1 200 ") && reply.ends_with(&body));
    let path = poller.fixture.directory.0.join("d".repeat(64));
    assert_eq!(fs::read(path).unwrap()[48..], body);
    poller.until(|p| {
        p.settled(52 + 49 + 49 + 48 + 48 + body.len() as u64)
            .is_ok()
    });
}

#[test]
#[ignore = "real Unix streams and private setup: cargo xtask native"]
fn native_deferred_unix_put_distinguishes_queued_eof_from_complete_and_open_senders() {
    enum End {
        Complete,
        Open,
        Short,
        Dropped,
    }
    for suffix_bytes in [0, 8192, 262_144] {
        for end in [End::Complete, End::Open, End::Short, End::Dropped] {
            let (mut poller, holder, release) = one_stalled_setup(Fixture::new(512 * 1024));
            let setup = OperationTarget::default();
            setup.select_key(&mut poller, OperationKind::Setup, object(b'd'));
            let suffix = vec![b's'; suffix_bytes];
            let body = [b"abc".as_slice(), &suffix, b"tail"].concat();
            let mut peer = unix_waiter(&mut poller, 1, body.len() as u64);
            if !suffix.is_empty() {
                poller.fixture.server.started -= Duration::from_millis(1500);
                fill_window(&mut poller, 1, &mut peer, &suffix);
            }
            peer.write_all(b"tai").unwrap();
            if matches!(end, End::Complete) {
                peer.write_all(b"l").unwrap();
            }
            let mut peer = match end {
                End::Dropped => {
                    drop(peer);
                    None
                }
                End::Open => Some(peer),
                End::Short | End::Complete => {
                    peer.shutdown(Shutdown::Write).unwrap();
                    Some(peer)
                }
            };
            assert_queued_byte(&poller, 1, b't');
            assert!(setup.id.get().is_none());
            poller.fixture.assert_charges(49, 0);
            apply_setup_return(&mut poller, &release);
            poller.turn();
            assert!(!deferred(&poller, 1));
            let path = poller.fixture.directory.0.join("d".repeat(64));
            let succeeds = matches!(end, End::Complete | End::Open);
            if succeeds {
                assert!(setup.id.get().is_some());
                let peer = peer.as_mut().unwrap();
                if matches!(end, End::Open) {
                    peer.write_all(b"l").unwrap();
                }
                poller.until(|p| p.connections[1].request.is_none());
                assert_created(peer);
                assert_eq!(fs::read(path).unwrap()[48..], body);
            } else {
                poller.until(|p| p.connections[1].request.is_none());
                // No offer means setup couldn't run and disappear again before the directory check.
                assert!(setup.id.get().is_none());
                assert!(!path.try_exists().unwrap());
            }
            assert!(poller.response(holder).starts_with(b"HTTP/1.1 201 "));
            let stored = if succeeds {
                49 + 48 + body.len() as u64
            } else {
                49
            };
            poller.until(|p| p.settled(stored).is_ok());
        }
    }
}

#[test]
#[ignore = "loopback queued input and write-half closure: cargo xtask native"]
fn native_deferred_tcp_put_preserves_half_closed_and_delayed_last_byte() {
    for (sent, open) in [(4, false), (3, true), (3, false)] {
        let (mut poller, holder, release) = one_stalled_setup(Fixture::new(4096));
        let setup = OperationTarget::default();
        setup.select_key(&mut poller, OperationKind::Setup, object(b'd'));
        let mut peer = poller.request("PUT", b'd', 4, b"");
        poller.until(|p| deferred(p, 1));
        peer.write_all(&b"tail"[..sent]).unwrap();
        if !open {
            peer.shutdown(Shutdown::Write).unwrap();
        }
        let socket = &poller.connections[1].request.as_ref().unwrap().socket;
        let mut fds = [PollFd::new(socket, PollFlags::IN)];
        assert_eq!(poll(&mut fds, Some(&WAIT.try_into().unwrap())).unwrap(), 1);
        assert_queued_byte(&poller, 1, b't');
        release.0.release();
        poller.until(|p| !deferred(p, 1));
        if open {
            assert!(setup.id.get().is_some());
            peer.write_all(b"l").unwrap();
        }
        let path = poller.fixture.directory.0.join("d".repeat(64));
        let stored = if open || sent == 4 {
            assert!(poller.response(peer).starts_with(b"HTTP/1.1 201 "));
            assert_eq!(&fs::read(path).unwrap()[48..], b"tail");
            49 + 52
        } else {
            // TCP can deliver the FIN after admission. Check retirement, not its timing.
            poller.until(|p| p.connections[1].request.is_none());
            assert!(!path.try_exists().unwrap());
            49
        };
        assert!(poller.response(holder).starts_with(b"HTTP/1.1 201 "));
        poller.until(|p| p.settled(stored).is_ok());
    }
}

#[test]
#[ignore = "queued EOF before real victim selection: cargo xtask native"]
fn native_deferred_queued_eof_preserves_the_live_victim_without_offering_disk_work() {
    // The seed and the held one-byte PUT fill the store, including both 48-byte envelopes.
    let mut fixture = Fixture::new(4193);
    let seed = [b's'; 4096];
    fixture.put(&seed);
    let victim = fixture.directory.0.join("a".repeat(64));
    let inode = fs::metadata(&victim).unwrap().ino();
    let original = fs::read(&victim).unwrap();
    let (mut poller, holder, release) = one_stalled_setup(fixture);
    let offer = OperationTarget::default();
    offer.select(&mut poller, |op, _| {
        matches!(op.kind, Some(OperationKind::Evict | OperationKind::Setup))
    });
    let mut peer = unix_waiter(&mut poller, 1, 4096);
    peer.write_all(&[b'd'; 4092]).unwrap();
    peer.shutdown(Shutdown::Write).unwrap();
    poller.fixture.assert_charges(49, 4144);

    apply_setup_return(&mut poller, &release);
    assert_queued_byte(&poller, 1, b'd');
    poller.turn();
    assert!(poller.connections[1].request.is_none());
    assert!(poller.fixture.server.engine.admission_owner().is_none());
    assert_eq!(peer.read(&mut [0]).unwrap(), 0);

    assert!(poller.response(holder).starts_with(b"HTTP/1.1 201 "));
    assert!(offer.id.get().is_none());
    assert_eq!(fs::metadata(&victim).unwrap().ino(), inode);
    assert_eq!(fs::read(victim).unwrap(), original);
    let get = poller.request("GET", b'a', 0, b"");
    let reply = poller.response(get);
    assert!(reply.starts_with(b"HTTP/1.1 200 "));
    let head = protocol::complete_head_bytes(&reply).unwrap();
    assert_eq!(&reply[head..], seed);
    poller.until(|p| p.settled(4193).is_ok());
}

#[test]
#[ignore = "real competing pressure owner after worker recovery: cargo xtask native"]
fn native_deferred_read_ahead_stops_when_only_reclamation_blocks_admission() {
    let mut fixture = Fixture::new(159);
    fixture.server.engine = Engine::new(
        Config {
            uploads_max: 3,
            ..fixture.server.engine.config()
        },
        Limits::default(),
    )
    .unwrap();
    fixture.put(b"old value");
    let (mut poller, holder, release) = one_stalled_setup(fixture);
    let e = poller.request("PUT", b'e', 7, b"evictor");
    poller.until(|p| deferred(p, 1));
    let mut d = unix_waiter(&mut poller, 2, 7);
    poller.fixture.assert_charges(49, 57);

    // E must reclaim A before its 55-byte reservation fits. Both newcomers fit after that.
    release.0.release();
    poller.until(|p| p.fixture.server.engine.admission_owner().is_some());
    assert!(deferred(&poller, 2));
    poller.fixture.server.started -= Duration::from_millis(1500);
    d.write_all(b"defg").unwrap();
    assert_backpressure(&mut poller, 2, b'd');
    assert_eq!(poller.connections[2].request.as_ref().unwrap().suffix, 0..0);

    poller.until(|p| p.connections[2].request.is_none());
    assert_created(&mut d);
    for peer in [holder, e] {
        assert!(poller.response(peer).starts_with(b"HTTP/1.1 201 "));
    }
    let get = poller.request("GET", b'd', 0, b"");
    assert!(poller.response(get).ends_with(b"\r\n\r\nabcdefg"));
    poller.until(|p| p.settled(159).is_ok());
}

#[test]
#[ignore = "deferred PUT, real victim unlink and deadline: cargo xtask native"]
fn native_deferred_put_preserves_buffered_body_through_reclamation_or_expires_without_a_claim() {
    for (buffered, expire) in [(4, false), (2, false), (4, true)] {
        let mut fixture = Fixture::new(104);
        fixture.put(b"old");
        let (mut poller, holder, release) = one_stalled_setup(fixture);
        let victim = poller.fixture.directory.0.join("a".repeat(64));
        let mut peer = unix_waiter(&mut poller, 1, 7);
        poller.fixture.server.started -= Duration::from_millis(1500);
        fill_window(&mut poller, 1, &mut peer, &b"defg"[..buffered]);
        peer.write_all(&b"defg"[buffered..]).unwrap();
        peer.shutdown(Shutdown::Write).unwrap();
        if buffered == 4 {
            poller.turn();
        }
        assert!(deferred(&poller, 1));
        assert!(poller.fixture.server.engine.admission_owner().is_none());
        poller.fixture.assert_charges(49, 51);
        assert_eq!(&fs::read(&victim).unwrap()[48..], b"old");
        if expire {
            poller.fixture.server.started -= Duration::from_secs(7);
            poller.turn();
            assert!(poller.connections[1].request.is_none());
            assert!(poller.fixture.server.engine.admission_owner().is_none());
            // Both deadlines passed. Only the issued setup leaves a garbage charge.
            assert!(poller.connections[0].request.is_none());
            poller.fixture.assert_charges(0, 100);
        }
        apply_setup_return(&mut poller, &release);
        if !expire {
            poller.turn();
            assert!(poller.fixture.server.engine.admission_owner().is_some());
            assert_eq!(poller.connections[1].request.as_ref().unwrap().suffix, 0..4);
            assert!(victim.try_exists().unwrap());
        }
        poller.until(|p| p.connections[1].request.is_none());
        if expire {
            assert_eq!(peer.read(&mut [0]).unwrap(), 0);
            assert!(poller.response(holder).is_empty());
            assert_eq!(&fs::read(victim).unwrap()[48..], b"old");
            poller.until(|p| p.settled(51).is_ok());
        } else {
            assert!(poller.response(holder).starts_with(b"HTTP/1.1 201 "));
            assert_created(&mut peer);
            assert!(!victim.try_exists().unwrap());
            let get = poller.request("GET", b'd', 0, b"");
            assert!(poller.response(get).ends_with(b"\r\n\r\nabcdefg"));
            poller.until(|p| p.settled(104).is_ok());
        }
    }
}
