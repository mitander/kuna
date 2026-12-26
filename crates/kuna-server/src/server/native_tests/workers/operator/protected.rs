//! Opt-in diagnosis captures with independently injected causes and actual authenticated transport.

use std::{
    os::unix::process::CommandExt as _,
    process::{Child, Command, Stdio},
};

// The helper starts nginx. Retain its process group through timeout and assertion unwinding.
// A successful helper writes its capture only after reaping nginx.
struct CaptureChild(Child);
impl Drop for CaptureChild {
    #[expect(
        clippy::let_underscore_must_use,
        reason = "Killing and reaping during unwinding are best effort and must not trigger a second panic"
    )]
    fn drop(&mut self) {
        if matches!(self.0.try_wait(), Ok(None)) {
            let group =
                rustix::process::Pid::from_raw(i32::try_from(self.0.id()).unwrap()).unwrap();
            let _ = rustix::process::kill_process_group(group, rustix::process::Signal::KILL);
            let _ = self.0.wait();
        }
    }
}

use super::*;

fn protected_capture(
    socket: &std::path::Path,
    label: &str,
    mut while_waiting: impl FnMut(),
) -> serde_json::Value {
    let directory = TestDirectory::new();
    let output = directory.0.join("capture.json");
    let log = directory.0.join("capture.log");
    let mut child = CaptureChild(
        Command::new("python3")
            .arg(concat!(
                env!("CARGO_MANIFEST_DIR"),
                "/../../tests/operator_capture.py"
            ))
            .arg("--socket")
            .arg(socket)
            .arg("--output")
            .arg(&output)
            .stdout(Stdio::null())
            .stderr(fs::File::create(&log).unwrap())
            .process_group(0)
            .spawn()
            .unwrap(),
    );
    let deadline = Instant::now() + WAIT;
    let status = loop {
        if let Some(status) = child.0.try_wait().unwrap() {
            break status;
        }
        if Instant::now() >= deadline {
            panic!(
                "protected capture helper did not retire: {}",
                fs::read_to_string(log).unwrap()
            );
        }
        while_waiting();
    };
    assert!(
        status.success(),
        "protected helper failed: {}",
        fs::read_to_string(log).unwrap()
    );
    let bytes = fs::read(output).unwrap();
    if let Some(destination) = std::env::var_os("KUNA_OPERATOR_DIAGNOSIS_RESULTS") {
        fs::create_dir_all(&destination).unwrap();
        fs::write(
            PathBuf::from(destination).join(format!("{label}.json")),
            &bytes,
        )
        .unwrap();
    }
    let result: serde_json::Value = serde_json::from_slice(&bytes).unwrap();
    result["capture"].clone()
}

#[test]
#[ignore = "opt-in: NGINX_BINARY and HTPASSWD_BINARY; run protected_operator_diagnosis explicitly"]
fn protected_operator_diagnosis() {
    // Do not silently count a skipped proxy as evidence. The ordinary native command explicitly
    // excludes this TLS lane. The protected command supplies nginx and records these captures.
    assert!(
        std::env::var_os("NGINX_BINARY").is_some(),
        "explicit selected nginx is required"
    );

    {
        // Case A: an old descriptor is physically closed but its result is held. The old value remains
        // pinned and charged after a newer publication fills the logical budget.
        let mut fixture = Fixture::new(106);
        fixture.put(b"old");
        let close = Arc::new(Gate::default());
        let target = OperationTarget::default();
        let mut poller = PollFixture::start(
            fixture,
            Controls {
                after_execute: Some(target.hold(&close)),
                ..Controls::default()
            },
        );
        let _release = Release(Arc::clone(&close));
        let path = enable(&mut poller);

        target.select(&mut poller, |op, name| {
            op.kind == Some(OperationKind::Close) && op.reader.is_some() && name == key()
        });
        let read = poller.request("GET", b'a', 0, b"");
        assert!(poller.response(read).ends_with(b"\r\n\r\nold"));
        poller.until(|_| close.entered());
        let put = poller.request("PUT", b'a', 7, b"healthy");
        assert!(poller.response(put).starts_with(b"HTTP/1.1 201 "));
        assert_eq!(
            &fs::read(poller.fixture.directory.0.join("a".repeat(64))).unwrap()[48..],
            b"healthy"
        );

        let view = protected_capture(&path, "A", || poller.turn());
        assert_eq!(view["core"]["stored_bytes"], 106);
        assert_eq!(view["core"]["disk_bytes_max"], 106);
        assert!(
            view["core"]["entries"]
                .as_array()
                .unwrap()
                .iter()
                .any(|v| v["reader_count"] == 1)
        );

        close.release();
        poller.until(|p| p.settled(55).is_ok());
    }

    {
        // Case B: independently injected partial write and failed private unlink retain a physical
        // private file and the full garbage charge.
        let injected = Arc::new(Mutex::new(Faults {
            private_write_bytes_before_failure: Some(1),
            should_fail_private_unlink: true,
            ..Faults::default()
        }));
        let mut poller = PollFixture::new(Controls {
            faults: Some(Arc::clone(&injected)),
            ..Controls::default()
        });
        let path = enable(&mut poller);

        let put = poller.request("PUT", b'a', 3, b"abc");
        assert!(poller.response(put).is_empty());
        poller.until(|p| p.fixture.server.io_failure_count >= 2);
        let private = fs::read_dir(&poller.fixture.directory.0)
            .unwrap()
            .map(|entry| entry.unwrap().path())
            .find(|path| {
                path.file_name()
                    .unwrap()
                    .to_str()
                    .unwrap()
                    .starts_with(".upload-")
            })
            .unwrap();
        assert_eq!(&fs::read(&private).unwrap()[48..], b"a");

        let view = protected_capture(&path, "B", || poller.turn());
        assert_eq!(view["core"]["stored_bytes"], 51);
        assert!(view["io_failure_count"].as_u64().unwrap() >= 2);
        assert!(
            view["core"]["entries"]
                .as_array()
                .unwrap()
                .iter()
                .any(|v| v["state"] == "garbage")
        );

        // Clearing the unlink fault lets later maintenance reclaim the private file.
        *injected.lock().unwrap() = Faults::default();
        poller.until(|p| p.settled(0).is_ok());
        assert!(!private.exists());
    }

    {
        // Case C: eight accepted setup jobs, no worker permitted to dequeue. No private file exists.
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
        let gate = Arc::new(Gate::default());
        let held = Arc::clone(&gate);
        let mut poller = PollFixture::start(
            fixture,
            Controls {
                before_dequeue: Some(Arc::new(move || held.hold())),
                ..Controls::default()
            },
        );
        let _release = Release(Arc::clone(&gate));
        let path = enable(&mut poller);

        let mut peers = Vec::new();
        for key in b'a'..=b'f' {
            peers.push(poller.request("PUT", key, 2, b"x"));
        }
        for key in b'0'..=b'1' {
            peers.push(poller.request("PUT", key, 2, b"x"));
        }
        poller.until(|p| p.fixture.server.engine.operations().available == 0);

        let view = protected_capture(&path, "C", || poller.turn());
        assert_eq!(view["readiness"], "saturated");
        assert_eq!(view["engine"]["available"], 0);
        assert_eq!(view["engine"]["queued"], 8);
        assert_eq!(
            fs::read_dir(&poller.fixture.directory.0).unwrap().count(),
            2
        );

        drop(peers);
        gate.release();
        poller.until(|p| p.settled(0).is_ok());
    }

    // Drain owns the operator loop on its own thread while a setup job is held.
    check_drain(|path| {
        protected_capture(path, "D", || std::thread::sleep(Duration::from_millis(5)))
    });
}
