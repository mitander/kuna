# Configure protected access

> [!IMPORTANT]
> Downloaded the [published 0.1.0 archive](releases/0.1.0.md)? Follow its bundled guide or the
> [guide at the release tag](https://github.com/mitander/kuna/blob/v0.1.0/docs/protected-access.md#use-a-prepared-linux-archive).
> That archive has neither the separate nginx verifier nor the optional boot units described here.

The nginx gateway terminates TLS. A separate nginx process checks credentials over a private Unix
socket. The gateway forwards approved requests over two more Unix sockets, one for data and one for
inspection. The backend has no TCP listener in this configuration.

- **Foreground:** [prepare storage and sockets](#prepare-storage-and-sockets), then
  [configure nginx](#configure-nginx).
- **systemd:** [verify and install a matching archive](#use-a-prepared-linux-archive).
- **Running service:** [check readiness](#connect-clients-and-operators),
  [diagnose resource pressure](#diagnose-storage-and-resource-pressure) or
  [stop and restart](#stop-and-restart).

Start with disposable storage and loopback TLS. Provision accounts, certificates and services or
expose a listener only with explicit authorization. A [local trial](../README.md#start-kuna) needs
no proxy.

The reference system uses Debian 13 x86-64, local ext4 on SSD and nginx 1.26.3. Record package and
executable digests and
[recheck affected behavior](testing/service-qualification.md#exercise-protected-tls-and-unix-access)
after updates. [Design](DESIGN.md#protected-cache-and-operator-access) explains the transport
choices.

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

### Start the foreground processes

For [systemd](#prepare-directories-accounts-and-systemd-units), use the units instead. Otherwise run
both processes as the proxy identity with `umask 077`. Start the verifier first, using the same
executable for validation and service:

```sh
unset NGINX
nginx -e stderr -p /absolute/instance/verifier/ -c nginx.conf -t &&
  nginx -e stderr -p /absolute/instance/verifier/ -c nginx.conf
```

Leave it running. In another terminal under the same identity, require the new listener to challenge
an anonymous request:

```sh
unset NGINX
curl --disable --no-netrc --max-time 2 --unix-socket /absolute/instance/verifier/check.sock \
  -sS -D - -o /dev/null http://localhost/cache
```

Only after receiving HTTP 401 with `WWW-Authenticate: Basic realm="Kuna cache"`, start the gateway
in that terminal:

```sh
nginx -e stderr -p /absolute/instance/ -c nginx.conf -t &&
  nginx -e stderr -p /absolute/instance/ -c nginx.conf
```

Keep both processes in the foreground without a supervisor inside nginx or hot reload. The
[gateway limits](DESIGN.md#protected-cache-and-operator-access) reserve one operator check, not CPU.
If a process fails, stop its counterpart. An unavailable verifier can produce HTTP 500 or a closed
connection, never anonymous fallback.

### Rotate credentials

Stop and reap the gateway, then the verifier. Confirm the socket is gone, regenerate the affected
files while preserving writers in both cache files, validate and restart. This interrupts clients.
It does not roll back issued writes or make a lost PUT reply safe to retry. Keep credentials out of
source, URLs, command arguments, logs and captures.

## Connect clients and operators

| Role     | TLS listener | Allowed requests                                                       |
| -------- | ------------ | ---------------------------------------------------------------------- |
| Reader   | Cache        | GET and PROPFIND                                                       |
| Writer   | Cache        | Reader requests plus PUT and MKCOL. The backend returns 405 for MKCOL. |
| Operator | Operator     | `GET /_inspect` and `GET /_inspect?slot=N` only                        |

Keep certificate verification enabled. There's no anonymous fallback or `/_ready` endpoint. See
[client behavior](client.md) or
[sccache credentials and read-only mode](sccache.md#use-the-protected-gateway).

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

<a id="diagnose-pressure"></a>

## Diagnose storage and resource pressure

A 507 doesn't necessarily mean the disk is full. Check [readiness](DESIGN.md#readiness) and compare
successive `/_inspect` responses. On the [local server](../README.md#start-kuna), use
`curl -fsS http://127.0.0.1:8080/_inspect`. For a shared cache, use the operator command above.

| Observation                                          | What to check                                                                                                                                                  |
| ---------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| The new body plus 48 bytes exceeds the logical limit | No amount of eviction can make it fit. Check the [configured limits](configuration.md#capacity).                                                               |
| Retired entries have a nonzero `reader_count`        | Check `core.readers` for slow consumers. [Both versions count](DESIGN.md#replacement-with-an-active-reader) until the old file closes and its pin is released. |
| Garbage stays charged in `stored_bytes`              | Look for pending `cleanup` or repeated I/O failures. Check permissions, free space and filesystem health. Don't delete files manually.                         |
| `engine.available` is zero                           | All operation credits are held. Reduce load and check for stalled storage or results awaiting application. More connections won't free credits.                |

A pin during a GET is normal. One page can't rule out owners in other slots. A probe timeout alone
doesn't diagnose disk failure or justify a restart. For a gateway timeout, see
[what a PUT 504 tells you](testing/measurements.md#diagnose-a-put-timeout).

## Use a prepared Linux archive

Use the guide in your archive's `source/docs/`. A development build can report the same version as
[the published release](releases/0.1.0.md) but require different units. This procedure assumes both
nginx templates and the backend, verifier and gateway units. Boot files are optional.

Use a disposable host. Supply nginx, certificates, passwords and clients separately. The
[installed-package test](testing/service-qualification.md#check-an-installed-archive) uses Debian
13, nginx 1.26.3, OpenSSL 3 and bcrypt cost 12. Record actual versions and hashes.

- `build.json` identifies the source, Git delta, compiler, flags and executable digest. A release
  build requires a clean revision.
- `runtime.txt` lists the ELF interpreter, shared libraries and symbol versions. Check them against
  the destination. The CPU target is baseline `x86-64`, not `native` or x86-64-v2/v3/v4.
- Configuration paths below are relative to `source/`. The capacity template has no preset limits.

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

<a id="prepare-an-owned-layout"></a>

### Prepare directories, accounts and systemd units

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

From the unpacked archive's `source/` directory, copy `config/capacity.env.example` to
`/etc/kuna/capacity.env`. Replace all three `SELECT_...` values with positive decimal integers
chosen for the trial. They are not suggested defaults.
[Size the store](configuration.md#size-a-store) for uploads and overlapping versions as well as
retained files. Core pool bytes aren't a limit on process RAM. Record the effective settings. Use
the [trial settings](#start-and-verify-the-service) to reproduce the installed workload. An
unchanged template or an absent file must fail before recovery.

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

<a id="start-inspect-and-stop"></a>

### Start and verify the service

This checkout-free trial stores known bytes. It does not demonstrate useful application reuse. After
the layout, certificate and account provisioning above, write the settings from the
[installed capacity trial](testing/service-qualification.md#loopback-and-two-host-trial-results) to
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

`Type=exec` confirms launch, not recovery. Use the
[inspection command](#connect-clients-and-operators) on port **19443**. Check `readiness` and
`data_admission_open`, not just `systemctl is-active` or a 200.

In a private administrator-owned trial directory, prepare `ca.pem` and three mode-0600 netrc files:
`writer.netrc`, `reader.netrc` and `operator.netrc`. Each contains
`machine 127.0.0.1 login ROLE password PASSWORD` with that principal's credentials. Use an editor,
not shell commands or history. Replace `/private/trial` below with that directory. Run from a fresh
working directory and stop on any error:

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

### Stop and restart

> [!CAUTION]
> A stop request doesn't prove the processes exited. Until you verify retirement, don't switch the
> release symlink, clear sockets or touch storage.

Stop the gateway before the verifier and Kuna:

```sh
sudo systemctl stop kuna-proxy.service
sudo systemctl stop kuna-verifier.service
sudo systemctl stop kuna.service
```

Signals interrupt the backend rather than draining it. A blocked syscall can leave a stop pending
indefinitely. There's no forced escalation or automatic restart. The next start verifies the store,
but stopping doesn't tell a client whether its last PUT succeeded.

1. Exclude competing launches through restart. Verify all three units are inactive or failed, with
   no main PID, live descendants or populated control groups. Confirm no independent process owns
   the store or any endpoint.
2. Inspect the entire runtime directory and the verifier's private socket path. nginx normally
   removes `check.sock`, but a crash can leave it on disk even across reboot.
3. Match each remaining socket to this invocation, for example by device and inode recorded while
   the listener owned it under exclusive control of the directory. Name, type and owner alone aren't
   proof. If any identity is uncertain or an entry is unexpected, leave everything in place and
   investigate. Otherwise remove only the proven retired sockets.
4. After a manual installation's reboot, recreate the absent runtime directory with the
   [specified ownership and mode](#prepare-directories-accounts-and-systemd-units). Repeat the
   [start and readiness checks](#start-and-verify-the-service). Check retention with GET, not PUT.

<a id="opt-in-for-the-next-boot"></a>

### Enable startup at boot

Use only an archive with the optional boot units and verifier. Start with a working manual
installation, trusted `/run` and exclusive control of the service identities. The
[installed boot trial](testing/service-qualification.md#check-installed-boot) identifies the tested
archive. Record a successful protected PUT and GET and keep the expected bytes and trusted CA
outside `/run`. The drop-in runs the selected release's read-only
[`check_runtime.py`](../config/check_runtime.py) with Debian's `/usr/bin/python3`. Don't copy the
script into the service-owned runtime directory.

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
follow the [retirement procedure](#stop-and-restart). Every opted-in start requires an empty
`/run/kuna`, not an empty store.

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
