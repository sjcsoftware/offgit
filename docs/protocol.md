# offgit RPC protocol (v1 and v2)

## Framing

- The client runs `ssh ... -- <host> "<server_binary> rpc"`. With the recommended
  `authorized_keys` entry, `sshd` forces `offgitd rpc` whatever the client asks for.
- The client writes **one** UTF-8 JSON document to stdin and closes it. The server reads at most
  64 MiB + 1 byte, then answers with **one** UTF-8 JSON document plus `\n` on stdout and exits.
  Diagnostics go to stderr, never file contents or credentials. The client keeps at most 64 KiB
  of stderr.
- Both sides reject: documents over 64 MiB, invalid UTF-8, duplicate object keys,
  `NaN`/`Infinity`, unknown or missing fields, wrong types, and non-canonical base64.
- Client timeouts: `ConnectTimeout` (default 10 s). Mutations have an overall operation timeout
  (default 120 s). Read operations and `blob_get` have no overall limit: the first byte of the
  response must arrive within the operation timeout, and after that only `stall_timeout`
  (default 60 s) without a single byte ends the transfer. Activity is tracked per read from the
  pipe. On overflow or timeout the process is killed.
- **Streams (v2).** `blob_put` and `blob_get` move file bytes without JSON or base64. The client
  writes one JSON request line (≤ 8 MiB, ending in `\n`).
  - `blob_put`: the client then writes the raw bytes of each listed blob, in order. The server
    answers with one JSON line after reading them.
  - `blob_get`: the server answers with one JSON line, followed by the raw bytes of each blob
    in the order it lists.
  - The `blob_put` timeout is inactivity-based (at least 30 minutes, because the server may
    re-hash a large partial upload before reading). Dead links are caught by ssh's `ServerAlive`
    probes.
  - `pull` and `sync` get all content with `blob_get`. Just before, a `fetch` with an empty
    `paths` list checks that the project is still at the planned revision (`revision_changed`).

## Envelope

Request:

```json
{"version": 1, "request_id": "<lowercase uuid>", "operation": "<op>",
 "device": "<label, optional>", "client_version": "<optional>", ...operation fields}
```

Success response:

```json
{"version": 1, "request_id": "<same>", "ok": true,
 "server": {"id": "<uuid>", "epoch": "<uuid>", "version": "0.1.0"}, "result": {...}}
```

Error response (no tracebacks; `server` may be `null` if the store could not be opened):

```json
{"version": 1, "request_id": "<same or null>", "ok": false, "server": {...} | null,
 "error": {"code": "<code>", "message": "<text>", "details": {}}}
```

`version` 1 and 2 are accepted; anything else → `unsupported_version` with
`details.supported = [1, 2]`. Clients from 0.1.5 send 2 and fall back to nothing older: upgrade
the server first. The v2-only operations are `blob_status`, `blob_put`, `blob_get` and
`retention`. A v1 client asking for a project that holds a file over 8 MiB gets
`client_too_old`.

## Common objects

- `project`: `{"canonical_remote": "github.com/o/r", "id": "<sha256('offgit:v1:'+canonical)>"}`.
  The server re-validates the canonical form and recomputes the id.
- `content`: `{"path", "sha256", "size", "data_b64"}`. `size` ≤ `max_file_bytes`, the base64 must
  be canonical, and the decoded length and SHA-256 must match. Push changes add
  `"expected_sha256"`: the server's current hash the client planned against.
  - In v2, `data_b64` may be left out. The bytes must then already be on the server
    (`blob_put`), otherwise the mutation fails with `blob_missing`.
  - Clients inline files ≤ 8 MiB, up to 16 MiB per request, and stream everything else.
  - Likewise, `fetch` returns `data_b64` only for small files. Larger ones are downloaded with
    `blob_get`.
- `manifest entry`: `{"path", "sha256", "size", "registered", "changed_revision", "changed_at"}`.
- Paths: relative POSIX, NFC, no empty/`.`/`..` components, no `.git` component (any case), no
  backslash, control characters, glob metacharacters, or the `.offgit-tmp-` marker; ≤ 1024 bytes.
  Registered paths must not collide case- or NFC-insensitively, or as file-vs-directory prefixes.

## Operations

| Operation | Fields | Result | Mutates |
|---|---|---|---|
| `hello` | none | `protocol_versions`, `server_version`, `limits`, `backup` (sanitized health) | no |
| `manifest` | `project` | `exists`, `revision`, `manifest[]`, `limits`, `backup` | no |
| `projects` | none | `projects[]`: `id`, `canonical_remote`, `revision`, `files`, `bytes`, `updated_at` | no |
| `fetch` | `project`, `expected_revision` (int or null), `paths` (list or null = all registered) | `revision`, `manifest[]`, `contents[]` (`content` objects) from one snapshot | no |
| `get_file` | `project`, `revision`, `path` | `revision`, `head_revision`, `entry`, `data_b64` | no |
| `history` | `project`, `path` (or null), `limit` (1..1000) | `revision`, `revisions[]`: `revision`, `timestamp_utc`, `device`, `operation`, `changes[]` | no |
| `init` | `project`, `expected_server_epoch`, `files[]` (`content`) | `revision` (1), `previous_revision`, `changed[]`, `manifest[]`, `replayed` | yes |
| `push` | `project`, `expected_server_epoch`, `expected_revision`, `changes[]` (`content` + `expected_sha256`) | as above | yes |
| `add` | `project`, `expected_server_epoch`, `expected_revision`, `files[]` | as above | yes |
| `remove` | `project`, `expected_server_epoch`, `expected_revision`, `paths[]` | as above | yes |
| `restore` | `project`, `expected_server_epoch`, `expected_revision`, `path`, `revision` | as above | yes |
| `settle_request` | `project`, `expected_server_epoch`, `target_request_id` | `status`: `committed` (+ `response`) or `abandoned` | marker only |
| `blob_status` (v2) | `blobs[]` (sha256) | `blobs[]`: `sha256`, `present`, `offset` (bytes of a partial upload), `storage` | no |
| `blob_put` (v2, stream) | `blobs[]`: `sha256`, `size`, `offset` | `stored[]`: `sha256`, `status` (`stored`/`present`), `storage` | blob files only |
| `blob_get` (v2, stream) | `project`, `blobs[]`: `sha256`, `offset` | `blobs[]`: `sha256`, `size`, `offset`, `length`, then the bytes | no |
| `retention` (v2) | `project`, `keep_versions` (0..1000 or null = query) | `keep_versions`, `previous_keep_versions`, `large_file_bytes`, `pruned`, `storage` | yes |

`manifest` also returns `storage` (`free_bytes`, `reserve_bytes`, `available_bytes`) and
`retention` (`keep_versions`, `large_file_bytes`). History changes carry `pruned`.

**Uploads.** `blob_put` checks free space for the whole request before reading anything
(`insufficient_space`). Each blob is written to `uploads/<sha>.part`, hashed and renamed into
`blobs/<aa>/<sha>` when complete.
- A wrong hash is reported as `integrity_error` and the partial file is deleted.
- An interrupted upload resumes: `blob_status` reports the partial length, and the client
  continues from that `offset` (`upload_offset_mismatch` if the two disagree).
- Uploaded blobs only become part of a project through the following `init`/`push`/`add`, which
  references them without `data_b64`.
- Blob files nobody references are deleted by `offgitd gc` after 7 days.

If every change in a mutation is a no-op, no new revision is created and `revision` equals the
current head.

## Error codes

| Code | Client exit | Meaning |
|---|---|---|
| `invalid_request`, `unknown_operation`, `unsupported_version`, `invalid_project`, `message_too_large` | 3 | Malformed or incompatible request |
| `invalid_path`, `path_collision`, `limit_exceeded` | 2 | Request content violates rules or limits |
| `project_not_found`, `project_exists`, `not_registered`, `already_registered`, `not_found`, `revision_not_found` | 2 | Registry state precondition |
| `revision_conflict`, `path_conflict`, `revision_changed` | 4 (after bounded re-plans) | Optimistic concurrency failed |
| `epoch_mismatch`, `request_id_reused` | 5 | Server restored/reset, or idempotency violation |
| `integrity_error` | 3 | Stored blob failed verification (server) or downloaded bytes did not match |
| `insufficient_space`, `blob_missing`, `blob_pruned`, `client_too_old` | 2 | Server disk too full for the upload, content not uploaded, old version dropped by retention, or client too old for the project |
| `upload_incomplete`, `upload_offset_mismatch` | 3 / 4 | Stream ended early, or the resume offset is stale (the client retries) |
| `server_busy` | 3 | SQLite busy timeout, or maintenance (restore/migrate) holds the lock |
| `server_not_initialized`, `server_misconfigured`, `storage_error`, `internal_error`, `migration_required`, `schema_too_new` | 3 | Server-side problem; details are in the server's stderr/journal |

Transport failures (ssh exit, timeout, malformed response) map to exit 3, or to exit 5 when a
mutation may already have been sent and could not be settled.

## Idempotency

- The digest is the SHA-256 of the canonical JSON (sorted keys, compact) of the request
  **without** `request_id`.
- Same id + same digest → the stored response is returned with `replayed: true`.
- Same id + different digest, or an id settled as abandoned → `request_id_reused`.
- Retention: the newest 20,000 records are kept (pruned inside each mutation transaction). An id
  older than that is unknown; `settle_request` then marks it abandoned. A settle that arrives that
  late could misreport a very old commit as abandoned. That would take more than 20,000 later
  mutations before a client comes back. The consequence is only that bases do not advance (the
  next command plans from scratch); no data is lost.
- A server restore deletes all idempotency records and rotates the epoch, so old ids cannot be
  replayed against restored state.

## Limits (tested)

| Limit | Default | Where enforced |
|---|---|---|
| per file | none (2⁵⁰ bytes) | streamed in 1 MiB chunks; only the server's free disk space limits it |
| per project (registered content) | none (2⁵⁰ bytes) | client pre-check, server in transaction |
| paths per project | 10,000 | client and server |
| JSON message | 64 MiB | both directions, bounded readers |
| inline content | 8 MiB per file, 16 MiB per request | client (larger content is streamed) |

The administrator may set lower `[limits]` in `server.toml`. The server advertises its limits
via `hello` and `manifest`, and the client applies them.

The 10,000-path ceiling exists because every manifest (and `fetch`/`history` answer) is one JSON
message. 10,000 entries with 1 KiB paths still fit the 64 MiB cap.

**Space.** Before anything is uploaded, the client compares the bytes the server does not have
yet with the `available_bytes` the server reported. It refuses up front, naming both numbers
(the server checks again in `blob_put` and in the mutation).
- `available_bytes` is free disk space minus a reserve: `free_space_reserve_bytes`, by default
  the smaller of 1 GiB and 5 % of the disk.
- Downloads likewise check local free space first.

**Prompts** (client only, `--yes` skips them, non-interactive use requires `--yes`). The client
asks before:
- a file goes over 1 GiB;
- a project goes over 5 GiB;
- a project goes over 512 files.
