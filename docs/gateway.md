# Why the gateway has two nginx processes

A client is uploading a file. Someone else connects to inspect the cache. Should checking the second
client's password stop the first client's upload?

A synchronous bcrypt check on the forwarding loop does just that. The clock on the upload's
inactivity timeout keeps ticking. More mixed workers would still let a check delay every upload on
the same worker. In this checkout one unprivileged nginx process streams requests and a second
checks credentials. They share a service identity, not an event loop. This separates scheduling, not
privileges.

```text
                         ┌─ check.sock ────→ verifier (decision only)
cache TLS ─────┐         │
               ├→ gateway ├─ data.sock ─────→ Kuna: GET / PUT / PROPFIND / MKCOL
operator TLS ──┘         └─ operator.sock ─→ Kuna: GET /_inspect[?slot=N]
```

The gateway terminates TLS. The verifier and Kuna listen only on private Unix sockets. Both backend
sockets reach the same metadata owner. The [operator guide](protected-access.md) covers setup on
Debian 13 x86-64 with local ext4 SSD storage. The [0.1.0 release](releases/0.1.0.md) uses one nginx
process instead.

## What the gateway waits for

For each accepted target, the [gateway](../config/protected.nginx.conf) asks the
[verifier](../config/verifier.conf) for a decision without sending the client's body or its framing.
Only a 2xx [auth subrequest](https://nginx.org/en/docs/http/ngx_http_auth_request_module.html)
permits forwarding. A 401 carries the challenge and a 403 stays forbidden. Exhausted upstream slots,
a failed verifier connection, timeout or unexpected decision status fail closed with 500 if the
gateway can still reply. Stopping the service can break the connection instead. Backend errors keep
their own status.

The two sets of slots solve different problems:

- **At the gateway**, separate upstream groups allow four outstanding cache decisions and one
  operator decision. A slot lasts from nginx peer selection through upstream finalization, not for
  the subsequent transfer. The gateway ignores client aborts on this leg so an ordinary disconnect
  doesn't free a slot mid-check.
- **At Kuna**, inspection needs its own slots _before parsing_. Sixteen clients can fill the data
  slots with incomplete headers before the server knows which routes they want.
  [Operator slots](DESIGN.md#readiness) have their own input and response storage and can't hold
  upload reservations, pins or disk jobs. Without the operator socket there's no independent
  operator capacity.

The verifier has one synchronous executor, 16 nginx connection slots including its listener and a
requested Unix listen backlog of five. The kernel queue is separate and OS-dependent. The operator
slot reserves neither CPU nor a place in a full kernel queue. The TLS listeners still share gateway
CPU.

Finishing, timing out or tearing down the gateway connection doesn't prove the verifier stopped. A
queued request or running hash can outlive a gateway timeout or exit. Stop and retire both processes
before [rotation](protected-access.md#rotate-credentials) or
[replacement](protected-access.md#replace-recover-and-remove).

## Who can replace an artifact?

Readers can GET and PROPFIND. Other cache methods require the writer password file, so a reader's
PUT gets 401. The backend returns 405 even for an authorized MKCOL. With
[`SCCACHE_WEBDAV_RW_MODE=READ_ONLY`](https://github.com/mozilla/sccache/blob/v0.18.0/docs/Webdav.md),
sccache 0.18.0
[skips the startup write probe](https://github.com/mozilla/sccache/blob/v0.18.0/src/cache/cache.rs#L318).
No write exception is needed.

The cache listener rejects targets outside the configured routes, including encoded aliases,
inspection and readiness routes, before authentication. The gateway strips Authorization,
Proxy-Authorization and Accept-Encoding before forwarding to Kuna. There's no anonymous fallback.
Keep credentials out of argv, source, logs, diagnostics and captures.

TLS doesn't protect a cache from its own writers. Each can replace every other writer's results.
Keep the store private, socket parents trusted and end users out of the proxy group. The two backend
sockets use mode 0660. The verifier socket depends on its private parent directory. See the
[provisioning checks](protected-access.md#prepare-storage-and-sockets) before starting either
process.

## Proxy transport choices

The [profile](../config/protected.nginx.conf) runs unprivileged in the foreground without a
master/worker supervisor or hot reload. It streams HTTP/1.1 without whole-body proxy buffering,
upstream keepalive or retries. Rejecting Transfer-Encoding explicitly matters: nginx can otherwise
de-chunk an already received body and synthesize Content-Length.

Downstream connections close even on authentication refusal. With short idle reuse, released sccache
failed a parent PROPFIND before artifact PUT. Explicit closure costs a TLS handshake per request
rather than risking a retry.

| Wait                                                           | Limit |
| -------------------------------------------------------------- | ----: |
| Connect to an upstream                                         |   1 s |
| Between reads or writes on an upstream, including the verifier |   2 s |
| Read client headers                                            |   2 s |
| Between client body reads                                      |  10 s |
| Between downstream writes                                      |  12 s |

These are transport waits. Measure the two-second protected inspection and five-second consumer
budgets end to end. Header storage is a 1 KiB initial buffer plus two 4 KiB large buffers. Normal
request/access logging is off and diagnostics are critical-only. See nginx's
[Basic authentication](https://nginx.org/en/docs/http/ngx_http_auth_basic_module.html) and
[proxy module](https://nginx.org/en/docs/http/ngx_http_proxy_module.html) references.

The deciding proxy test stalled a response body over a Unix upstream. nginx closed it at the
two-second read timeout, just as it did over TCP. The tested Caddy 2.11.7 and Ferron 2.8.1
configurations left Unix bodies open until the five-second cutoff. Caddy's
[timeout wrapper](https://github.com/caddyserver/caddy/blob/v2.11.7/modules/caddyhttp/reverseproxy/httptransport.go#L361-L370)
covered TCP, not Unix streams. That comparison applies only to those versions and settings.

## Installed boot and restart

A normal Debian reboot gives the host a fresh `/run`. A restart doesn't. The optional
[boot setup](protected-access.md#enable-startup-at-boot) can **create** a directory on fresh boot.
It must never **repair** one whose owner might still be running. Manual installation leaves boot
disabled.

Opting in selects two units for the next boot: a root `Type=oneshot`
[preparer](../config/kuna-prepare.service) and the [gateway](../config/kuna-proxy.service), which
pulls in Kuna and the static verifier. The preparer creates one leaf under the trusted, root-owned
`/run` with an exclusive `mkdir` (mode `0700`, no `-p`). Only after success may it set
`kuna:kuna-edge` and mode `2750` on that new directory. Any existing entry, even a correctly owned
directory, fails preparation untouched. The preparer has no stop hook and never touches the store or
proxy configuration.

The [boot drop-in](../config/kuna.service.d/boot.conf) uses
[`Requisite=` and `After=`](https://manpages.debian.org/trixie/systemd/systemd.unit.5.en.html) for
the preparer. Its success must precede sandbox setup, which needs `/run/kuna` to exist.
`RemainAfterExit=yes` keeps the preparer active when the backend stops. Unlike `Requires=`,
`Requisite=` won't start an inactive preparer. An ordinary start can't recreate a missing directory
or turn a failed boot check into a repair.

Why a separate unit? systemd's
[`RuntimeDirectory=`](https://manpages.debian.org/trixie/systemd/systemd.exec.5.en.html) can
recursively change ownership on a mismatch and normally removes the directory at stop. Even a
`tmpfiles.d` directory rule with create-only mode, user and group can
[relabel an existing directory](https://github.com/systemd/systemd/blob/v257.13/src/tmpfiles/tmpfiles.c#L973-L1079).

### Why a bind failure comes too late

[Server startup](../crates/kuna-server/src/server.rs) can create a store marker or remove private
uploads during recovery before binding `data.sock`, then `operator.sock`. A store lock doesn't
identify a socket's owner.

On every backend start **with the boot drop-in installed**, a read-only
[`ExecStartPre` check](../config/check_runtime.py) runs as `kuna`. It opens the directory without
following a link, verifies the exact owner, group and mode, rejects unexpected access or default
ACLs and requires an empty directory. An unreadable directory, either socket name or any other entry
fails the start before recovery. The [manual unit](../config/kuna.service) has no such preflight.
[Check before starting it](protected-access.md#start-and-verify-the-service).

Both routes assume trusted ancestors and no competing launcher using the service identity between
check and bind. Keep the exclusive store lock and no-replace binds. If that exclusion or the
previous owner's retirement is unknown, don't start.

### Why the verifier starts before the gateway

The [verifier unit](../config/kuna-verifier.service) runs after `kuna.service`. Before nginx
validation it [checks](../config/check_verifier.py) the separate private prefix and refuses any
existing socket name. Its `ExecStartPost` verifies the Unix peer's PID and identity and requires an
anonymous 401. `After=` includes that check in the gateway's startup ordering. `BindsTo=` stops the
gateway on verifier loss and `StopWhenUnneeded=yes` retires the verifier when the gateway no longer
needs it.

nginx normally removes its own socket on exit. Unlike `/run/kuna`, its private prefix persists
through reboot, so an unclean exit can still require intervention. No service adopts a previous
listener, restarts automatically or clears backend endpoints on failure.
[Prove retirement](protected-access.md#stop-and-restart) and account for both backend names before
clearing either. The [boot trial](testing/service-qualification.md#check-installed-boot)
distinguishes a successful reboot from a test that repaired the installation itself.
