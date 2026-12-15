# Configure protected access

For remote access, an nginx gateway terminates TLS and asks a separate nginx verifier to check each
request. The verifier listens only on a private Unix socket. The gateway forwards approved requests
to Kuna over two other Unix sockets: one for data, one for inspection. The backend has no TCP
listener. A reader can't publish, an operator can't read artifacts, and a writer can replace
anything in the cache.

For a foreground instance, start with [storage and sockets](#prepare-storage-and-sockets). For a
systemd trial outside a checkout, start with the [prepared archive](#use-a-prepared-linux-archive).
Use disposable storage and loopback TLS binds first. Provision accounts, certificates and services
or expose a listener only with explicit authorization. The
[standalone quick start](../README.md#start-kuna) doesn't need a proxy.

The reference configuration is Debian 13 x86-64, local ext4 on SSD and nginx 1.26.3. Record the
package and executable digest and recheck affected behavior after updates. See
[Design](DESIGN.md#protected-cache-and-operator-access) for the transport choices and
[service qualification](testing/service-qualification.md#exercise-protected-tls-and-unix-access) for
the tests.

## Prepare storage and sockets

Use a service-owned 0700 store, a service-owned 2750 runtime directory with a dedicated proxy group,
and a private 0700 nginx instance directory owned by the proxy identity. Only the proxy joins the
socket group, not end users. Trusted ancestors and ACLs must prevent outsiders from replacing these
directories or bypassing their permissions. Mode bits alone do not establish cross-identity refusal.

Start the backend with separate data and operator sockets:

```text
kuna STORAGE_DIRECTORY --unix-socket DATA_PATH --operator-socket OPERATOR_PATH
```

Use distinct absolute socket paths. Before writing the marker, the server checks the _opened_ store
directory: it must belong to the effective user and deny all group/other access. Each socket parent
must be a real service-owned directory with the provisioned group, no group write and no access for
others. At bind time, the server creates each socket without replacing an existing entry, checks its
group and sets mode 0660 before serving. Omit the operator socket and inspection competes for the
same connection slots as cache traffic.

Stale endpoints require manual removal. Prove the old process has retired before removing only its
endpoint. Never delete storage behind a live owner.

## Configure nginx

Use a verified nginx build with TLS, `auth_request`, Basic authentication, proxy and `empty_gif`
support. Provision a certificate/key valid for the selected hostname. Inside the private instance
create a new `verifier/` directory, also owned by the proxy identity, mode 0700. Copy
[`config/protected.nginx.conf`](../config/protected.nginx.conf) to `nginx.conf` and
[`config/verifier.conf`](../config/verifier.conf) to `verifier/nginx.conf`. Replace the literal
`@@PLACEHOLDER@@` values, not nginx's `$request_uri` or other runtime variables:

| Placeholder                                              | Value                                                                                                     |
| -------------------------------------------------------- | --------------------------------------------------------------------------------------------------------- |
| `CERTIFICATE`, `PRIVATE_KEY`                             | Absolute PEM certificate chain and private-key paths                                                      |
| `CACHE_BIND`, `CACHE_PORT`                               | Explicit cache listener address and port                                                                  |
| `OPERATOR_BIND`, `OPERATOR_PORT`                         | Separate operator listener, normally loopback or private management access                                |
| `UPSTREAM_SOCKET`, `OPERATOR_SOCKET`                     | Kuna's distinct absolute data and operator socket paths                                                   |
| `CHECK_SOCKET`                                           | Same absolute path to `verifier/check.sock` in both configurations, outside the backend runtime directory |
| `CACHE_ACCOUNTS`, `WRITER_ACCOUNTS`, `OPERATOR_ACCOUNTS` | Absolute paths to private hashed password files                                                           |

Inside that private instance directory, use Apache `htpasswd` to create the account files. These
commands prompt, keeping passwords out of argv. Use unique high-entropy passwords within bcrypt's
72-byte limit. Cost 12 is the selected profile input, not a qualified authentication throughput:

```sh
umask 077
htpasswd -cB -C 12 writers.htpasswd writer
cp writers.htpasswd cache.htpasswd
htpasswd -B -C 12 cache.htpasswd reader
htpasswd -cB -C 12 operators.htpasswd operator
```

The proxy identity owns these files and its TLS key. Every writer must appear in both writer and
cache account files. **Trust every writer:** it can replace any cache entry, including another
writer's artifact. A correct stored-byte checksum cannot establish artifact applicability.

**Keep the verifier directory private.** nginx sets the socket mode to 0666 after binding. Check
trusted ancestors and ACLs, exclude competing launchers and unset `NGINX` to prevent inherited
listeners. Before even testing the config, require `verifier/check.sock` to be absent, including any
dangling symlink. `nginx -t` can succeed with an occupied name. Never remove an unknown entry.

For foreground use, run each process as the proxy identity, with `umask 077`. Start the verifier
first, using the same executable for validation and service:

```sh
unset NGINX
nginx -e stderr -p /absolute/instance/verifier/ -c nginx.conf -t &&
  nginx -e stderr -p /absolute/instance/verifier/ -c nginx.conf
```

Leave it running. In another terminal under the same identity, require the new listener to challenge
an anonymous request with HTTP 401 and `WWW-Authenticate: Basic realm="Kuna cache"` before starting
the gateway:

```sh
unset NGINX
curl --disable --no-netrc --max-time 2 --unix-socket /absolute/instance/verifier/check.sock \
  -sS -D - -o /dev/null http://localhost/cache
# Only after checking the response:
nginx -e stderr -p /absolute/instance/ -c nginx.conf -t &&
  nginx -e stderr -p /absolute/instance/ -c nginx.conf
```

Keep both processes in the foreground without a supervisor inside nginx or hot reload. The
[gateway limits](DESIGN.md#protected-cache-and-operator-access) reserve one operator check, not CPU.
If a process fails, stop its counterpart. An unavailable verifier can produce HTTP 500 or a closed
connection, never anonymous fallback.

For credential rotation, stop and reap the gateway then the verifier. Confirm the socket is gone,
regenerate the affected files while preserving writers in both cache files, validate and restart.
This interrupts clients. It does not roll back issued writes or make a lost PUT reply safe to retry.
Keep credentials out of source, URLs, command arguments, logs and captures.

## Connect clients and operators

Readers can GET/PROPFIND. Only trusted writers can PUT/MKCOL, and authorized MKCOL still receives
Kuna's 405. Operators can only request `GET /_inspect` and `GET /_inspect?slot=N` on their separate
listener. There is no anonymous fallback or `/_ready` exception. Follow the
[sccache guide](sccache.md#use-the-protected-gateway) for client credentials and read-only behavior.
Keep certificate verification enabled.

For inspection, use a trusted CA, private netrc file and whole-request deadline:

```sh
curl --silent --show-error --fail --connect-timeout 1 --max-time 3 \
  --cacert /private/ca.pem --netrc-file /private/operator.netrc \
  https://127.0.0.1:9443/_inspect
```

Replace the address and paths for the provisioned instance. The netrc file contains the operator
principal and password and must deny group/other access. A nonzero exit means unavailable or
refused, not a healthy empty capture. HTTP 200 means complete inspection, not necessarily readiness.

Read `readiness`, `data_admission_open`, `close_debt` and `operator`. The
[readiness reference](DESIGN.md#readiness) defines their limits. Check schema version, process and
event positions before combining pages. Each `?slot=N` request is a separate observation.

## Diagnose pressure

Start with readiness, then distinguish the resources rather than treating every 507 as disk full:

| Observation                                                                                | Interpretation and next action                                                                                                                                                       |
| ------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Retired entries have nonzero `reader_count`, with pins in `core.readers`                   | Old readers still retain storage. Let them finish or investigate slow consumers. Namespace/close owners explain pending work. Disconnect alone does not prove physical closure.      |
| Garbage remains charged in `stored_bytes`, with issued `cleanup` or recurring I/O failures | Cleanup has not settled. Check permissions, physical device space and filesystem health if progress does not resume. Do not delete owned files manually.                             |
| `engine.available` is zero, with preparing, queued, executing or unapplied operations      | Execution credits are retained. Stop adding pressure and investigate the storage path. More connections do not create credits. Held returns can precede owner-applied notifications. |

Compare successive captures to see whether work is moving. An open pin is normal during a GET, and
one page can't rule out owners in other slots. If the probe times out, the service is unavailable to
that probe. That alone doesn't diagnose a disk failure or justify a restart or file removal.

## Use a prepared Linux archive

The archive is for a [disposable installation trial](#start-inspect-and-stop). It contains
`bin/kuna`, both nginx templates, backend, verifier and gateway units, optional boot files, a
capacity file with no preset values, and the source snapshot and dependency notices. `build.json`
identifies the inputs and executable by SHA-256, along with the package version, Git revision and
delta, compiler, target and flags. A release build requires a clean revision. `runtime.txt` lists
the ELF interpreter, shared libraries and required symbol versions.

Configuration paths below are relative to `source/` in the archive. The docs remain in
`source/docs/`. Supply nginx, certificates, passwords and any client separately. The
[installed-package test](testing/service-qualification.md#check-an-installed-archive) exercises this
layout in a separately authorized fresh guest. Archive assembly alone doesn't qualify the installed
service.

The CPU target is LLVM's `x86-64`, not `native` or x86-64-v2/v3/v4. Check libc and symbol
requirements against the destination. The access profile uses Debian 13, nginx 1.26.3, OpenSSL 3 and
bcrypt cost 12. Record the actual installed versions and hashes.

### Verify and unpack

Obtain the archive and its outer `SHA256SUMS` through a trusted channel. Checksums detect changed
bytes, not publisher authenticity. In a new staging directory owned by you:

```sh
sha256sum --check SHA256SUMS
mkdir unpacked
tar --extract --gzip --file kuna-linux-x86_64.tar.gz --directory unpacked \
  --no-same-owner --no-same-permissions
cd unpacked/kuna-linux-x86_64
sha256sum --check SHA256SUMS
sha256sum bin/kuna
```

Every check must pass. Compare the executable digest with `build.json` and retain the outer archive
digest as the release-directory identity. Extraction is not installation. Inspect the source and
configuration before granting the package administrative authority.

### Prepare an owned layout

For a separately authorized installation trial, use this layout. Trusted ancestors must not be
writable by clients. Refuse a pre-existing path, identity or unit unless its ownership by this
installation has been established. Do not fix a conflict with recursive chown, deletion or a
permissive mode. Do not point this trial at valuable data.

| Path                                                                              | Owner and mode                                  | Purpose                                                                                               |
| --------------------------------------------------------------------------------- | ----------------------------------------------- | ----------------------------------------------------------------------------------------------------- |
| `/opt/kuna/releases/ARCHIVE_SHA256/`                                              | root, directories 0755, nonwritable by services | Verified archive contents. `bin/kuna` is 0755.                                                        |
| `/opt/kuna/current`                                                               | root-owned symlink                              | Selects one immutable release directory.                                                              |
| `/etc/kuna/`                                                                      | root, 0755                                      | Administrator-owned configuration parent.                                                             |
| `/etc/kuna/capacity.env`                                                          | root, 0644                                      | Explicit numerical settings, no secrets.                                                              |
| `/etc/kuna/proxy/`                                                                | `kunaproxy:kuna-edge`, 0700                     | Rendered nginx configuration, private key, account files, PID and temp files. Private files are 0600. |
| `/var/lib/kuna/`                                                                  | `kuna`, 0700                                    | Persistent cache, separate from releases and configuration.                                           |
| `/run/kuna/`                                                                      | `kuna:kuna-edge`, 2750                          | Only `data.sock` and `operator.sock`, each 0660. Recreate explicitly after reboot.                    |
| `/etc/kuna/proxy/verifier/`                                                       | `kunaproxy:kuna-edge`, 0700                     | Separate `nginx.conf`, PID and temporary paths. Contains the private `check.sock` during service.     |
| `/etc/systemd/system/kuna.service`, `kuna-verifier.service`, `kuna-proxy.service` | root, 0644                                      | Administrator-installed copies of the templates.                                                      |

Provision distinct non-root service identities `kuna` and `kunaproxy`, without interactive logins.
Only the proxy joins `kuna-edge`, apart from Kuna's service process using that socket group. End
users never join it. Provision storage and runtime paths as real directories with the table's
ownership and modes. Inspect ACLs and ancestors too. The units intentionally do not use
`StateDirectory=`, `RuntimeDirectory=` or cleanup hooks: those can change existing ownership or
remove endpoints. A missing runtime directory or stale socket fails startup instead of silently
repairing an unproven owner.

On a fresh authorized guest, provision the identities and directories explicitly:

```sh
(
set -eu
for path in /var/lib/kuna /run/kuna /etc/kuna /opt/kuna; do
  test ! -e "$path"
  test ! -L "$path"
done
sudo groupadd --system kuna-edge
sudo useradd --system --no-create-home --shell /usr/sbin/nologin kuna
sudo useradd --system --no-create-home --shell /usr/sbin/nologin kunaproxy
sudo usermod -a -G kuna-edge kunaproxy
sudo install -d -o kuna -g kuna -m 0700 /var/lib/kuna
sudo install -d -o kuna -g kuna-edge -m 2750 /run/kuna
sudo install -d -o root -g root -m 0755 /etc/kuna /opt/kuna /opt/kuna/releases
sudo install -d -o kunaproxy -g kuna-edge -m 0700 /etc/kuna/proxy /etc/kuna/proxy/verifier
)
```

From the verified unpacked archive root, select its **outer** archive digest and copy it into a new
release directory. Replace `ARCHIVE_SHA256` with the recorded 64-character digest:

```sh
release=/opt/kuna/releases/ARCHIVE_SHA256
(
set -eu
sudo mkdir "$release"
sudo cp -R . "$release/"
sudo chown -R root:root "$release"
sudo find "$release" -type d -exec chmod 0755 {} +
sudo find "$release" -type f -exec chmod 0644 {} +
sudo chmod 0755 "$release/bin/kuna"
sudo ln -s "$release" /opt/kuna/current
)
```

These mode changes apply only to the new verified release, never storage or an existing conflicting
tree. They also remove dependence on the archive builder's umask. Keep storage, credentials and
rendered settings outside the release so replacement cannot overwrite them.

Copy `config/capacity.env.example` to `/etc/kuna/capacity.env`. Replace all three `SELECT_...`
values with positive decimal integers chosen for the trial. They are not suggested defaults. Logical
bytes include envelopes, upload reservations, old pinned values and cleanup. They are not filesystem
headroom. Core pool bytes are not process RAM. Record the effective settings. Use the
[trial settings](#start-inspect-and-stop) to reproduce the installed workload. An unchanged template
or an absent file must fail before recovery.

Render both templates under `/etc/kuna/proxy/` using the [placeholder table](#configure-nginx). Use
`/etc/kuna/proxy/verifier/check.sock` in both, and `/run/kuna/data.sock` and
`/run/kuna/operator.sock` for the upstreams. Keep both TLS binds explicitly on loopback for the
initial trial. Provision the certificate/key and account files using the existing procedure.
Preserve the profile's framing, connection closure, streaming and no-retry settings. Its existing
numerical proxy limits are component inputs, not measured package capacity.

Both nginx units expect the separately verified executable at `/usr/sbin/nginx`. Adjust validation
and startup in both units together if needed, recording the changed digests. The verifier unit also
requires Debian's `/usr/bin/python3` and the selected release's read-only
`config/check_verifier.py`. The units assume systemd with `Type=exec` support. Their contracts
follow systemd's [service](https://www.freedesktop.org/software/systemd/man/systemd.service.html)
and [execution](https://www.freedesktop.org/software/systemd/man/systemd.exec.html) documentation.
Install the local copies only with explicit administrative permission, then validate them:

```sh
sudo install -o root -g root -m 0644 config/kuna.service config/kuna-verifier.service \
  config/kuna-proxy.service /etc/systemd/system/
sudo systemd-analyze verify /etc/systemd/system/kuna.service \
  /etc/systemd/system/kuna-verifier.service /etc/systemd/system/kuna-proxy.service
```

Keep service enablement at boot off for this trial. The runtime directory is provisioned manually.
None of the manual units requires the optional boot files. Start the gateway, not the static
verifier unit. The gateway pulls it in and waits for the private challenge check.

### Start, inspect and stop

This checkout-free trial stores known bytes. It does not demonstrate useful application reuse. After
the layout, certificate and account provisioning above, write the settings from the
[installed capacity trial](testing/service-qualification.md#installed-artifact-trial) to
`/etc/kuna/capacity.env` as root, mode 0644:

```text
KUNA_ENTRIES_MAX=256
KUNA_DISK_BYTES_MAX=1073741824
KUNA_CORE_POOL_BYTES_MAX=67108864
```

Keep at least 1 GiB of physical space and 1,000 free inodes **in addition to** what the trial
consumes. The 1 GiB logical limit does not reserve this headroom. Render the proxy's data and
operator listeners on `127.0.0.1:18443` and `127.0.0.1:19443`, respectively. From the archive's
`source/` directory, use the earlier configuration procedure to prepare its private files. Run nginx
validation as `kunaproxy`, with its provisioned socket group. Then start the installed units:

```sh
sudo systemctl daemon-reload
sudo systemctl start kuna.service
sudo systemctl start kuna-proxy.service
```

`Type=exec` means the executable was invoked, not that recovery completed or the cache is ready. Use
the bounded authenticated [inspection command](#connect-clients-and-operators) and check `readiness`
and `data_admission_open`. Do not substitute `systemctl is-active` or an HTTP 200 for readiness. For
a byte check, create three private netrc files in an administrator-owned trial directory, one for
each principal. Each file contains `machine 127.0.0.1 login ROLE password PASSWORD`, with its
provisioned role and password. Use an editor without putting passwords in shell commands or history.
Set each file to 0600. Keep operator credentials separate from cache credentials. In the following
commands, replace `/private/trial` with that directory and place the trusted CA at `ca.pem`. No TLS
verification is bypassed:

```sh
umask 077
printf 'Kuna byte-storage trial\n' > expected.bin
key=$(printf 'a%.0s' $(seq 1 64))
data="https://127.0.0.1:18443/rust-ci/v1/a/a/a/$key"
operator=https://127.0.0.1:19443/_inspect
curl --silent --show-error --fail --connect-timeout 1 --max-time 3 \
  --cacert /private/trial/ca.pem --netrc-file /private/trial/writer.netrc \
  --upload-file expected.bin "$data"
curl --silent --show-error --fail --connect-timeout 1 --max-time 3 \
  --cacert /private/trial/ca.pem --netrc-file /private/trial/reader.netrc \
  --output actual.bin "$data"
cmp expected.bin actual.bin
curl --silent --show-error --fail --connect-timeout 1 --max-time 3 \
  --cacert /private/trial/ca.pem --netrc-file /private/trial/operator.netrc "$operator"
```

Expect `cmp` to succeed and inspection to report `readiness: "ready"` and
`data_admission_open: true`. Also try the **operator** URL three ways: anonymously, as a reader and
as a writer. Then repeat the GET and PUT on the **data** URL with the operator credentials. All five
attempts must return HTTP 401. Omit `--fail` for these expected refusals and use
`--output /dev/null --write-out '%{http_code}'`. For anonymous access, put `--disable` first after
`curl` and use `--no-netrc` instead of a netrc file so curl cannot load ambient credentials. Writer
access to `/_inspect` on the **data** listener and operator access to a cache target on the operator
listener must return 404. Those route checks are not substitutes for the five credential refusals.

To replace the value, write different known bytes to `expected.bin` (for example,
`printf 'second version\n' > expected.bin`). Repeat the PUT, GET and `cmp` above, stopping on any
error. Keep this second expected file. After the restart and same-artifact replacement below, repeat
**only** GET and `cmp`. A PUT after restart would repopulate the very value you're checking for
retention. These steps check stored bytes, not application reuse.

For a controlled stop, stop the gateway before the verifier and Kuna:

```sh
sudo systemctl stop kuna-proxy.service
sudo systemctl stop kuna-verifier.service
sudo systemctl stop kuna.service
```

**A service stop interrupts the backend.** Signals don't initiate the drain used for recoverable
driver errors. The next start verifies the store, and stopping doesn't tell a client whether its
last PUT succeeded. No unit restarts automatically. Forced timeout escalation is disabled, so a
permanently blocked syscall can leave a stop pending indefinitely. Until the processes are gone,
don't switch the release symlink, clear sockets or touch storage.

Before restarting, exclude other launches. Verify that all three units are inactive or failed with
no main PID, their old control groups and descendants are empty or gone, and no independent process
owns the store or either endpoint. A stop request, timeout or failed connection doesn't prove
retirement. nginx normally removes its own socket on clean shutdown. A crash can leave `check.sock`
on disk even across reboot. If it remains, apply the same ownership checks below to that name in its
private directory. Inspect the whole runtime directory before unlinking anything. Match each
remaining name to the socket this invocation created, for example by its device and inode recorded
while the listener owned it, under exclusive control of the directory. A familiar name, socket type
and owner alone aren't proof. If either identity is uncertain or there's an unexpected entry, leave
everything in place and investigate. Otherwise remove only the proven retired sockets, keeping other
launches excluded through restart. For a manual installation, recreate the absent directory after
reboot with the specified ownership and mode. Repeat start and the protected readiness observation.

### Opt in for the next boot

**The 0.1.0 release does not include the boot units.** Use its manual startup procedure. For an
archive that includes the optional units and verifier, start with a working manual installation,
trusted `/run` and exclusive control of the service identities. The
[installed boot trial](testing/service-qualification.md#check-installed-boot) identifies the tested
archive. Record a successful protected PUT and GET and keep the expected bytes and trusted CA
outside `/run`. The drop-in requires Debian's `/usr/bin/python3` and the read-only verifier in the
selected release. Do not copy it into the service-owned runtime directory.

From the verified archive's `source/`, install the optional units as root. First check that no
existing preparer, drop-in or enablement belongs to another installation. The following commands
assume both optional destination paths are new. Do not merge with unknown overrides. Keep the vendor
nginx service disabled and masked. Do not enable a separate backend start or use `--now`:

```sh
(
set -eu
sudo mkdir -m 0755 /etc/systemd/system/kuna.service.d
sudo install -o root -g root -m 0644 config/kuna.service.d/boot.conf /etc/systemd/system/kuna.service.d/
sudo install -o root -g root -m 0644 config/kuna-prepare.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemd-analyze verify kuna-prepare.service kuna.service kuna-verifier.service kuna-proxy.service
sudo systemctl enable kuna-prepare.service kuna-proxy.service
)
```

This selects the **next boot**. Do not start the preparer against the current `/run/kuna`. After a
separately authorized normal reboot, check protected readiness and repeat only the reader GET and
byte comparison. If preparation or startup failed, inspect all four units and the remaining names.
Don't clear a conflict or start a fallback. For same-boot restarts leave the preparer active and
follow the retirement procedure above. The backend requires an empty directory on every opted-in
start.

To return to manual operation, first stop the gateway, verifier and backend and prove retirement as
above. Disable `kuna-proxy.service` and `kuna-prepare.service`, then stop the preparer. It has no
removal hook. Remove only the two verified optional files you installed, `rmdir` the drop-in
directory if empty, and run `systemctl daemon-reload`. This neither clears socket names nor removes
the store.

### Replace, recover and remove

Verify and stage a replacement in a new immutable release directory before stopping anything. Retain
the previous archive, effective configuration and hashes. Stop and prove retirement as above. With
all three processes gone, select the new release using a temporary root-owned symlink in `/opt/kuna`
and an atomic same-directory rename over `current`. Never overwrite a running executable in place.
Keep `/var/lib/kuna`, identities, credentials and capacity settings unchanged. Clear only the proven
retired endpoints, start and check protected readiness, then run the selected client's checks.

If verification or staging fails, leave `current` alone. If startup fails, inspect configuration,
ownership, storage and the retained logs. Don't delete the store, create a marker by hand,
recursively change permissions or automatically start a fallback binary. Recovery may already have
removed recognized private, corrupt or excess files. Switching `current` back can't undo that.

The current retained format is `KUNA0001`, with eager body verification. It is not a frozen public
interchange format. The first package has no older public upgrade baseline. There is no downgrade or
migration guarantee. Do not start an older binary against a newer store without an explicit
compatibility result. If compatibility is unknown, keep the old store untouched and use a newly
provisioned empty directory under a separately selected configuration. Shrinking capacity can lose
recognized entries or refuse recovery. Clients must tolerate cache loss, and power-loss durability
is not promised.

**Removal keeps `/var/lib/kuna` and its owner by default.** Deleting retained data requires a
separate explicit request naming that directory.

1. If opted in, first return to manual operation as described above. Stop the three service units
   and confirm retirement. Disable these units if previously enabled, remove their
   administrator-installed unit files and reload systemd.
2. Check that `current` and each release directory belong to this installation before removing them.
   Account for both backend sockets and the verifier socket as above. Use `rmdir /run/kuna` only if
   empty.
3. Remove this instance's rendered configuration, account files, keys and capacity file, then the
   empty configuration directories. Don't recursively delete a parent with unknown contents. If
   keeping configuration for a reinstall, protect the credentials.
4. Retire an identity only after checking that no retained store or other resource still uses it.
