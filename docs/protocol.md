# offgit RPC protocol v1

## Framing

- The client runs `ssh ... -- <host> "<server_binary> rpc"`. With the recommended
  `authorized_keys` entry, `sshd` forces `offgit-server rpc` whatever the client asks for.
- The client writes **one** UTF-8 JSON document to stdin and closes it. The server reads at most
  64 MiB + 1 byte, then answers with **one** UTF-8 JSON document plus `\n` on stdout and exits.
  Diagnostics go to stderr, never file contents or credentials. The client keeps at most 64 KiB
  of stderr.
- Both sides reject: documents over 64 MiB, invalid UTF-8, duplicate object keys,
  `NaN`/`Infinity`, unknown or missing fields, wrong types, and non-canonical base64.
- Client timeouts: `ConnectTimeout` (default 10 s) and an overall operation timeout (default
  120 s). On overflow or timeout the process is killed.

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

`version` other than 1 → `unsupported_version` with `details.supported = [1]`.

## Common objects

- `project`: `{"canonical_remote": "github.com/o/r", "id": "<sha256('offgit:v1:'+canonical)>"}`.
  The server re-validates the canonical form and recomputes the id.
- `content`: `{"path", "sha256", "size", "data_b64"}`. `size` ≤ `max_file_bytes`, the base64 must
  be canonical, and the decoded length and SHA-256 must match. Push changes add
  `"expected_sha256"`: the server's current hash the client planned against.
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

| Limit | Default | Hard ceiling | Where enforced |
|---|---|---|---|
| per file | 8 MiB | 16 MiB | client before read (fstat), client before send, server before decode |
| per project (registered content) | 32 MiB | 40 MiB | client pre-check, server in transaction |
| paths per project | 256 | 1024 | client and server |
| message | 64 MiB | fixed | both directions, bounded readers |

Base64 of the largest permitted project (40 MiB → about 53.4 MiB) plus JSON overhead stays under
the 64 MiB cap (`tests/unit/test_protocol.py::test_limits_fit_message_cap`). The server
advertises its limits via `hello` and `manifest`, and the client applies them.
