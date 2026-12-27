# Service qualification

Test the binary you'll actually run. Rebuilding from the same commit won't catch a missing runtime
library in an archive, a misinstalled unit or a socket an outsider can open. Run checkout commands
from the repository root after [setup](../DEVELOPMENT.md#setup). Guest checks use transferred
artifacts, not a checkout.

| Question                                                                 | Check                                                                                  | What you still don't know                          |
| ------------------------------------------------------------------------ | -------------------------------------------------------------------------------------- | -------------------------------------------------- |
| Does this executable serve the expected bytes?                           | [Test the binary](#test-an-existing-binary)                                            | Whether the units and permissions work             |
| Can I install, restart and remove this archive without losing the store? | [Installation trial](#check-an-installed-archive)                                      | Whether startup works after a reboot               |
| Can it come up without the installer repairing it?                       | [Boot trial](#check-installed-boot)                                                    | Whether it will keep up under load                 |
| Does the protected route work for each role?                             | [Transport, client and separate identities](#exercise-protected-tls-and-unix-access)   | How much traffic the installed service can sustain |
| Can a full cache keep up?                                                | [Capacity criteria](artifact-qualification.md#standalone-final-qualification-criteria) | Whether an application saves time                  |

Use the [operator diagnosis exercise](#practice-diagnosing-resource-pressure) only when explicitly
selected. For published measurements see [0.1.0](../releases/0.1.0.md#performance-measurements).

## Test an existing binary

Use Python 3.10+ and the tests from the same source revision as the executable. For the
[published 0.1.0 archive](../releases/0.1.0.md), run the command from the unpacked `source/`
directory or a checkout of `v0.1.0`. The tests in this checkout also expect `--help` and
`--version`, which that binary doesn't support.

Pass the absolute path to the executable you want to test. The command doesn't rebuild it:

```sh
python3 tests/test_server.py --binary /absolute/path/to/kuna
```

Record SHA-256, source identity, compiler, OS and result. A Linux run keeps one executable for
native checks and the selected workload. For the
[prepared archive](../DEVELOPMENT.md#prepare-a-linux-archive), verify its outer checksum, extract
into a new owned staging directory, verify the inner checksums and pass that exact `bin/kuna` to
this command. Compare its digest with `build.json` and independently compare the archived
configuration/source inventory with the submitted inputs. Exercise a custom `CARGO_TARGET_DIR`,
explicit CPU flags and refusal to reuse an existing output directory when the assembly route
changes. Packaging units cover command selection and path rules. These observations prove assembly
and executable behavior, not systemd or installed permissions.

Use the installed check below for systemd, permissions and stale-socket handling. Run it only in a
separately authorized disposable environment. It doesn't run a compiler workload or qualify
sustained capacity.

### Check an installed archive

Use a **fresh**, separately authorized Debian 13 x86-64 KVM guest with owned ext4 storage. Verify
its image, actual acceleration and SSH host key as for
[separate local identities](#check-separate-local-identities). Install distribution-verified nginx
1.26.3, apache2-utils and OpenSSL 3 before the check. Prevent the vendor nginx service from starting
during package installation and mask it before any subsequent boot. No default or public listener is
part of this trial.

Provision `kuna`, `kunaproxy` and `kunaoutside` as distinct non-root identities and `kuna-edge` as a
dedicated group. Only `kunaproxy` joins the group. Do not provision the install layout, units or
storage: the observer refuses any pre-existing installation. Transfer the trusted archive and both
standalone observers, `tests/test_installed_package.py` and `tests/test_access_permissions.py`, into
`/opt/kuna-package-check/`. That directory, both scripts and their ancestors must be root-owned,
nonwritable by other identities and safely traversable/readable for the unprivileged permission
probes (directories 0755, scripts 0644). No checkout, Cargo, client or private helper is needed.

The administrator writes the trusted outer archive SHA-256 alone into the root-owned 0600 file
`/etc/kuna-package-qualification`. This marks purpose, not authority to alter a live machine. Run:

```sh
sudo env KUNA_ISOLATED_PACKAGE_TEST=1 python3 /opt/kuna-package-check/test_installed_package.py \
  --archive /opt/kuna-package-check/kuna-linux-x86_64.tar.gz \
  --archive-sha256 ARCHIVE_SHA256 \
  --output /var/tmp/new-kuna-package-results
```

Retain exit success, `completed.json` and `service-journal.log`. The observer verifies outer and
inner checksums, records the exact binary, observer/configuration hashes and runtime versions, then
installs that archive without rebuilding. The smoke settings are 32 entries, 16 MiB logical bytes
and an 8 MiB Core-pool ceiling. The observer verifies the running binary and capacity arguments. It
reuses the standalone permission observer's certificate issuer and kernel probes.

The smoke check does not qualify sustained capacity. The
[standalone capacity runner](measurements.md#run-the-sustained-capacity-trial) checks the workload
without installing systemd services. For an installed capacity claim, prepare and review a separate
exact-archive run against the
[fixed criteria](artifact-qualification.md#standalone-final-qualification-criteria). Keep its recipe
and results with the tested archive. An earlier archive's result does not qualify a new one.

After each denied PUT, the check compares the stored file names and hashes before the authorized
writer can overwrite the target. It reads the published bytes independently of the authenticated
PUT/GET. It tests that the operator can't read or write artifacts and that cache and anonymous
requests can't inspect the service. It also checks requests on the wrong listener, attempts to
bypass the proxy via the filesystem or sockets, and the actual process IDs and listeners.

It then drives systemd: restart an empty store, inspect under full data slots, rotate the operator
credential, and interrupt and recover a populated store. Invalid settings, wrong ownership, a
foreign endpoint, unavailable storage and a replacement that fails to exec must fail safely.
Replacing the service with the same artifact and removing it must leave the store intact. A clean
`systemd-analyze verify` can't establish any of this.

Stopping the verifier must also stop the gateway. A foreign entry at `verifier/check.sock` must
survive an attempted start untouched. Check that the verifier's new invocation logged
`verifier endpoint occupied` under the proxy identity. An nginx bind failure alone doesn't prove the
pre-start check ran. Require all three services to have exited before reporting success. On failure,
keep the installation for diagnosis. Don't repair unknown files, remove storage or rerun a
fresh-install test on a failed layout. A stop timeout does not mean the process exited. The guest
supervisor must independently confirm VM retirement and keep its state and evidence.

Signals interrupt Kuna rather than draining it. These checks don't cover older-version upgrades or
downgrades, boot enablement, compiler reuse, power loss or cancellation of a stuck syscall.

### Check installed boot

The [installation trial](#check-an-installed-archive) creates `/run/kuna`, clears endpoints during
restart and starts the units. Repeat those steps after reboot and you can hide the very boot failure
you're looking for. After boot, observe first. Don't start a service or repopulate the cache.

Use a **different fresh guest** from the removal trial, with the same candidate archive, private
marker, accounts, trusted observer directory and package prerequisites. Also provision `acl`
(`getfacl` and `setfacl`), cgroup v2 and the root-owned `tests/test_installed_boot.py` beside the
two installed observers. Restrict access to `/var/lib/kuna-boot-trial`: it contains reusable
credentials in `credentials.private`. Never export the directory as an evidence bundle.

Run the following phases as guest root with `KUNA_ISOLATED_PACKAGE_TEST=1` in the environment. From
`/opt/kuna-package-check/`:

```sh
python3 -EB test_installed_boot.py prepare --archive kuna-linux-x86_64.tar.gz
# After an authorized normal reboot of the same guest and disk:
python3 -EB test_installed_boot.py observe
python3 -EB test_installed_boot.py refusals
# After a second authorized normal reboot with the preparation conflict armed:
python3 -EB test_installed_boot.py observe-conflict
```

A successful `observe` writes `boot-observed.json`. It does not repair the installation. `refusals`
is a separate, mutating phase. It first verifies that a live descendant prevents retirement and
waits for that child to exit. It then tests the startup refusals and installs a trial-only pre-start
hook for the next boot. That hook seeds a wrong-owner directory and records its identity before the
real preparer runs. Keep the successful command statuses, archive and JSON receipts, excluding
private credentials. On failure retain the guest for diagnosis. The supervisor must prove guest
retirement separately.

Check the [boot dependencies](../gateway.md#installed-boot-and-restart) on the **same** disposable
installation across both reboots:

1. Install the exact archive once, with boot disabled. PUT known bytes as a writer through verified
   loopback TLS and GET and compare them as a reader. Opt in for the next boot. Keep the expected
   bytes, archive and unit identities, and kernel boot ID outside `/run`. Keep credentials private
   and out of evidence.
2. Reboot normally. Reconnect to the same guest and disk and require a different kernel boot ID. Do
   not provision, start units, clear endpoints or PUT again. Using the same CA and a deadline, poll
   `GET /_inspect` as the operator for `readiness: "ready"` and `data_admission_open: true`. GET the
   value as a reader and compare it with the original bytes. Independently check the on-disk
   envelope, digest and body. Verify the running executable, directory and socket metadata, both
   loopback proxy listeners and no backend or verifier TCP listener. Repeat the read-only checks:
   anonymous, reader and writer inspection on the operator listener gets 401, wrong-listener
   requests get 404, and the outsider still can't use any of the three sockets or the store.

Test refusal at both boundaries. Pre-create `/run/kuna` before the preparer runs in the **new**
boot, including a wrong-owner directory with a sentinel child. Preparation must fail, not fix it.
With the preparer inactive and the directory missing, a same-boot gateway start must not create it.
With preparation already successful, try gateway starts with wrong directory ownership, group, mode
or ACL, a symlink, an unexpected file and a conflict at `operator.sock` with `data.sock` absent.
Include a live socket with the expected owner. Compare names, types, device/inode, ownership,
permissions and sentinel bytes (including link targets) before and after refusal. No new sibling
socket, request forwarded to the foreign listener or fallback listener is acceptable. Include a
recognized private upload in the stopped fixture's store: its survival distinguishes refusal before
recovery from a late bind failure on an otherwise unchanged store.

Keep a controlled process alive for the retirement check. A stop request or an empty main PID with a
populated control group must not lead to unlink, configuration restoration or a replacement start.
Keep the evidence and fixtures until retirement is independently established. The observer's
`clear_endpoints()` checks unit state and socket type in a guest it owns. It is not a general
socket-ownership test or a service cleanup hook.

The [previous boot result](earlier-results.md#installed-boot-before-the-separate-verifier) used an
unpublished archive without the separate verifier. Repeat the test on the candidate archive.

<a id="installed-artifact-trial"></a>

### Loopback and two-host trial results

The
[earlier installed measurements](earlier-results.md#installed-capacity-before-the-separate-verifier)
predate the separate nginx verifier and cover a different unpublished archive from the boot trial.
For the published archive, use the [0.1.0 results](../releases/0.1.0.md#performance-measurements).
Neither qualifies the current checkout.

### Run a pinned two-host recipe

The two-host run requires a macOS operator host and a separately supplied, trusted recipe for the
guest and relay. The checkout alone cannot reproduce it. To test capacity from a checkout, use the
[standalone trial](measurements.md#run-the-sustained-capacity-trial) instead. If you have the
recipe, check it without starting the guest:

```sh
python3 -ESB tests/qualify_two_host.py check "$RECIPE" --sha256 "$RECIPE_SHA256"
```

`RECIPE_SHA256` identifies the independently reviewed `observer-sources.json`, not the product
archive. The recipe contains executable code. A checksum supplied by an untrusted recipe isn't
approval to run it. The launcher checks every listed input and matches the archive, schedule and
guest observer against the installed loopback control. Personal host configuration stays outside the
checkout. Checking the recipe does not qualify the archive.

When authorized to use that private route, choose an unused directory under a private parent:

```sh
python3 -ESB tests/qualify_two_host.py run "$RECIPE" --sha256 "$RECIPE_SHA256" --output "$NEW_RUN"
```

The command copies only verified inputs, not previous receipts. It runs the recipe once, without
rebuilding. Follow `mac-campaign.log` in the printed directory for window progress. Acceptance
requires the driver to finish its retirement and independent verification, exit successfully, and
leave `campaign-reconciliation.json` for the selected archive and all six windows. On interruption
or failure, retain the directory and inspect guest and relay ownership before any new run. Do not
publish the raw directory: it contains private host state. Neither command publishes a release.

<a id="first-verified-compiler-reuse"></a>

### Five-minute target for the first verified compiler hit

The target on a prepared machine is five minutes from downloading the package to a verified compiler
hit. Include configuration, connecting sccache, populating the cache and rebuilding clean. Compare
the output with an uncached build. Record time spent provisioning the compiler and dependencies or
waiting for authorization separately. A source-built loopback run skips the installation you're
trying to measure.

## Exercise protected TLS and Unix access

To check TLS, roles and interrupted transfers without a compiler fixture, select `transport`. For an
access-boundary change, run `protected` (transport **and** released-client builds) and the
[separate local identity check](#check-separate-local-identities). Get independent read-only review.
Both checkout commands include `ci` and `native`. Operator diagnosis is optional.

The [gateway design](../gateway.md) explains why password checks and uploads run in different
processes.

Use explicitly provisioned and verified nginx 1.26.3 with `--with-http_auth_request_module` and TLS
support, `htpasswd` and OpenSSL 3, with bcrypt cost 12. Validate both rendered profiles against the
executable under test. The separate-identity Linux reference uses Debian's signed
`nginx 1.26.3-3+deb13u10` package. The unprivileged hosted lane builds checksum-pinned upstream
nginx and extracts authenticated Ubuntu packages for htpasswd without installing them. `ci` checks
rendering and redaction offline. Neither ordinary gate installs a proxy or treats skipped tests as
qualification.

On a fresh Ubuntu 24.04 checkout with its compiler, OpenSSL 3 and development libraries, prepare the
same-user tools once in a new directory:

```sh
mkdir -p .build
bash tests/setup-protected.sh "$PWD/.build/protected-tools"
set -a
. .build/protected-tools/tools.env
set +a
cargo fetch --locked
```

For the combined check, run:

```sh
cargo xtask qualify protected --output .build/protected-results
```

This runs the full transport inventory before cloning ripgrep or preparing sccache. If client setup
or a compiler check fails, the transport log can still help you diagnose the run. The combined run
has failed. Don't relabel it as a transport-only pass.

<a id="transport-and-roles"></a>

### Check transport and roles

With the [same tools](#exercise-protected-tls-and-unix-access) on Linux x86-64, run:

```sh
cargo xtask qualify transport --output .build/transport-results
```

Check the exit status, `summary.json` and `protected-transport.log`. The runner checks source,
executable and replay identity. It requires a JSON file in `protected/transport/` for every test,
with the test ID and digests of Kuna, nginx and both templates. A failed case can write that file
before its processes retire. Only the live run confirms that every case passed and cleanup
succeeded.

`protected-transport.log` records the test run, not nginx output. The fixture never copies the
shared nginx log into results, even on startup failure. After both processes retire, it checks the
log for fixture credentials and keys. A match fails the run without printing the secret.

Some cases also save `measurements` for timing and byte limits. For example, compare
`saturated_seconds` with `response_bound_seconds` alongside the occupied slots, available credits
and reserved bytes. The JSON omits individual requests, retry counts, bcrypt setup times, paged
inspection size and latency, and the client's status or error on a stalled write. To tell which
allowed status (400 or 502) the proxy returned for chunked input, trace the live case.

This command doesn't prepare `.build/client-fixture` or run any sccache builds. It doesn't qualify
separate OS identities, installation, sustained capacity or whole-build fallback.

To run just the live tests against a previously built Kuna without the outer checks, set the
verified tool paths explicitly:

```sh
export NGINX_BINARY=/absolute/path/to/verified/nginx
export HTPASSWD_BINARY=/absolute/path/to/verified/htpasswd
export OPENSSL_BINARY=/absolute/path/to/verified/openssl
KUNA_ACCESS_RESULTS=.build/protected-access python3 tests/test_protected_access.py -v
```

To diagnose one case with the same provisioned tools, run, for example:

```sh
PYTHONPATH=tests python3 -m unittest test_protected_access.ProtectedAccessTests.test_downstream_disconnect_closes_upstream
```

Only a successful run of the full inventory qualifies the transport. A private relay holds a second
authentication after the upstream has received a first upload's prefix. The upstream must receive
the exact suffix and the first client must get 201 before that decision is released. Stopping the
gateway must suppress progress in the same interval. The relay checks the metadata sent for
verification and observes the four cache slots and one operator slot independently, including a
disconnected client and timed-out decisions. This controls the decision boundary, not bcrypt timing.
Separate real-verifier requests check challenges, roles, rotation and failure.

Independent upstream and file observers check TLS trust, roles/routes, credential stripping,
framing, incomplete transfers, inactivity, disconnects, no retries, explicit downstream closure and
rotation. Two PUTs to the same key both return 502. A Unix relay interrupts the first after Kuna
writes the expected prefix to a private file. The file must disappear without publication. The relay
drops the second reply only after reading Kuna's 201. The complete value must survive on disk and
through an authenticated GET.

Backend saturation uses direct Unix partial uploads so proxy timeouts cannot remove the pressure
before protected inspection. Inspection must finish within two seconds including TLS and bcrypt.
Compare the full Core record and every private upload's bytes across the role checks. After pressure
clears, require a healthy protected PUT and GET.

The [offline controls](../../tests/offline/test_access_config.py) feed the same observer synthetic
replies and change one upload without changing its size. Check the phase log and saved results for
leaks even when inspection fails. These controls don't exercise TLS or measure response time. The
live suite doesn't qualify authentication floods or an installed service.

<a id="released-client-journey"></a>

### Check sccache through the protected gateway

The [full protected command](#exercise-protected-tls-and-unix-access) already runs this phase.
`qualify transport` does not. For a diagnostic rerun, use the same verified nginx, htpasswd and
OpenSSL tools. Follow the
[prepared fixture setup](client-qualification.md#rerun-in-a-prepared-checkout) through the
`SCCACHE_BINARY` export, including the Rust 1.98.0 pin and retained Kuna binary. From that ripgrep
directory, run this **instead** of the plain client command:

```sh
python3 -m kuna_tooling.protected_client --output /absolute/path/to/new-protected-client-results
```

Check for `completed.json` in the new output directory and exit the fixture shell. This rerun
doesn't repeat the transport suite or the outer checks.

If `/tmp` is small, set `TMPDIR` to a writable directory on the build disk. The protected client
uses it for Cargo targets and Kuna stores, keeping Unix sockets and nginx files in a short private
directory under `/tmp`. For the full `cargo xtask qualify protected` command, keep `TMPDIR` short
too. The native Rust tests bind their own Unix sockets under it.

The writer [populates the store](client-qualification.md#test-compiler-caching-with-sccache) through
TLS and Unix sockets. A fresh sccache daemon with the reader credentials and `READ_ONLY` must reuse
every eligible compilation. Adding `--cfg=access_reader_miss` must turn those hits into misses.
Compare the resulting files with a separate uncached build using the same flag.

Check `protected/client/results.json` and `protected/client/reader/results.json` for the usernames,
modes, outputs and counts. Neither reader build may report a cache write. On misses sccache reports
local read-only refusals as `cache_write_errors`. The writer must report none.
`reader-store-observation.json` records the separate check that the populated store still matches
its snapshot after the reader exits.

The [transport tests](#check-transport-and-roles) check inspection on separate instances. The
compiler run doesn't check whether its own server answers operator requests after the builds.

### Check separate local identities

Same-user fixtures cannot establish bypass protection. Use an explicitly authorized disposable
Debian 13 Linux x86-64 guest with actual KVM acceleration and owned ext4 storage. Verify
architecture, publisher image identity, guest SSH host key and transferred artifact digests. Do not
forward an agent or share writable host directories.

Provision distinct non-root `kuna`, `kunaproxy` and `kunaoutside` identities. Only `kunaproxy` joins
`kuna-edge`. The guest administrator creates the root-owned `/etc/kuna-access-qualification` marker.
It records purpose, not permission to test a live host. Transfer only the executables, both
templates (`protected.nginx.conf` and `verifier.conf` side by side) and the standalone observer.
Inside the guest:

```sh
sudo env KUNA_ISOLATED_ACCESS_TEST=1 python3 /opt/kuna-access/test_access_permissions.py \
  --kuna /opt/kuna-access/kuna \
  --nginx /opt/kuna-access/nginx \
  --htpasswd /opt/kuna-access/htpasswd \
  --profile /opt/kuna-access/protected.nginx.conf \
  --output /absolute/path/to/new-permission-results
```

The observer creates no users or services. It runs real authenticated TLS/Unix publication under
separate identities and reads the complete stored envelope/body independently. Outsider connections
to all three sockets and storage reads must fail with `EACCES`. Proxy storage reads must fail while
both backend socket connections succeed. Kernel observations must identify the verifier socket's
peer, no backend or verifier TCP listener and only the two loopback proxy listeners.

For every check, retain command success, full logs and raw observations. Completion follows owned
process retirement. Keep credentials and private keys out of retained artifacts. These checks do not
install a service or resolve the whole-build outage requirement.

<a id="operator-diagnosis-exercise"></a>

### Practice diagnosing resource pressure

With the same explicit nginx and htpasswd tools:

```sh
KUNA_OPERATOR_DIAGNOSIS_RESULTS=.build/operator-diagnosis \
  cargo test --locked --offline --release -p kuna-server protected_operator_diagnosis \
  -- --ignored --test-threads=1
```

`native` explicitly excludes this opt-in case, which fails if nginx is missing. The fixture holds
known pin, cleanup and execution-capacity causes, then inspects during drain while a worker still
owns a setup job. Each complete authenticated response must arrive in under two seconds. The fixture
checks files, charges and settlement independently. Diagnose saved captures A/B/C/D with the
[operator procedure](../protected-access.md#diagnose-storage-and-resource-pressure) before reading
the injected causes. Record which resource is held and what you'd do next. If a page isn't enough to
tell, say which observation is missing. Distinguish a diagnosis made blind from an explanation by
the person who injected the fault. The captures can't change production state.
