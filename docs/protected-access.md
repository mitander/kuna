# Configure protected access

Use Kuna's optional nginx profile for TLS and separate reader, writer and operator credentials. This
guide has two starting points:

- For an owned foreground instance, [prepare storage and sockets](#prepare-storage-and-sockets),
  then configure nginx and connect clients.
- For a systemd trial outside a checkout,
  [use a prepared Linux archive](#use-a-prepared-linux-archive). That route includes verification,
  installation, restart, replacement and removal.

Start with loopback bindings and disposable storage. Installing a service, provisioning users or
certificates, and exposing a listener require explicit authorization. The standalone
[quick start](../README.md#start-kuna) needs no proxy.

The selected profile targets Debian 13 Linux x86-64, local ext4 storage on SSD and nginx 1.26.3.
Record the exact package and executable digest and requalify affected behavior after updates.
[Design](DESIGN.md#protected-cache-and-operator-access) owns the access contract, transport choices
and readiness semantics.
[Service qualification](testing/service-qualification.md#exercise-protected-tls-and-unix-access)
owns qualification commands.

## Prepare storage and sockets

Use a service-owned 0700 store, a service-owned 2750 runtime directory with a dedicated proxy group,
and a private 0700 nginx instance directory owned by the proxy identity. Only the proxy joins the
socket group, not end users. Trusted ancestors and ACLs must prevent outsiders from replacing these
directories or bypassing their permissions. Mode bits alone do not establish cross-identity refusal.

Kuna's protected startup form is:

```text
kuna STORAGE_DIRECTORY --unix-socket DATA_PATH --operator-socket OPERATOR_PATH
```

Both socket paths must be absolute and distinct. The store must belong to Kuna's effective user and
deny all group/other access. Kuna checks its opened descriptor before writing a marker. Socket
parents must be real service-owned directories, deny other access and group write, and supply the
provisioned group. Kuna creates each socket without replacing an existing entry, checks its group
and sets mode 0660 before serving. It opens no backend TCP listener. Omitting the operator option
loses independent operator admission.

Kuna never automatically unlinks stale endpoints. Prove the old process has retired before removing
only its endpoint. Never delete storage behind a live owner.

## Configure nginx

Provision a certificate/key valid for the selected hostname. Copy
[`config/protected.nginx.conf`](../config/protected.nginx.conf) into the private nginx instance
directory as `nginx.conf`. Replace the literal `@@PLACEHOLDER@@` values, not nginx's `$request_uri`
or other runtime variables:

| Placeholder                                              | Value                                                                      |
| -------------------------------------------------------- | -------------------------------------------------------------------------- |
| `CERTIFICATE`, `PRIVATE_KEY`                             | Absolute PEM certificate chain and private-key paths                       |
| `CACHE_BIND`, `CACHE_PORT`                               | Explicit cache listener address and port                                   |
| `OPERATOR_BIND`, `OPERATOR_PORT`                         | Separate operator listener, normally loopback or private management access |
| `UPSTREAM_SOCKET`, `OPERATOR_SOCKET`                     | Kuna's distinct absolute data and operator socket paths                    |
| `CACHE_ACCOUNTS`, `WRITER_ACCOUNTS`, `OPERATOR_ACCOUNTS` | Absolute paths to private hashed password files                            |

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

Validate with `nginx -p /absolute/instance/ -c nginx.conf -t`, then run the same command without
`-t`. The profile stays in the foreground without a master/worker supervisor or hot reload. Both TLS
listeners share its process and CPU. Separate credentials do not reserve proxy capacity.

For credential rotation, stop and reap the owned proxy, regenerate the affected files while
preserving writers in both cache files, validate and restart. This interrupts clients. It does not
roll back issued writes or make a lost PUT reply safe to retry. Keep credentials out of source,
URLs, command arguments, logs and captures.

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

Observe ownership across captures, not instantaneous worker activity. Pages can establish the
presence of a cause, not its absence from unobserved slots. A fence or pin is not itself a failure.
If the bounded probe times out, report unavailable. That does not establish disk failure or grant
permission to restart or remove storage.

## Use a prepared Linux archive

Use the archive for a [disposable byte-storage trial](#start-inspect-and-stop), not as a supported
client or capacity profile. The
[installed-package check](testing/service-qualification.md#check-an-installed-archive) exercises the
same layout through systemd in a separately authorized fresh guest. It contains `bin/kuna`, the
unchanged protected nginx template, two systemd unit templates, an unselected capacity file, this
guide and its references. `source/` contains the complete nonignored source snapshot, including new
files. `build.json` binds its per-file SHA-256 inventory, Git revision/delta, compiler, target,
flags and binary. `runtime.txt` records the ELF interpreter, shared libraries and required symbol
versions. Configuration and documentation remain in `source/config/` and `source/docs/`, with their
relative links intact. The configuration paths below are relative to that `source/` directory. No
nginx executable, certificate, password, client or selected operating profile is bundled.

The CPU baseline is explicitly LLVM's `x86-64`, not `native` or x86-64-v2/v3/v4. This does not
promise an arbitrary Linux distribution will run the executable. Check the recorded libc/symbol
requirements against the destination. The selected access reference remains Debian 13, nginx 1.26.3,
OpenSSL 3 and bcrypt cost 12. Record actual destination versions and hashes during separate
installation qualification. There is no qualified capacity default or supported-client claim in the
archive.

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

| Path                                                     | Owner and mode                                  | Purpose                                                                                               |
| -------------------------------------------------------- | ----------------------------------------------- | ----------------------------------------------------------------------------------------------------- |
| `/opt/kuna/releases/ARCHIVE_SHA256/`                     | root, directories 0755, nonwritable by services | Verified archive contents. `bin/kuna` is 0755.                                                        |
| `/opt/kuna/current`                                      | root-owned symlink                              | Selects one immutable release directory.                                                              |
| `/etc/kuna/`                                             | root, 0755                                      | Administrator-owned configuration parent.                                                             |
| `/etc/kuna/capacity.env`                                 | root, 0644                                      | Explicit numerical settings, no secrets.                                                              |
| `/etc/kuna/proxy/`                                       | `kunaproxy:kuna-edge`, 0700                     | Rendered nginx configuration, private key, account files, PID and temp files. Private files are 0600. |
| `/var/lib/kuna/`                                         | `kuna`, 0700                                    | Persistent cache, separate from releases and configuration.                                           |
| `/run/kuna/`                                             | `kuna:kuna-edge`, 2750                          | Only `data.sock` and `operator.sock`, each 0660. Recreate explicitly after reboot.                    |
| `/etc/systemd/system/kuna.service`, `kuna-proxy.service` | root, 0644                                      | Administrator-installed copies of the templates.                                                      |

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
sudo install -d -o kunaproxy -g kuna-edge -m 0700 /etc/kuna/proxy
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
headroom. Core pool bytes are not process RAM. Record all effective settings and the capacity
qualification still missing. An unchanged template or an absent file must fail before recovery.

Render `config/protected.nginx.conf` into `/etc/kuna/proxy/nginx.conf` using the
[placeholder table](#configure-nginx). Use `/run/kuna/data.sock` and `/run/kuna/operator.sock` for
the upstreams. Keep both TLS binds explicitly on loopback for the initial trial. Provision the
certificate/key and account files using the existing procedure. Preserve the profile's framing,
connection closure, streaming and no-retry settings. Its existing numerical proxy limits are
component inputs, not measured package capacity.

The proxy unit expects the separately verified executable at `/usr/sbin/nginx`. Adjust that single
absolute path in both commands if needed, recording the changed unit's digest. The units assume
systemd with `Type=exec` support. Their contracts follow systemd's
[service](https://www.freedesktop.org/software/systemd/man/systemd.service.html) and
[execution](https://www.freedesktop.org/software/systemd/man/systemd.exec.html) documentation.
Install the local copies only with explicit administrative permission, then validate them:

```sh
sudo install -o root -g root -m 0644 config/kuna.service config/kuna-proxy.service \
  /etc/systemd/system/
sudo systemd-analyze verify /etc/systemd/system/kuna.service \
  /etc/systemd/system/kuna-proxy.service
```

Keep service enablement at boot off for this trial. The runtime directory is provisioned manually,
so boot activation needs its own lifecycle qualification.

### Start, inspect and stop

This checkout-free trial stores known bytes. It does not demonstrate useful application reuse. After
the layout, certificate and account provisioning above, write these explicit **trial-only** settings
to `/etc/kuna/capacity.env` as root, mode 0644:

```text
KUNA_ENTRIES_MAX=32
KUNA_DISK_BYTES_MAX=16777216
KUNA_CORE_POOL_BYTES_MAX=8388608
```

These values are not defaults or a qualified capacity recommendation. Render the proxy's data and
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

Require successful commands, byte-for-byte equality and an inspection with `readiness: "ready"` and
`data_admission_open: true`. For each of anonymous, reader and writer access to the **operator**
URL, require HTTP 401. Omit `--fail` for these expected refusals and use
`--output /dev/null --write-out '%{http_code}'`. For anonymous access, put `--disable` first after
`curl` and use `--no-netrc` instead of a netrc file so curl cannot load ambient credentials. Writer
access to `/_inspect` on the **data** listener and operator access to a cache target on the operator
listener must return 404. Those route checks are not substitutes for the three credential refusals.

Repeat GET and `cmp` after restart and same-artifact replacement below. Follow removal to leave
storage and its owner intact. This trial does not select a real client or replace its qualification
recipe.

For a controlled stop, stop the proxy before Kuna:

```sh
sudo systemctl stop kuna-proxy.service
sudo systemctl stop kuna.service
```

Signals currently terminate Kuna. They do **not** initiate its recoverable-error drain/apply/join
path. Treat service stop as process interruption followed by eager recovery on the next start, not
as successful graceful settlement. An uncertain PUT reply remains uncertain. Neither unit restarts
automatically. Both disable forced timeout escalation. A permanently blocked syscall can leave a
stop pending indefinitely. Do not change symlinks, clear sockets or touch storage while retirement
is unresolved.

Before another start, establish both units are stopped, their control groups contain no processes,
and no independently launched owner uses this store or these sockets. A stop request alone is not
that evidence. Inspect `/run/kuna` and remove **only** the two known socket entries after proving
retirement. Leave unrelated entries alone and investigate them. Recreate `/run/kuna` with the
specified ownership/mode after reboot. Then repeat start and the protected readiness observation.
This manual endpoint step is deliberate: neither the service manager nor Kuna owns automatic
stale-endpoint replacement.

### Replace, recover and remove

Verify and stage a replacement in a new immutable release directory before stopping anything. Retain
the previous archive, effective configuration and hashes. Stop and prove retirement as above. With
both processes gone, select the new release using a temporary root-owned symlink in `/opt/kuna` and
an atomic same-directory rename over `current`. Never overwrite a running executable in place. Keep
`/var/lib/kuna`, identities, credentials and capacity settings unchanged. Clear only the proven
retired endpoints, start and check protected readiness, then run the selected client's checks.

A failed verification or staging step leaves `current` unchanged. A failed start must not trigger
store deletion, marker creation by an installer, recursive permission repair or an unattended
fallback binary. Diagnose configuration, ownership, storage availability and the retained logs.
Recovery can already have removed recognized private/corrupt/excess files, so changing `current`
back does not undo storage effects.

The current retained format is `KUNA0001`, with eager body verification. It is not a frozen public
interchange format. The first package has no older public upgrade baseline. There is no downgrade or
migration guarantee. Do not start an older binary against a newer store without an explicit
compatibility result. If compatibility is unknown, keep the old store untouched and use a newly
provisioned empty directory under a separately selected configuration. Shrinking capacity can lose
recognized entries or refuse recovery. Clients must tolerate cache loss, and power-loss durability
is not promised.

For removal, stop both units and prove retirement. Disable only these two units if previously
enabled. Remove only their administrator-installed unit files and reload systemd. Remove the
`current` symlink and individually identified release directories only after checking they belong to
this installation. Remove the known socket entries and use `rmdir /run/kuna` only if empty. Remove
only the rendered configuration, account/key files and capacity file owned by this installation,
then remove empty configuration directories. Do not use recursive removal on a parent with unknown
contents. Retire identities only after checking no other resource uses them. **Keep `/var/lib/kuna`
and its owner identity by default.** Deleting retained cache data requires a separate explicit
request naming that directory. Preserve credentials securely when retaining configuration for a
later reinstall.
