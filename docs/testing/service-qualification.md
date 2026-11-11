# Service qualification

These checks exercise supplied executables, protected access and installed archives. Choose the
required checks with the [testing guide](../TESTING.md#required-checks-for-a-change). Run checkout
commands from the repository root after [setup](../DEVELOPMENT.md#setup). Guest commands use the
transferred artifacts named in their procedures.

- [Test a supplied executable](#test-an-existing-binary) without rebuilding it.
- [Check an installed archive](#check-an-installed-archive) in a separately authorized fresh guest.
- [Exercise protected access](#exercise-protected-tls-and-unix-access), including transport, client
  and separate-identity observations.
- Use the [operator diagnosis exercise](#operator-diagnosis-exercise) only when explicitly selected.

## Test an existing binary

With Python 3.10+ and this test harness, test the supplied executable without rebuilding it:

```sh
python3 tests/test_server.py --binary /absolute/path/to/kuna
```

Record SHA-256, source identity, compiler, OS and result. A Linux run keeps one executable for
native, client and benchmark checks. For the
[prepared archive](../DEVELOPMENT.md#prepare-a-linux-archive), verify its outer checksum, extract
into a new owned staging directory, verify the inner checksums and pass that exact `bin/kuna` to
this command. Compare its digest with `build.json` and independently compare the archived
configuration/source inventory with the submitted inputs. Exercise a custom `CARGO_TARGET_DIR`,
explicit CPU flags and refusal to reuse an existing output directory when the assembly route
changes. Packaging units cover command selection and path rules. These observations prove assembly
and executable behavior, not systemd or installed permissions.

Installation needs a separately authorized disposable environment and the actual package being
qualified, not a fresh build. Use the maintained check below for the service templates and manual
endpoint retirement procedure. Selected-client and useful-capacity requirements remain unchanged.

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
installs that archive without rebuilding. Trial-only capacity is 32 entries, 16 MiB logical bytes
and an 8 MiB Core-pool ceiling, not defaults or process-RAM limits. It reuses the standalone
permission observer's certificate issuer and kernel probes.

Live observations cover authenticated PUT/GET and independently read physical bytes, all three
operator credential refusals, separate cross-listener route rejection, filesystem/socket bypass
negatives, process identities and listener bounds. The real service-manager sequence checks
readiness, inspection under occupied data slots, stop/restart, process interruption/recovery,
invalid settings and ownership, a foreign endpoint, unavailable storage, failed replacement EXEC,
same-artifact replacement and storage-preserving removal. Systemd static verification alone is not
lifecycle evidence.

Success follows retirement of the owned services. Failure retains the installation for diagnosis,
never repairs an unknown installation or deletes storage. A stop timeout leaves retirement
unresolved. The guest supervisor must independently establish final VM retirement and retain its
state/evidence. Never rerun this fresh-install check on its failed layout. This does not establish
older-version upgrade/downgrade, boot enablement, useful capacity, selected-client reuse, power-loss
durability or cancellation of a permanently blocked syscall. Signals interrupt Kuna, not initiate a
graceful drain.

### First verified compiler reuse

The installed adoption target is verified compiler reuse within five minutes on a prepared machine.
Time from download/configuration and client wiring through population and a clean-rebuild hit with
independently correct output. Record compiler/dependency provisioning and authorization waits
separately. A source-built loopback trial does not establish this installed journey.

## Exercise protected TLS and Unix access

Access-boundary changes require `ci`, `native`, independent review and the three checks below:
transport/roles, the released-client journey and separate local identities. The optional diagnosis
exercise is separate. These are maintained procedures, not a declaration that a run passed.

The [transport rationale](../DESIGN.md#proxy-transport-choices) explains the nginx selection and
connection policy.

Use explicitly provisioned and verified nginx 1.26.3, `htpasswd` and OpenSSL 3, with bcrypt cost 12.
The separate-identity Linux reference uses Debian's signed `nginx 1.26.3-3+deb13u10` package. The
unprivileged hosted lane builds checksum-pinned upstream nginx and extracts authenticated Ubuntu
packages for htpasswd without installing them. `ci` checks rendering and redaction offline. Neither
ordinary gate installs a proxy or treats skipped tests as qualification.

On a fresh Ubuntu 24.04 checkout with its compiler, OpenSSL 3 and development libraries, prepare a
new owned tool directory and run the complete same-user transport/client composition:

```sh
mkdir -p .build
bash tests/setup-protected.sh "$PWD/.build/protected-tools"
set -a
. .build/protected-tools/tools.env
set +a
cargo xtask qualify protected --output .build/protected-results
```

The command keeps the existing source/binary identity checks, live client expectations and physical
transport observers. It does not run the separately authorized local-identity guest checks.

### Transport and roles

```sh
export NGINX_BINARY=/absolute/path/to/verified/nginx
export HTPASSWD_BINARY=/absolute/path/to/verified/htpasswd
export OPENSSL_BINARY=/absolute/path/to/verified/openssl
KUNA_ACCESS_RESULTS=.build/protected-access python3 tests/test_protected_access.py -v
```

Independent upstream and file observers check TLS trust, roles/routes, credential stripping,
framing, incomplete transfers, inactivity, disconnects, no retries, explicit downstream closure and
rotation. Backend saturation uses direct Unix partial uploads so proxy timeouts cannot remove the
pressure before protected inspection. It requires inspection within two seconds including TLS and
bcrypt, unchanged physical private bytes and healthy protected PUT/GET after pressure clears. This
is not authentication-flood or installed-service qualification.

### Released-client journey

First prepare the pinned fixture through
[Linux `qualify client`](../TESTING.md#run-linux-qualification). Then run from the repository root:

```sh
repo=$PWD
export KUNA_SOURCE_MANIFEST=/absolute/path/to/qualification-results/source-sha256.txt
cd .build/client-fixture
export PYTHONPATH="$repo/tests"
export SCCACHE_BINARY="$PWD/.cache-client-tools/sccache-v0.18.0-x86_64-unknown-linux-musl/sccache"
python3 -m kuna_tooling.protected_client --output /absolute/path/to/new-protected-client-results
```

The journey keeps the pinned compiler, roots, flags and independent uncached output controls. Writer
population, warm reuse and restart must work through TLS/Unix. Reader warm hits and cold misses must
leave stored bytes unchanged with zero cache writes. sccache reports local read-only write refusals
on cold misses as `cache_write_errors`, unlike writer builds, which require zero write errors.

### Check separate local identities

Same-user fixtures cannot establish bypass protection. Use an explicitly authorized disposable
Debian 13 Linux x86-64 guest with actual KVM acceleration and owned ext4 storage. Verify
architecture, publisher image identity, guest SSH host key and transferred artifact digests. Do not
forward an agent or share writable host directories.

Provision distinct non-root `kuna`, `kunaproxy` and `kunaoutside` identities. Only `kunaproxy` joins
`kuna-edge`. The guest administrator creates the root-owned `/etc/kuna-access-qualification` marker.
It records purpose, not permission to test a live host. Transfer only the executables, profile and
standalone observer. Inside the guest:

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
to both sockets and storage reads must fail with `EACCES`. Proxy storage reads must fail while both
proxy socket connections succeed. Kernel descriptor observations must show no backend TCP listener
and only the two loopback proxy listeners.

For every check, retain command success, full logs and raw observations. Completion follows owned
process retirement. Keep credentials and private keys out of retained artifacts. These checks do not
install a service or resolve the whole-build outage requirement.

### Operator diagnosis exercise

With the same explicit nginx and htpasswd tools:

```sh
KUNA_OPERATOR_DIAGNOSIS_RESULTS=.build/operator-diagnosis \
  cargo test --locked --offline --release -p kuna-server protected_operator_diagnosis \
  -- --ignored --test-threads=1
```

`native` explicitly excludes this opt-in case, which fails if nginx is missing. The fixture holds
known pin, cleanup and execution-capacity causes and independently checks files, charges and healthy
settlement. Diagnose saved captures A/B/C with the
[operator procedure](../protected-access.md#diagnose-pressure) before reading the injected causes.
Record the proposed action or truthful limitation. Distinguish author interpretation from
independent diagnosis. Captures are read-only evidence, not production fault controls.
