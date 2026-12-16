# Write a Kuna client

A build worker can skip generating an API index if another worker has already cached it for the same
inputs. The server verifies the stored bytes. Only the client can tell whether they describe the
right API.

Start with a [dedicated local store](../README.md#start-kuna). For multiple workers, use the
[protected cache endpoint](protected-access.md#connect-clients-and-operators), not the operator
endpoint. Trust every writer. A different key prefix doesn't isolate tenants.

## Key the work, not the result

The worker needs the key **before** it runs the generator. Include the artifact type and format,
immutable source identity, generator version and every setting that affects the output. Here
`snapshot-42` identifies the same immutable tree on both workers. A branch name wouldn't do.

```python
import hashlib
import json

recipe = ["api-index/v1", "snapshot-42", "indexer-3.2", "public"]
encoded = json.dumps(recipe, separators=(",", ":")).encode("utf-8")
key = hashlib.sha256(encoded).hexdigest()
path = f"/rust-ci/v1/{key[0]}/{key[1]}/{key[2]}/{key}"
print(path)
```

This produces a path starting with `/rust-ci/v1/c/0/f/c0f`. The final component is the full 64-digit
lowercase hex key.

Changing `public` to `internal` must change the key, even for the same source tree. Now leave
`public` alone and change the first JSON separator from `","` to `", "`. You get a different key for
the same work. That's why both workers need to agree on the exact encoding.

## Read before generating

A one-second timeout per lookup can still cost you ten seconds on a chain of ten dependencies. Give
optional cache work one time budget for the whole build, including connection setup, transfers and
retries.

1. **GET the path.** On 200, read the full `Content-Length` into private storage. Discard a short
   response. Delivery can still fail after verification.
2. **Validate the index.** Check its format and embedded recipe against the expected inputs. Confirm
   the caller still has permission to use it. Expose it to the build only after those checks pass.
3. **Fall back locally.** On a miss, invalid value or unavailable cache, generate the index from the
   original inputs. Keep the result even if the cache can't accept it.

> [!TIP]
> Test a hit with an intact index for the wrong snapshot. Its storage checksum will pass. Your
> client should reject it and regenerate the index.

## Publish the result

Store the recipe alongside the index in the artifact. If the worker can write and has time left, PUT
that whole value to the same path. Send one numeric `Content-Length` for the entire body. Disable
chunked transfer and `Expect: 100-continue`. A 201 confirms publication, not retention or power-loss
durability.

> [!CAUTION]
> A lost PUT reply leaves the outcome unknown. Keep the local result. An automatic retry can replace
> a newer value published by another worker.

A 409 can mean another upload owns the key. A 507 can mean the cache couldn't reserve space or a
file operation failed. Neither invalidates the local index. Report persistent failures separately
from misses: a bad path can return 404 on every build.

See the [HTTP protocol](DESIGN.md#http-protocol), [request limits](configuration.md#fixed-limits)
and [failure cases](DESIGN.md#what-failures-mean-for-clients-and-the-server). To measure reuse,
compare the restored output and work avoided against an
[uncached run](testing/artifact-qualification.md#qualify-a-selected-artifact-client).
