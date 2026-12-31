# Configure protected access

> [!IMPORTANT]
> For the [published 0.1.0 archive](releases/0.1.0.md), follow the bundled operator guide or the
> [guide at the release tag](https://github.com/mitander/kuna/blob/v0.1.0/docs/protected-access.md#use-a-prepared-linux-archive).
> That archive has neither the separate nginx verifier nor the optional boot units described here.

Give clients the cache URL and operators a separate inspection URL. Only the nginx gateway listens
on TCP. It terminates TLS, asks a [second nginx process](gateway.md) to check credentials and
forwards approved requests to Kuna over private Unix sockets.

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
after updates.

## Prepare storage and sockets

Use a service-owned 0700 store, a service-owned 2750 runtime directory with a dedicated proxy group,
and a private 0700 nginx instance directory owned by the proxy identity. Only the proxy joins the
socket group, not end users. Trusted ancestors and ACLs must prevent outsiders from replacing these
directories or bypassing their permissions. Mode bits alone do not establish cross-identity refusal.

Choose distinct absolute paths for the data and operator sockets. Check that both names are absent
**before starting Kuna**. A failed bind can come after store recovery. If a name already exists,
stop and establish who owns it.

```text
kuna STORAGE_DIRECTORY --unix-socket DATA_PATH --operator-socket OPERATOR_PATH
```

Before writing the marker, the server checks the _opened_ store directory: it must belong to the
effective user and deny all group/other access. Each socket parent must be a real service-owned
directory with the provisioned group, no group write and no access for others. At bind time, the
server creates each socket without replacing an existing entry, checks its group and sets mode 0660
before serving. Omit the operator socket and inspection competes for the same connection slots as
cache traffic.

While the listeners are running, record each socket's device and inode under exclusive control of
its directory. You'll need that evidence to identify stale names after shutdown. Remove only
endpoints that you can prove belong to a retired process. Never delete storage behind a live owner.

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
writer's artifact. The checksum verifies the stored bytes. Only the client can tell whether those
bytes are the right result for its inputs.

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
[gateway limits](gateway.md#what-the-gateway-waits-for) reserve one operator check, not CPU. If a
process fails, stop its counterpart. An unavailable verifier can produce HTTP 500 or a closed
connection, never anonymous fallback.

### Rotate credentials

Stop and reap the gateway, then the verifier. Confirm the verifier socket is gone, regenerate the
affected files while preserving writers in both cache files, validate and restart. This interrupts
clients. It does not roll back issued writes or make a lost PUT reply safe to retry. Keep
credentials out of source, URLs, command arguments, logs and captures.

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
refused, not a healthy empty capture. Require a complete response. HTTP 200 alone doesn't tell you
whether Kuna can accept more work.

Read `readiness`, `data_admission_open`, `close_debt` and `operator`. The
[readiness reference](DESIGN.md#readiness) defines their limits. Each `?slot=N` request is a new
observation. Follow the [schema and event counter rules](DESIGN.md#inspection-schema) before
combining pages.

<a id="diagnose-pressure"></a>

## Diagnose storage and resource pressure

A PUT can return 507 even with plenty of free disk space.
[Keep the local result](client.md#publish-the-result). If the response says `file creation failed`
or `publication failed`, investigate storage I/O. `upload rejected` means Kuna couldn't admit the
upload. That can happen under pressure or when an eviction fails.

To see [readiness](DESIGN.md#readiness) and storage pressure together, start the
[local server](../README.md#start-kuna) and run this in a second terminal with `jq`. For a shared
cache, use the [operator command](#connect-clients-and-operators) inside `$(...)` instead of the
local `curl` command.

```sh
snapshot=$(curl -fsS --max-time 3 http://127.0.0.1:8080/_inspect) &&
  printf '%s\n' "$snapshot" | jq '{
    process_id, readiness, data_admission_open, close_debt,
    io_failure_count, last_io_failure,
    core: (.core | {stored_bytes, reserved_bytes, disk_bytes_max, last_admission_failure})
  }'
```

Even `ready` doesn't mean a particular upload fits. Compare `io_failure_count` across captures from
the same process. It counts [failures, not requests](DESIGN.md#inspection-schema). A disk failure
can show up after the client disconnects. Socket errors count too, so a rise alone doesn't prove a
disk problem. `last_io_failure` can still name an earlier error after service returns to normal.

To see the entries and active operations on the same page, run `printf '%s\n' "$snapshot" | jq .`
after a successful fetch.

### Why a one-byte PUT can fail

Suppose the `listening` line shows `entries_max=1 disk_bytes_max=4096`. A client starts uploading
1,024 bytes to an empty store. While it's still sending, a one-byte PUT for a **different key**
gets 507. Look at `core` in the inspection response:

- `stored_bytes` is 0 and `reserved_bytes` is 1,072. The first upload reserves its whole body plus
  48 bytes. That leaves 3,024 bytes. The second PUT needs only 49.
- `last_admission_failure` is `MetadataFull` and `entries[0].state` is `private`. The first upload
  owns the only slot. Kuna can't evict it.

With one slot and twice the byte budget (8,192 bytes), the second PUT still gets 507. With two slots
and the original 4,096 bytes, it gets 201.

Let the first upload finish. If uploads regularly overlap,
[size the store](configuration.md#size-a-store) for more entries.

### Identify the resource under pressure

`core.last_admission_failure` describes the last failed attempt, not necessarily your PUT.
`core.admission_rejection_count` can rise even on a successful PUT if the first attempt fails and
[eviction makes room](DESIGN.md#making-room-for-a-put).

| Last admission failure | What to check                                                                                                                         |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------------- |
| `MetadataFull`         | No entry slot was reusable. Check `entries_max` on the startup line and the states in `core.entries`.                                 |
| `Capacity`             | Too few logical bytes were free. Compare the body plus 48 bytes with `core.disk_bytes_max - core.stored_bytes - core.reserved_bytes`. |
| `UploadsFull`          | No upload slot was reusable. Check `core.uploads` for progress and reduce concurrent PUTs.                                            |

If the body plus 48 bytes exceeds `core.disk_bytes_max`, even an empty store can't fit it. Reduce
the body or raise the [logical limit](configuration.md#capacity). Otherwise check what's still in
use:

- **Pinned files:** A nonzero `reader_count` on a `retired` entry means an old version
  [still counts](DESIGN.md#replacement-with-an-active-reader). Check `core.readers` and
  `close_debt`. A pin during a GET is normal. Investigate slow readers or pending closes if it
  persists.
- **Cleanup or I/O failures:** `garbage` stays charged until cleanup succeeds. Look for `cleanup` in
  `engine.operations`. If cleanup stalls or `io_failure_count` rises, check permissions, device
  space and filesystem health. Don't delete files manually.
- **No operation credits:** If `engine.available` stays at zero, reduce load and check for stalled
  storage or results awaiting application. More connections won't free credits.

One page can't rule out other owners. If `core.next_slot` isn't null, use its value as `N` in
`/_inspect?slot=N`. Follow the [rules for combining pages](DESIGN.md#inspection-schema). On the
local data listener, each probe advances `adapter_event_position`, so read the pages separately.

A probe timeout alone doesn't diagnose disk failure or justify a restart. For a gateway timeout, see
[what a PUT 504 tells you](testing/measurements.md#how-a-storage-stall-produced-two-put-504s).

## Use a prepared Linux archive

Use the guide in your archive's `source/docs/`. A development build can report the same version as
[the 0.2.0 release](releases/0.2.0.md) but require different units. This procedure assumes both
nginx templates and the backend, verifier and gateway units. Boot files are optional.

[Verify the archive](#verify-and-unpack) →
[prepare the layout](#prepare-directories-accounts-and-systemd-units) →
[start and check](#start-and-verify-the-service) → [restart](#stop-and-restart). Only then consider
[automatic startup](#enable-startup-at-boot) or [replacement](#replace-recover-and-remove).

Use a fresh, separately authorized disposable Debian 13 x86-64 host with local ext4 storage. Before
installing, check that you have:

- Administrative access, systemd with `Type=exec`, Debian's `/usr/bin/python3` and the
  [required nginx modules](#configure-nginx) in `/usr/sbin/nginx`. Prevent the vendor nginx service
  from starting during provisioning and keep it disabled and masked. The
  [installed-package test](testing/service-qualification.md#check-an-installed-archive) uses nginx
  1.26.3, OpenSSL 3 and bcrypt cost 12. Record actual versions and hashes.
- Both loopback ports free: `127.0.0.1:18443` for cache readers and writers and `127.0.0.1:19443`
  for operators. Supply a TLS certificate valid for the **IP address** `127.0.0.1`, its private key,
  the trusted CA certificate, Apache `htpasswd` (`apache2-utils`), `curl` and `cmp`. The
  [gateway](gateway.md) is the only TCP listener in this installation.
- Exclusive control of service identities and paths from provisioning through teardown. Keep track
  of every launch. The [retirement checks](#stop-and-restart) need cgroup v2 and a host-wide view of
  processes, sockets, open files and locks. Check that `ps`, `/usr/bin/ss` with `-B` (iproute2),
  `lsfd` (Debian's `util-linux-extra`), GNU `stat` and `/proc/locks` are available before starting.

### Verify and unpack

Obtain the archive and its outer `SHA256SUMS` through a trusted channel. Checksums detect changed
bytes, not publisher authenticity. In a new staging directory owned by you, stop on any error:

```sh
sha256sum --check SHA256SUMS
mkdir unpacked
tar --extract --gzip --file kuna-linux-x86_64.tar.gz --directory unpacked \
  --no-same-owner --no-same-permissions
cd unpacked/kuna-linux-x86_64
sha256sum --check SHA256SUMS
sha256sum bin/kuna
```

Retain the outer archive digest as the release-directory identity. From the unpacked archive root,
check the following before granting the package administrative authority:

- Compare the executable digest with `build.json`. It also identifies the source, Git delta,
  compiler and flags. A release build requires a clean revision.
- Check the ELF interpreter, shared libraries and symbol versions in `runtime.txt` against the
  destination. The CPU target is baseline `x86-64`, not `native` or x86-64-v2/v3/v4.
- Inspect `source/` and its `config/` templates. The [capacity file](#set-capacity) has no preset
  limits. You'll supply the [listener, account and TLS settings](#configure-the-two-tls-listeners).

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
The backend unit runs with `kuna-edge` as its group. Only `kunaproxy` needs supplementary
membership. End users never join it. Provision storage and runtime paths as real directories with
the table's ownership and modes. Inspect ACLs and ancestors too. The units intentionally do not use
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

#### Set capacity

From the unpacked archive's `source/` directory, copy
[`config/capacity.env.example`](../config/capacity.env.example) to `/etc/kuna/capacity.env` as root,
mode 0644. Replace all three `SELECT_...` values. An unchanged template or an absent file must fail
before recovery. For this trial use the
[standalone capacity profile](testing/artifact-qualification.md#standalone-final-qualification-criteria):

```text
KUNA_ENTRIES_MAX=256
KUNA_DISK_BYTES_MAX=1073741824
KUNA_CORE_POOL_BYTES_MAX=67108864
```

Keep at least 1 GiB of physical space and 1,000 free inodes **in addition to** what the trial
consumes. The logical limit doesn't reserve that space. The Core pool ceiling doesn't limit process
RAM. Record the effective settings. These are trial inputs, not service defaults or a capacity
measurement. For other workloads, check the [accepted values](configuration.md#capacity) and
[size the store](configuration.md#size-a-store) for uploads and overlapping versions too.

#### Configure the two TLS listeners

In `/etc/kuna/proxy/` as `kunaproxy`, run the [interactive `htpasswd` commands](#configure-nginx) to
create three new account files. The layout already includes `verifier/`. Don't start the foreground
processes. **Trust every writer:** each can replace any artifact. Keep the writer in both
`writers.htpasswd` and `cache.htpasswd`, the reader only in `cache.htpasswd` and the operator only
in `operators.htpasswd`.

Put the PEM certificate chain and matching private key in the instance directory as `tls.pem` and
`tls.key`. Check that the certificate's subject alternative names include `IP:127.0.0.1`. Render
`config/protected.nginx.conf` as `nginx.conf` and `config/verifier.conf` as `verifier/nginx.conf`
using the [placeholder table](#configure-nginx). Use absolute paths for the certificate, key and
account files. Both configurations must name `/etc/kuna/proxy/verifier/check.sock`.

| TLS bind          | [Role](#connect-clients-and-operators) | Backend socket            |
| ----------------- | -------------------------------------- | ------------------------- |
| `127.0.0.1:18443` | Reader or writer for cache requests    | `/run/kuna/data.sock`     |
| `127.0.0.1:19443` | Operator for inspection only           | `/run/kuna/operator.sock` |

Check that `kunaproxy` owns the private files, mode 0600. Preserve the profile's
[transport settings](gateway.md#proxy-transport-choices). Its proxy limits aren't measured package
capacity.

In a separate private administrator-owned trial directory, prepare the trusted CA certificate as
`ca.pem` and three mode-0600 files: `writer.netrc`, `reader.netrc` and `operator.netrc`. Each
contains `machine 127.0.0.1 login ROLE password PASSWORD` with that principal's credentials. Use an
editor. Keep passwords and private keys out of command arguments, history, logs and captures.
Replace `/private/trial` below with this directory. Keep certificate verification enabled.

#### Install the manual units

Both nginx units validate and start `/usr/sbin/nginx` as `kunaproxy` with group `kuna-edge`. If
using a different verified executable, adjust validation and startup in both units together and
record the changed digests. The verifier unit runs the selected release's read-only
[`config/check_verifier.py`](../config/check_verifier.py). See systemd's
[service](https://www.freedesktop.org/software/systemd/man/systemd.service.html) and
[execution](https://www.freedesktop.org/software/systemd/man/systemd.exec.html) documentation. From
the unpacked archive's `source/`, install the local copies only with explicit administrative
permission, then validate them:

```sh
sudo install -o root -g root -m 0644 config/kuna.service config/kuna-verifier.service \
  config/kuna-proxy.service /etc/systemd/system/
sudo systemd-analyze verify /etc/systemd/system/kuna.service \
  /etc/systemd/system/kuna-verifier.service /etc/systemd/system/kuna-proxy.service
```

Keep service enablement at boot off for this trial. The runtime directory is provisioned manually.
None of the manual units requires the optional boot files.

#### Check the configuration before starting

From outside the store, run the verified release's [file check](../config/check_config.py) as the
proxy identity. It can read both rendered profiles but doesn't need access to the store:

```sh
sudo -u kunaproxy /usr/bin/python3 -ISB /opt/kuna/current/source/config/check_config.py
```

Expect the three limits, required Core pool bytes and `Manual trial files match`. The checker reads
`/etc/kuna/capacity.env` as one unquoted `NAME=digits` per line with optional empty lines and `#`
comments. It uses the archive's `bin/kuna --check-config` to validate the backend arguments. It
compares the three unit files and both rendered nginx files byte for byte with the trial templates,
including whitespace. For a staged tree, `--root /path/to/stage` reads the corresponding `etc/`
files below that directory. It still uses the checker release's executable and templates.

On failure **don't start**. Correct the nominated setting or compare with the original template.
Don't paste account files or keys into diagnostics. Custom units or profiles need separate review.
This doesn't invoke systemd or nginx, load credentials, recover storage or bind sockets. Check the
actual `current` target, effective units including drop-ins, permissions, free space and socket
names separately. Only live requests can establish TLS, roles and readiness.

<a id="start-inspect-and-stop"></a>

### Start and verify the service

First
[prepare the layout, capacity, TLS credentials and units](#prepare-directories-accounts-and-systemd-units)
and [check the configuration](#check-the-configuration-before-starting). Check that
`/etc/kuna/proxy/verifier/check.sock` is absent, even as a dangling symlink. The
[verifier preflight](gateway.md#why-the-verifier-starts-before-the-gateway) refuses an occupied
name, but the backend can already be recovering the store.

> [!WARNING]
> Before each backend start, exclude competing launches and verify that `/run/kuna` is a real, empty
> `kuna:kuna-edge` directory, mode 2750, without unexpected access or default ACLs. Stop on any
> conflict or uncertainty. The manual unit has no
> [boot preflight](gateway.md#why-a-bind-failure-comes-too-late). Recovery can change the store
> before a socket bind fails.

Start only the gateway. It pulls in Kuna and the verifier and waits for the verifier's private
challenge check. If startup fails, inspect all three units and the remaining socket names before
attempting another start.

```sh
sudo systemctl daemon-reload && sudo systemctl start kuna-proxy.service
```

`Type=exec` confirms launch, not recovery. Check [readiness](DESIGN.md#readiness) with the operator
credentials:

```sh
operator=https://127.0.0.1:19443/_inspect
curl --disable --silent --show-error --fail --connect-timeout 1 --max-time 3 \
  --cacert /private/trial/ca.pem --netrc-file /private/trial/operator.netrc "$operator"
```

Require a complete response with `readiness: "ready"` and `data_admission_open: true`. Keep the
`process_id` to compare with the backend PID.

#### Record the live owners

After **each** start record the live owners. For a planned stop, use two terminals. Quiesce clients
and finish the readiness request. In terminal 1, substitute the `process_id` from that response:

```sh
sudo /usr/bin/python3 -ISB /opt/kuna/current/source/config/check_stopped.py \
  --store /var/lib/kuna --backend-pid PROCESS_ID
```

Wait for `Live owners matched`. Save the reported invocations and identities. Leave this process
open through [the stop](#stop-and-restart). It holds read-only Linux `O_PATH` references to the
store directory and three socket names, not a store lock or client connections. It asks Linux
`SOCK_DIAG` for each listener's bound filesystem device and inode. A pathname in `/proc/net/unix`
alone could still name an unlinked listener. Even if nginx removes a name, a new socket can't reuse
its pinned inode. A transcript alone cannot do this. If you close the checker while the services are
still up, capture again before stopping. Never reuse a session across launches or boots.

Use the host directly, not a container, a restricted `/proc` view or an installation with other
launchers, hidden namespaces, mount aliases or descriptor transfers. Keep exclusive control from
capture through cleanup. The checker can't establish that history or prevent another launch.

For an independent record or to investigate a refusal, use these host observations:

```sh
sudo systemctl show --all --property=Id,LoadState,ActiveState,MainPID,InvocationID,ControlGroup \
  kuna-proxy.service kuna-verifier.service kuna.service
sudo ss -xanp
sudo ss -tanp
sudo ss -tBnp
sudo stat -c '%n %F %U:%G %a %Hd:%Ld %i' /run/kuna/data.sock \
  /run/kuna/operator.sock /etc/kuna/proxy/verifier/check.sock
```

Expect three loaded, active units with distinct positive `MainPID` values. Save each nonempty
`InvocationID` and `ControlGroup` (`/system.slice/` followed by the unit name). Match the `ss`
listeners by PID:

- `kuna.service` matches `process_id` and owns `data.sock` and `operator.sock`.
- `kuna-verifier.service` owns `check.sock`.
- Of these services only `kuna-proxy.service` listens on TCP, and only on `127.0.0.1:18443` and
  `127.0.0.1:19443`. Check for competing binds too, including inactive ones (`-B`).

Check the [ownership and modes](#prepare-directories-accounts-and-systemd-units), including
`check.sock` (`kunaproxy:kuna-edge`, 0666 inside its private directory). Save the `stat` rows with
the unit records. For example:

```text
/run/kuna/data.sock socket kuna:kuna-edge 660 0:27 418
```

Here `0:27` is the filesystem device (major:minor) and `418` is the inode, not the kernel socket
number in `ss`. Check the processes and store while the backend holds its lock:

```sh
sudo ps -e -o pid,ppid,uid,comm
sudo stat -c '%n %F %U:%G %a %Hd:%Ld %i' /var/lib/kuna
sudo lsfd --notruncate --threads --output PID,TID,ASSOC,DEV,INODE,NAME
sudo cat /proc/locks
```

Find Kuna's open `/var/lib/kuna` directory and its exclusive `FLOCK` write lock by backend PID,
device and inode. `/proc/locks` prints device numbers in hexadecimal and the inode in decimal.
Record the store identity. Account for any children of the three processes and rule out other store
or endpoint owners. Repeat `systemctl show` to confirm the invocations haven't changed. Stop on any
missing or inconsistent observation.

#### Check cache access on the first start

On restart or replacement, **skip the PUTs**. Use only the reader GET and `cmp` below with the saved
key and expected bytes. For the first start, use a fresh working directory and stop on any error:

```sh
umask 077
printf 'Kuna byte-storage trial\n' > expected.bin
key=$(printf 'a%.0s' $(seq 1 64))
data="https://127.0.0.1:18443/rust-ci/v1/a/a/a/$key"
curl --disable --silent --show-error --fail --connect-timeout 1 --max-time 3 \
  --cacert /private/trial/ca.pem --netrc-file /private/trial/writer.netrc \
  --upload-file expected.bin "$data"
```

#### Read back the saved value

Use the reader credentials and the same `$data` URL:

```sh
curl --disable --silent --show-error --fail --connect-timeout 1 --max-time 3 \
  --cacert /private/trial/ca.pem --netrc-file /private/trial/reader.netrc \
  --output actual.bin "$data" &&
  cmp expected.bin actual.bin
```

Expect `cmp` to succeed. **End the retention check here** on restart or replacement.

#### Check role refusals and replacement on the first start

Try the **operator** URL three ways: anonymously, as a reader and as a writer. Then repeat the GET
and PUT on the **data** URL with the operator credentials. All five attempts must return HTTP 401.
Omit `--fail` for these expected refusals and use `--output /dev/null --write-out '%{http_code}'`.
For anonymous access, put `--disable` first after `curl` and use `--no-netrc` instead of a netrc
file so curl cannot load ambient credentials. Writer access to `/_inspect` on the **data** listener
and operator access to a cache target on the operator listener must return 404. Those route checks
are not substitutes for the five credential refusals.

To replace the value, write different known bytes to `expected.bin` (for example,
`printf 'second version\n' > expected.bin`). Repeat the PUT, GET and `cmp` above, stopping on any
error. Keep this second expected file and the data URL. A PUT after restart would repopulate the
very value you're checking for retention. These steps check stored bytes, not application reuse.

### Stop and restart

> [!CAUTION]
> Before stopping, check the [live owner record](#record-the-live-owners) against this invocation.
> You must know who has used the service identities and launched processes since setup. Exclude
> other users of these paths, descriptor transfers to other processes and competing launches through
> restart. Until you prove retirement, don't clear sockets, switch `current`, change configuration
> or touch storage.

With [the checker waiting](#record-the-live-owners), stop the gateway before the verifier and Kuna
in terminal 2. Check all three even if a stop fails or the verifier has already stopped:

```sh
sudo systemctl stop kuna-proxy.service
sudo systemctl stop kuna-verifier.service
sudo systemctl stop kuna.service
```

In terminal 1 type `check`. The [shutdown checker](../config/check_stopped.py) only observes. It
never signals a process, clears a name or restarts a unit.

- **BLOCKED** identifies an observed owner. For example, `PID 352 TID 352 fd/8 holds store` means
  that process still has a descriptor even if systemd and the lock look clear. Leave all paths
  alone. Identify the owner and wait for it to finish. Retry `check` in the same session.
- **INCOMPLETE**, a lost session or any unexpected failure means leave everything untouched.
  Investigate with the observations below. Retry only if the checker prompts again and you've
  retained continuous exclusive control of the same stop. A changed invocation or socket ends the
  session.
- **No remaining owners observed** and exit zero means the checks below found no blocker in that
  snapshot. Confirm the launch history, then [match the remaining names](#match-the-remaining-names)
  before removing anything. There is no automatic cleanup.

Signals interrupt the backend rather than draining it. A blocked syscall can leave a stop pending
indefinitely. There's no forced escalation or automatic restart. The next start verifies the store,
but stopping doesn't tell a client whether its last PUT succeeded.

A stop request or timeout doesn't prove exit. If a utility is missing, a lookup fails, a namespace
hides owners or any result is ambiguous, keep the installation intact and investigate.

#### Check all three units and their descendants

Repeat the [live `systemctl show` command](#record-the-live-owners). Require a result for each unit
with `LoadState=loaded`, `ActiveState=inactive` or `failed`, and **`MainPID=0`**. A missing or empty
PID isn't zero. After a normal stop systemd can clear both `InvocationID` and `ControlGroup`. Use
the records from the running services. If either property is still set, require it to match.

```sh
sudo cat /sys/fs/cgroup/system.slice/cgroup.controllers
sudo ls -A /sys/fs/cgroup/system.slice
```

Require both a readable cgroup v2 parent and a complete listing. For each recorded group still
listed, read its `cgroup.events`. For example, if `kuna.service` remains:

```sh
sudo cat /sys/fs/cgroup/system.slice/kuna.service/cgroup.events
```

Require `populated 0`, which includes nested groups. Count a removed group as absent only from the
successful parent listing, not a failed read. For example, `MainPID=0` with `populated 1` means a
process is still alive. **Leave all paths alone** and investigate the remaining process.

#### Check for independent owners

An independent process won't appear in the units' cgroups. Repeat these
[host observations](#record-the-live-owners) before changing any paths:

- `ps`: no surviving children, reparented processes or other launchers. Check beyond the three
  recorded PIDs.
- `stat` on `/var/lib/kuna`, `lsfd` and `/proc/locks`: same store directory, no lock on it and no
  process holding the directory or its files open. A free
  [store lock](DESIGN.md#storage-ownership-and-recovery) alone can't rule out a process that doesn't
  take the lock.
- All three `ss` commands: no process owns any of the three Unix endpoints or either TLS port.
  Include wildcard and inactive binds.

A clean listing alone doesn't rule out another owner. For example, `lsfd` can silently skip a
process's descriptors if it can't read `/proc/PID/fd`. Compare the observations with the known
launch history. If a process is unaccounted for or you can't establish exclusive control, **stop
here** and investigate.

#### Match the remaining names

```sh
sudo ls -la /run/kuna /etc/kuna/proxy/verifier
```

Inspect both directories in full. nginx normally removes `check.sock`, but a crash can leave it on
disk even across reboot. Repeat the live `stat` command for each remaining socket without following
symlinks. Require the same path, socket type, owner, mode, device and inode. If the example
`data.sock` now has inode `419` instead of `418`, leave **all** entries in place, even if
`operator.sock` matches. Do the same for any unexpected entry or missing evidence. Otherwise remove
only the proven retired sockets.

For a manual installation after reboot, first recreate the absent runtime directory with the
[specified ownership and mode](#prepare-directories-accounts-and-systemd-units). To restart, repeat
[startup, readiness and live owner checks](#start-and-verify-the-service), then **only** the
[reader GET and `cmp`](#read-back-the-saved-value). Don't PUT again.

<a id="opt-in-for-the-next-boot"></a>

### Enable startup at boot

Use only an archive with the optional boot units and verifier. Start with a working manual
installation, trusted `/run` and exclusive control of the service identities. The
[earlier boot trial](testing/earlier-results.md#installed-boot-before-the-separate-verifier) used an
unpublished archive without the separate verifier. Check this installation independently. Record a
successful protected PUT and GET and keep the expected bytes and trusted CA outside `/run`. The
drop-in runs the selected release's read-only [`check_runtime.py`](../config/check_runtime.py) with
Debian's `/usr/bin/python3`. Don't copy the script into the service-owned runtime directory.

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
separately authorized normal reboot, check protected readiness,
[record the new live owners](#record-the-live-owners) and repeat only the
[reader GET and byte comparison](#read-back-the-saved-value). If preparation or startup failed,
inspect all four units and the remaining names. Don't clear a conflict or start a fallback. For
same-boot restarts leave the preparer active and follow the
[retirement procedure](#stop-and-restart). Every opted-in start requires an empty `/run/kuna`, not
an empty store.

To return to manual operation, first stop the gateway, verifier and backend and prove retirement as
above. Disable `kuna-proxy.service` and `kuna-prepare.service`, then stop the preparer. It has no
removal hook. Remove only the two verified optional files you installed, `rmdir` the drop-in
directory if empty, and run `systemctl daemon-reload`. This neither clears socket names nor removes
the store.

### Replace, recover and remove

Verify and stage the replacement in a new immutable release directory before stopping anything. For
the **same-archive trial**, use a fresh `/opt/kuna/releases/ARCHIVE_SHA256-replacement-trial/` with
the actual digest in the name. Follow the
[staging steps](#prepare-directories-accounts-and-systemd-units) with that destination, **without**
creating or changing `current`. Verify the staged checksums, executable and ownership before
switching. Never reuse an existing destination.

Retain the previous archive, effective configuration and hashes.
[Stop and prove retirement](#stop-and-restart) without restarting. Only then select the new release
using a temporary root-owned symlink in `/opt/kuna` and an atomic same-directory rename over
`current`. Never overwrite a running executable in place. Keep `/var/lib/kuna`, identities,
credentials and capacity settings unchanged. Clear only the proven retired endpoints. Follow
[startup](#start-and-verify-the-service) through readiness and
[record the new live owners](#record-the-live-owners). **Stop before the first PUT.**

Get the live `MainPID` of `kuna.service`. Check that `/proc/<MainPID>/exe` and `bin/kuna` in the
**new release directory** refer to the same device and inode. Don't compare through `current` or
rely on matching hashes. Both copies in the same-archive trial have identical bytes. Once you've
verified the running executable,
[repeat the reader GET and byte comparison](#read-back-the-saved-value) without another PUT. Then
run the selected client's checks.

If verification or staging fails, leave `current` alone. If startup fails, inspect configuration,
ownership, storage and the retained logs. Don't delete the store, create a marker by hand,
recursively change permissions or automatically start a fallback binary. Recovery may already have
removed recognized private, corrupt or excess files. Switching `current` back can't undo that.

The current retained format is `KUNA0001`, with eager body verification. It is not a frozen public
interchange format. Replacing 0.2.0 with the same archive doesn't test an upgrade from 0.1.0. Do not
start a different version against an existing store without an explicit compatibility result. If
compatibility is unknown, keep the old store untouched and use a newly provisioned empty directory
under a separately selected configuration. Shrinking capacity can lose recognized entries or refuse
recovery. Clients must tolerate cache loss, and power-loss durability is not promised.

#### Try a separate cold store and roll back

Switching `current` changes the executable, **not** the store. For this manual example return to
manual operation first. Use a reviewed replacement with the same gateway, verifier, identities and
paths. Leave both nginx configurations and credentials unchanged. This separates backend settings
and storage, not security identities. If the profiles differ, stop and prepare a separate reviewed
installation instead. Don't mix templates.

1. Stage the replacement as above. Save the original `current` target, unit files and hashes. Verify
   the installed backend is the unchanged old `source/config/kuna.service`. Keep that release,
   `/etc/kuna/capacity.env` and `/var/lib/kuna` intact. Save the reader URL and expected bytes A.
   [Stop and check](#stop-and-restart), then clear only proven retired endpoints.
2. Require `/var/lib/kuna-next` and `/etc/kuna/next.env` to be absent, even as symlinks. Provision a
   new empty `kuna:kuna` directory mode 0700 and a new root-owned file mode 0644 there respectively.
   Use the [trial limits](#set-capacity) in the new file. Make a separate copy of the replacement's
   `kuna.service`. Change **all three** `/var/lib/kuna` occurrences to `/var/lib/kuna-next` in
   `RequiresMountsFor`, `ExecStart` and `ReadWritePaths`. Change `EnvironmentFile` to
   `/etc/kuna/next.env`. Compare the diff before installing that copy as the backend unit.
3. Set `next` to the verified absolute replacement directory. Before switching, run:

   ```sh
   sudo -u kunaproxy /usr/bin/python3 -ISB "$next/source/config/check_config.py" \
     --store /var/lib/kuna-next --capacity /etc/kuna/next.env
   ```

   If this fails before any launch, keep the old symlink, restore the verified original unit and
   reload systemd. Don't change either store. On success switch `current` as above, reload systemd
   and verify all three units. Check `systemctl cat kuna.service` for overrides. Require the new
   environment file and all three new paths. Repeat the preflight above instead of the default
   command. Start the gateway and check protected readiness. Verify the running executable and
   `/proc/<MainPID>/cmdline` against the new store and limits. Use `--store /var/lib/kuna-next` for
   the live owner and stop check.
4. With other clients still excluded, expect **404** on the first reader GET of A's key. Only then
   write different bytes B to that key and read them back. Keep A separately. To roll back, stop and
   prove retirement of the replacement, then clear only its proven retired endpoints. Restore the
   original backend unit **and** symlink target. Reload, verify, check the original settings and
   restart against `/var/lib/kuna`. The first reader GET must match A **without a PUT**. Keep the
   new store and its settings too. This is a cold rehearsal, not a migration or compatibility test.

If a launch was attempted but no reliable live record exists, don't apply the pre-launch rollback
steps. Keep both layouts and investigate all three units, owners and names. A failed start can
already have changed the selected store.

#### Remove the installation

**Removal keeps `/var/lib/kuna` and its owner by default.** Deleting retained data requires a
separate explicit request naming that directory.

1. If opted in, first return to manual operation as described above. Otherwise
   [stop all three units and confirm retirement](#stop-and-restart) without restarting. Disable
   these units if previously enabled, remove their administrator-installed unit files and reload
   systemd.
2. Check that `current` and each release directory belong to this installation before removing them.
   Account for both backend sockets and the verifier socket as above. Use `rmdir /run/kuna` only if
   empty.
3. Remove this instance's rendered configuration, account files, keys and capacity file, then the
   empty configuration directories. Don't recursively delete a parent with unknown contents. If
   keeping configuration for a reinstall, protect the credentials.
4. Retire an identity only after checking that no retained store or other resource still uses it.
