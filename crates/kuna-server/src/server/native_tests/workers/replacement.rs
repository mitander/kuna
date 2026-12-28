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
            "before" | "after" | "broken-wake" | "eio-before" | "eio-after" => {
                hold_replacement(&mode)
            }
            "recover-A" => verify_restart("before", b"A"),
            "recover-B" => verify_restart("after", b"BB"),
            "recover-wake" => verify_restart("broken-wake", b"BB"),
            "recover-eio-A" => verify_restart("eio-before", b"A"),
            "recover-eio-B" => verify_restart("eio-after", b"BB"),
            _ => panic!("unexpected replacement child mode: {mode}"),
        }
        return;
    }

    for (stage, restart) in [
        ("before", "recover-A"),
        ("after", "recover-B"),
        ("broken-wake", "recover-wake"),
        ("eio-before", "recover-eio-A"),
        ("eio-after", "recover-eio-B"),
    ] {
        let expect_abort = !matches!(stage, "before" | "after");
        let directory = TestDirectory::new();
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
            if expect_abort {
                fs::write(directory.0.join("release"), []).unwrap();
                return false;
            }
            true
        });
        if expect_abort {
            assert!(directory.0.join("failure-latched").exists());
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
        let store = directory.0.join("store");
        assert!(store.join(".kuna").is_file());

        // The marker predates the crash. Only the restart child publishes C.
        let published = fs::read(store.join("a".repeat(64))).unwrap();
        assert_eq!(&published[48..], b"C", "{restart}");
    }
}

fn hold_replacement(stage: &str) {
    let store = PathBuf::from("store");
    fs::create_dir(&store).unwrap();
    let mut fixture = Fixture::in_directory(4096, TestDirectory::parent_owned(store));
    let old = fixture.put(b"A");
    let visible = fixture.directory.0.join("a".repeat(64));

    let gate = Arc::new(Gate::default());
    let target = OperationTarget::default();
    let broken_wake = stage == "broken-wake";
    let rename_before_eio = match stage {
        "eio-before" => Some(false),
        "eio-after" => Some(true),
        _ => None,
    };
    let mut controls = Controls {
        faults: Some(Arc::new(Mutex::new(Faults {
            rename_before_eio,
            ..Faults::default()
        }))),
        break_publication_wake: broken_wake,
        ..Controls::default()
    };
    if broken_wake || rename_before_eio.is_some() {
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
    let (id, file) = poller.fixture.written_upload(b"BB");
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
            body_bytes: 2,
            written_bytes: 2,
            buffered_bytes: 0,
        },
        file,
    });
    poller.fixture.server.publish_upload(request).unwrap();
    poller.connections[0] = connection;
    poller.until(|_| gate.entered());

    if matches!(stage, "before" | "eio-before") {
        assert_eq!(&fs::read(&visible).unwrap()[48..], b"A");
        assert_eq!(&fs::read(private).unwrap()[48..], b"BB");
    } else {
        assert_eq!(&fs::read(&visible).unwrap()[48..], b"BB");
        assert!(!private.try_exists().unwrap());
    }
    assert_eq!(poller.fixture.server.engine.lookup(key()), Some(old));

    fs::write("observed", stage).unwrap();
    fs::rename("observed", HELD).unwrap();
    if !broken_wake && rename_before_eio.is_none() {
        std::thread::sleep(WAIT);
        panic!("parent did not terminate the held replacement");
    }
    let expected = if broken_wake {
        crate::executor::Error::Wake
    } else {
        crate::executor::Error::Worker
    };
    resume_with_failure(&mut poller, &gate, expected);
}

fn resume_with_failure(poller: &mut PollFixture, gate: &Gate, expected: crate::executor::Error) {
    let deadline = Instant::now() + WAIT;
    while !std::path::Path::new("release").exists() {
        assert!(
            Instant::now() < deadline,
            "parent did not check the live lock"
        );
        std::thread::sleep(Duration::from_millis(1));
    }
    gate.release();

    // In the broken-wake case, polling now could acknowledge the queued Completed before the
    // wake write fails. On EIO the worker latches failure before sending Unknown.
    while poller.fixture.server.executor.failure().is_none() {
        assert!(Instant::now() < deadline, "executor did not latch failure");
        std::thread::yield_now();
    }
    assert_eq!(poller.fixture.server.executor.failure(), Some(expected));
    poller.fixture.assert_charges(50, 49);
    assert_eq!(
        poller
            .fixture
            .server
            .engine
            .prepare_read::<fs::File>(key())
            .err(),
        Some(OperationError::Core(Failure::Busy))
    );
    assert_eq!(poller.fixture.server.engine.operations().available, 7);
    fs::write("failure-latched", []).unwrap();
    let result = poller
        .fixture
        .server
        .serve(&poller.listener, &mut poller.connections);
    eprintln!("failed   replacement  Serving returned after a latched failure: {result:?}");
    // Don't let the fixture's own drain-on-drop disguise a return from the serving loop.
    std::process::exit(1);
}

fn verify_restart(stage: &str, expected: &[u8]) {
    assert_eq!(fs::read(HELD).unwrap(), stage.as_bytes());
    let mut fixture =
        Fixture::in_directory(4096, TestDirectory::parent_owned(PathBuf::from("store")));
    fixture
        .server
        .storage
        .recover(&mut fixture.server.engine)
        .unwrap();
    let mut poller = PollFixture::start(fixture, Controls::default());

    // Check recovery itself, before the poll loop gets any chance to schedule cleanup.
    assert_eq!(poller.settled(48 + expected.len() as u64), Ok(()));
    let check_get = |poller: &mut PollFixture, body: &[u8]| {
        let get = poller.request("GET", b'a', 0, b"");
        assert_download(&poller.response(get), body);
    };
    check_get(&mut poller, expected);

    let put = poller.request("PUT", b'a', 1, b"C");
    assert!(poller.response(put).starts_with(b"HTTP/1.1 201 "));
    check_get(&mut poller, b"C");
    poller.until(|p| p.settled(49).is_ok());
}
