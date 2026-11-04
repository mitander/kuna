# Configure protected access

Use Kuna's optional nginx profile for TLS and separate reader, writer and operator credentials. This
guide configures an owned foreground instance. It does not install a service, provision users or
certificates, or authorize public exposure. Start with loopback bindings and disposable storage. The
standalone [quick start](../README.md#start-kuna) needs no proxy.

The selected profile targets Debian 13 Linux x86-64, local ext4 storage on SSD and nginx 1.26.3.
Record the exact package and executable digest and requalify affected behavior after updates.
[Design](DESIGN.md#transport-and-access) owns the access contract, transport choices and readiness
semantics. [Testing](TESTING.md#exercise-protected-tls-and-unix-access) owns qualification commands.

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
