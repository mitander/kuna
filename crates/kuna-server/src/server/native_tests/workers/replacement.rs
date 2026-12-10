//! Process death on each side of a physical replacement, before its result reaches the owner.

use std::{
    os::unix::{
        net::{UnixListener, UnixStream},
        process::ExitStatusExt as _,
    },
    process::Command,
};

use super::*;

const CHILD_MODE: &str = "KUNA_NATIVE_REPLACEMENT_CHILD";
const HELD: &str = "replacement-held";

#[test]
#[ignore = "real replacement, process death and recovery: cargo xtask native"]
fn native_restart_serves_the_value_named_at_replacement_crash() {
    if let Ok(mode) = std::env::var(CHILD_MODE) {
        // The exact-test child receives the parent's disposable directory on stdin. A mode in
        // the environment alone must never allow writes or recursive cleanup in the caller's cwd.
        rustix::process::fchdir(io::stdin()).expect("child needs the parent's scratch directory");
        match mode.as_str() {
            "before" | "after" | "broken-wake" => hold_replacement(&mode),
            "recover-A" => verify_restart("before", b'A'),
            "recover-B" => verify_restart("after", b'B'),
            "recover-wake" => verify_restart("broken-wake", b'B'),
            _ => panic!("unexpected replacement child mode: {mode}"),
        }
        return;
    }

    for (stage, restart) in
        [("before", "recover-A"), ("after", "recover-B"), ("broken-wake", "recover-wake")]
    {
        let directory = OwnedDirectory::new();
        let spawn = |mode| {
            Command::new(std::env::current_exe().unwrap())
                .args(["--exact", "server::native_tests::workers::replacement::native_restart_serves_the_value_named_at_replacement_crash", "--ignored", "--nocapture"])
                .env(CHILD_MODE, mode)
                .stdin(fs::File::open(&directory.0).unwrap())
                .spawn()
                .unwrap()
        };
        // Keep the client socket outside the dying server so a buffered reply survives its exit.
        let listener = UnixListener::bind(directory.0.join("client")).unwrap();
        let held = directory.0.join(HELD);
        let mut client = None;
        let status = wait_for_child(spawn(stage), || {
            if client.is_some() || !held.exists() {
                return false;
            }
            listener.set_nonblocking(true).unwrap();
            client = Some(listener.accept().unwrap().0);
            assert!(matches!(
                Files::open(&directory.0.join("store")),
                Err(files::Error::Io)
            ));
            if stage == "broken-wake" {
                fs::write(directory.0.join("release"), []).unwrap();
                return false;
            }
            true
        });
        if stage == "broken-wake" {
            assert!(directory.0.join("wake-failed").exists());
            assert!(!directory.0.join("retried").exists());
            assert_eq!(status.signal(), Some(6), "server must abort, not return");
        } else {
            assert_eq!(status.signal(), Some(9), "{stage}: expected forced death");
        }
        assert_eq!(fs::read(held).unwrap(), stage.as_bytes());
        let mut response = Vec::new();
        let mut client = client.unwrap();
        // The child has been reaped. Expect EOF, not a wait for a surviving socket owner.
        client.set_nonblocking(true).unwrap();
        client.read_to_end(&mut response).unwrap();
        assert!(response.is_empty(), "unexpected PUT reply: {response:?}");

        // No store lease or Engine handle crosses the process boundary. Start on the crash image only
        // after wait has confirmed that the worker and the lock owner are both gone.
        let status = wait_for_child(spawn(restart), || false);
        assert!(status.success(), "{restart}: {status}");
    }
}

fn hold_replacement(stage: &str) {
    let store = PathBuf::from("store");
    fs::create_dir(&store).unwrap();
    let mut fixture = Fixture::in_directory(4096, OwnedDirectory(store));
    let old = fixture.put(b"A");
    let visible = fixture.directory.0.join("a".repeat(64));

    let gate = Arc::new(Gate::default());
    let target = OperationTarget::default();
    let broken_wake = stage == "broken-wake";
    let mut controls = Controls {
        break_publication_wake: broken_wake,
        ..Controls::default()
    };
    if broken_wake {
        controls.after_started = Some(Arc::new(|_| {
            if std::path::Path::new(HELD).exists() {
                fs::write("retried", []).unwrap();
            }
        }));
    }
    let hook = if stage == "before" {
        &mut controls.after_started
    } else {
        &mut controls.after_execute
    };
    *hook = Some(target.hold(&gate));
    let mut poller = PollFixture::start(fixture, controls);
    let _release = Release(Arc::clone(&gate));

    // Settle setup and body writes in the fixture. Only publication goes to the native worker.
    let (id, file) = poller.fixture.written_upload(b"B");
    let entry = poller.fixture.server.engine.upload(id).unwrap().entry();
    target.select(&mut poller, move |op, _| {
        op.kind == Some(OperationKind::Publish) && op.upload == Some(id)
    });
    let private = poller.fixture.private_path(entry);
    let socket = UnixStream::connect("client").unwrap();
    socket.set_nonblocking(true).unwrap();
    let mut connection = Connection::new();
    connection.request = Some(Request::new(socket, REQUEST_LIFETIME_MS));
    let request = connection.request.as_mut().unwrap();
    request.phase = Phase::Upload(Upload {
        progress: UploadProgress {
            id,
            entry,
            body_bytes: 1,
            written_bytes: 1,
            buffered_bytes: 0,
        },
        file,
    });
    poller.fixture.server.publish_upload(request).unwrap();
    poller.connections[0] = connection;
    poller.until(|_| gate.entered());

    if stage == "before" {
        assert_eq!(&fs::read(&visible).unwrap()[48..], b"A");
        assert_eq!(&fs::read(private).unwrap()[48..], b"B");
    } else {
        assert_eq!(&fs::read(&visible).unwrap()[48..], b"B");
        assert!(!private.try_exists().unwrap());
    }
    assert_eq!(poller.fixture.server.engine.lookup(key()), Some(old));

    fs::write("observed", stage).unwrap();
    fs::rename("observed", HELD).unwrap();
    if !broken_wake {
        std::thread::sleep(WAIT);
        panic!("parent did not terminate the held replacement");
    }
    resume_with_broken_wake(&mut poller, &gate);
}

fn resume_with_broken_wake(poller: &mut PollFixture, gate: &Gate) {
    let deadline = Instant::now() + WAIT;
    while !std::path::Path::new("release").exists() {
        assert!(
            Instant::now() < deadline,
            "parent did not check the live lock"
        );
        std::thread::sleep(Duration::from_millis(1));
    }
    gate.release();

    // The worker queues Completed before attempting the wake. Polling the owner here could
    // acknowledge the PUT before the wake write fails.
    while poller.fixture.server.executor.failure().is_none() {
        assert!(Instant::now() < deadline, "completion wake did not fail");
        std::thread::yield_now();
    }
    assert_eq!(
        poller.fixture.server.executor.failure(),
        Some(crate::executor::Error::Wake)
    );
    fs::write("wake-failed", []).unwrap();
    let result = poller
        .fixture
        .server
        .serve(&poller.listener, &mut poller.connections);
    eprintln!("broken wake returned from serving: {result:?}");
    // Don't let the fixture's own drain-on-drop disguise a return from the serving loop.
    std::process::exit(1);
}

fn verify_restart(stage: &str, expected: u8) {
    assert_eq!(fs::read(HELD).unwrap(), stage.as_bytes());
    let mut fixture = Fixture::in_directory(4096, OwnedDirectory(PathBuf::from("store")));
    fixture
        .server
        .storage
        .recover(&mut fixture.server.engine)
        .unwrap();
    let mut poller = PollFixture::start(fixture, Controls::default());

    // Check recovery itself, before the poll loop gets any chance to schedule cleanup.
    assert_eq!(poller.settled(49), Ok(()));
    let check_get = |poller: &mut PollFixture, body| {
        let get = poller.request("GET", b'a', 0, b"");
        let mut response =
            b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\nConnection: close\r\n\r\n".to_vec();
        response.push(body);
        assert_eq!(poller.response(get), response);
    };
    check_get(&mut poller, expected);

    let put = poller.request("PUT", b'a', 1, b"C");
    assert!(poller.response(put).starts_with(b"HTTP/1.1 201 "));
    check_get(&mut poller, b'C');
    poller.until(|p| p.settled(49).is_ok());
}
