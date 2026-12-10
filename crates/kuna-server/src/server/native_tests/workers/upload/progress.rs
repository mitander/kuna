//! A quiet PUT must resume on its own socket or worker, without another request driving it.

use std::{os::unix::net::UnixStream, sync::mpsc};

use super::*;

const CREATED: &[u8] = b"HTTP/1.1 201 Result\r\nContent-Length: 0\r\nContent-Type: text/plain\r\nConnection: close\r\n\r\n";
const BODIES: [&[u8]; 4] = [b"abcdefgh", b"bravo", b"charlie", b"delta"];

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum Schedule {
    SuffixFirst,
    CompletionFirst,
    NoWakeHint,
    OmitReadInterest,
}

fn unix_put(connection: &mut Connection, key: char, declared: usize) -> UnixStream {
    let (socket, mut peer) = UnixStream::pair().unwrap();
    socket.set_nonblocking(true).unwrap();
    connection.request = Some(Request::new(socket, REQUEST_LIFETIME_MS));
    peer.set_read_timeout(Some(WAIT)).unwrap();
    let name = key.to_string().repeat(64);
    write!(peer, "PUT /rust-ci/v1/{key}/{key}/{key}/{name} HTTP/1.1\r\nHost: localhost\r\nContent-Length: {declared}\r\n\r\n").unwrap();
    peer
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

fn assert_created(peer: &mut UnixStream) {
    let mut reply = Vec::new();
    peer.read_to_end(&mut reply).unwrap();
    assert_eq!(reply, CREATED);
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
    let armed = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let hold_next = Arc::clone(&armed);
    let (worker, held_operation) = mpsc::sync_channel(1);
    let suppress_wake = schedule == Schedule::NoWakeHint;
    let (mut poller, mut peers) = four_uploads(Controls {
        after_execute: Some(Arc::new(move |operation| {
            if hold_next.swap(false, Ordering::AcqRel) {
                worker.send(operation).unwrap();
                held.hold();
            }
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
    let private = poller
        .fixture
        .private_path(upload_progress(&poller.connections[0]).unwrap().entry);

    armed.store(true, Ordering::Release);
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
        let socket = &poller.connections[0].request.as_ref().unwrap().socket;
        let mut byte = [0];
        assert_eq!(socket.peek(&mut byte).unwrap(), 1);
        assert_eq!(&byte, b"e");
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
