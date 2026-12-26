# Architecture

offgit is two entry points from one Python distribution:

- `offgit`: a short-lived client process per command, run from a Git working tree root.
- `offgitd`: launched by `sshd` as a forced command (`offgitd rpc`) for every request,
  plus admin subcommands that an administrator runs on the server.

```
 workstation / MacBook                          Raspberry Pi (tailnet only)
 ┌──────────────────────────┐   ssh (BatchMode,   ┌──────────────────────────────┐
 │ offgit push/pull/...     │   strict host key,  │ sshd ── forced command ──►   │
 │  ├ gitrepo (git CLI)     │   no tty/forwards)  │   offgitd rpc          │
 │  ├ paths (dirfd I/O)     │ ──── 1 JSON req ──► │    ├ protocol validation     │
 │  ├ reconcile (planner)   │ ◄─── 1 JSON resp ── │    ├ maintenance.lock (sh)   │
 │  └ .git/offgit/ (state,  │  (large files:      │    ├ SQLite store (WAL)      │
 │     lock, journals,      │   JSON line + raw   │    └ blobs/<aa>/<sha256>     │
 │     staging)             │   byte stream)      │ /var/lib/offgit/             │
 └──────────────────────────┘                     │ systemd timer → backup ─────►│── restic ─► rclone ─► Google Drive
                                                  └──────────────────────────────┘
```

There are no daemons, no listening ports beyond the existing `sshd`, and no client-side
background work.

## Module map

| Module | Responsibility |
|---|---|
| `offgit/identity.py` | Git remote URL → canonical identity → project key; server-side re-validation |
| `offgit/gitrepo.py` | Strict root detection, remote URL, `check-ignore` / `ls-files` (read-only git) |
| `offgit/paths.py` | Registry path rules, collision checks, dirfd + `O_NOFOLLOW` reads, atomic writes |
| `offgit/config.py` | Global client config (TOML, validated, atomic 0600 writes) |
| `offgit/local_state.py` | `.git/offgit/state.json`, worktree lock, pending record, recovery journals |
| `offgit/protocol.py` | RPC v1/v2 framing, strict JSON, schema validation, limits, base64 |
| `offgit/sizes.py` | Inline/stream split, "large file" and warning thresholds, `human_bytes` |
| `offgit/transport.py` | `SSHTransport` (bounded subprocess I/O, byte streams), `LocalTransport` (tests), `RpcClient` |
| `offgit/reconcile.py` | Pure three-way classifier and planner |
| `offgit/selection.py` | What a pull would bring, and which part of it: patterns, numbers (pure) |
| `offgit/progress.py` | Transfer events passed from the client to whoever draws them |
| `offgit/client.py` | Command implementations |
| `offgit/output.py`, `offgit/cli.py` | Rich/JSON rendering, Typer CLI |
| `offgit/server/store.py` | Transactions, CAS, idempotency, manifests, history, retention, gc |
| `offgit/server/blobs.py` | Content-addressed blob files, resumable uploads, free-space checks |
| `offgit/server/rpc.py` | Request dispatch, error mapping, locks |
| `offgit/server/schema.py`, `migrations/` | Connection pragmas, schema creation and checks, full verification |
| `offgit/server/backup.py`, `restore.py`, `export.py`, `migrate.py` | Admin operations |

## Project identity

`git remote get-url <remote>` (default `origin`; `--remote` overrides, and the choice is stored per
worktree) is canonicalized by `identity.canonicalize`:

| Remote URL | Canonical identity |
|---|---|
| `https://github.com/reflopai/reflop.git`, `git@github.com:reflopai/reflop.git`, `ssh://git@github.com/reflopai/reflop` | `github.com/reflopai/reflop` |
| `https://GitHub.com/ReflopAI/Reflop` | `github.com/reflopai/reflop` (GitHub owner/repo are case-insensitive) |
| `https://git.example.com/Team/Repo.git`, `git@git.example.com:Team/Repo` | `git.example.com/Team/Repo` (case kept) |
| `https://git.example.com:8443/a/b` | `https://git.example.com:8443/a/b` (non-default ports namespaced by scheme) |
| `git@github-work:o/r` | `github-work/o/r` unless `host_aliases` maps `github-work = "github.com"` |

The following are rejected rather than guessed: local paths, `file://`, `http://`, `git://`, remote
helpers, query strings, fragments, percent-encoding, whitespace, non-ASCII hosts, IPv6 literals,
`~` paths, and `.`/`..` segments. Userinfo is stripped before anything is stored or printed.

Known limitations: `git remote get-url` applies `url.<base>.insteadOf` rewrites, so the
*rewritten* URL is what counts. Generic SSH hosts treat `host:path` and `ssh://host/path` as the
same repository (forge convention). A GitHub rename or transfer produces a new identity, and
offgit never merges identities (see [server-setup.md#renames](server-setup.md#renames)).

Project key = `sha256("offgit:v1:" + canonical)`. The server recomputes it, re-validates the
canonical form, and enforces uniqueness of both values.

## Client state

`<absolute git dir>/offgit/`. For linked worktrees this is the worktree's own git dir, so each
worktree has independent bases.

```json
{
  "schema_version": 1,
  "project_id": "<sha256>",
  "canonical_remote": "github.com/reflopai/reflop",
  "remote_name": "origin",
  "server_id": "<uuid>",
  "server_epoch": "<uuid>",
  "last_seen_revision": 7,
  "files": {"PLAN.md": {"base_sha256": "<sha256>", "base_registered": true, "base_revision": 6}}
}
```

- A **base** is the last content verified identical on both sides. It advances only after a
  confirmed commit (the pushed hash), a verified download write, or an observed `L == R`
  during a mutating command. `status`, `diff` and `--dry-run` never create or modify state.
- A **lost** state file means first use: every difference becomes a conflict, and nothing is
  overwritten.
- `lock`: an exclusive `flock` serializing offgit writers in this worktree. Editors don't take it.
- `pending.json`: written durably *before* a mutation is sent (see "Unknown outcomes").
- `recovery/<operation-id>/journal.json` + `files/NNNN`: see "Pull journal".

## Server store (schema v2)

| Table | Content |
|---|---|
| `server_meta` | `server_id` (persistent), `server_epoch` (changes on restore), `schema_version`, restore provenance |
| `projects` | `id` (key), `canonical_remote` (unique), head `revision`, `large_keep_versions` |
| `blobs` | `sha256` → `size`, `pruned_at`; the bytes live in `blobs/<aa>/<sha256>` (content-addressed, deduplicated, immutable, verified on read) |
| `revisions` | `(project_id, revision)` → UTC timestamp, advisory device label, operation, request id |
| `revision_files` | complete immutable manifest per revision: `path`, `blob_sha256`, `registered`, `changed_revision` |
| `requests` | idempotency records (`request_id`, digest, stored response), newest 20,000 kept |

Tables are `STRICT`, with foreign keys enforced, WAL mode, `synchronous=FULL` and a bounded busy
timeout. A removal writes a tombstone (`registered=0`, keeping the last content hash), so history
stays complete. Re-registering a tombstoned path is allowed.

Blobs are never deleted, with one exception: versions of files over 1 GiB. For every path, the
current version plus `large_keep_versions` previous versions are kept (default 1, set with
`offgit retention N`, 0 allowed).
- Older versions are marked `pruned_at` in the same transaction and their files are deleted
  right after. History still lists them as `(pruned)`, and restoring one fails with
  `blob_pruned`.
- Raising N needs enough free space for N more copies of the project's large files. Pruned
  versions do not come back.

Schema 1 (0.1.4 and older) kept the bytes inside SQLite. `offgitd migrate` (run by the
installer) exports them to files, then `VACUUM`s.

**Large files.** Files ≤ 8 MiB still travel inline (base64 in the mutation). Larger ones are
streamed first with `blob_put` (resumable) and then referenced by hash in the mutation. `pull` and
`sync` download files of every size with `blob_get` into `.git/offgit/staging/` (resumable `.part`
files, verified, then renamed into place). Only `diff` uses inline `fetch` content. Memory use is bounded by the chunk size, not the file size.

### Mutation transaction

```
validate request (schema, sizes, base64, sha256)  ─ before any DB access
BEGIN IMMEDIATE
  requests[request_id] exists? → same digest: return stored response (replayed=true)
                               → different:   request_id_reused
  expected_server_epoch == server_epoch            else epoch_mismatch
  projects.revision == expected_revision (CAS)     else revision_conflict
  per path: registered + expected_sha256 == current else path_conflict
  compute new full manifest; all no-op → no new revision
  enforce collisions / max_paths / max_project_bytes
  inline blobs: free-space check, write files; streamed blobs: file must exist (blob_missing)
  INSERT OR IGNORE blobs; INSERT revision; INSERT manifest rows
  mark versions beyond retention pruned
  UPDATE projects SET revision=new WHERE revision=old (rowcount must be 1)
  INSERT requests(request_id, digest, response)
COMMIT     (any exception → ROLLBACK; nothing partial is ever visible)
unlink files of pruned blobs (under the exclusive blobs.lock; skipped if busy, gc retries)
```

Reads (`manifest`, `fetch`, `history`, `get_file`) each run inside one read transaction, so
the manifest and the bytes always come from the same snapshot. `fetch` pins an expected revision
and fails cleanly with `revision_changed` if the head moved.

## Reconciliation

`reconcile.classify(B, L, R)` per path (see the table in the module docstring and the spec):

| Condition | push | pull | sync | status |
|---|---|---|---|---|
| L = R | no-op, base := R | no-op, base := R | no-op | in sync |
| L ≠ B, R = B | upload | keep, report | upload | local ahead |
| L = B, R ≠ B | keep, report | download | download | remote ahead |
| L ≠ B, R ≠ B, L ≠ R | conflict | conflict | conflict | conflict |
| B unknown, L ≠ R | conflict | conflict | conflict | conflict |
| L missing | report missing | restore | restore | missing |
| unregistered on server | local kept, entry dropped | same | same | unregistered |
| unregistered + locally modified | kept, reported until `add` or `remove` acknowledges | | | unregistered_modified |

Any conflict or unsafe path (symlink, special file, nested repository, tracked, not ignored, too
large) blocks the **entire** invocation before any server mutation or file write. Explicit
resolution (`--prefer-local` / `--prefer-remote`) applies only to the named, currently
conflicted paths, requires confirmation, and still goes through CAS.

`push` and `sync` retry at most 3 times on `revision_conflict`. Each retry re-reads the
manifest, re-hashes local files and re-plans; a stale payload is never resent. Forced
resolutions are never retried: the user must look again.

**Partial pulls.** `pull PATH...` and `pull --select` drop every unselected file before the plan is
made. Those files cannot block the pull, and neither they nor their recorded bases change.
`diff --stat` and `--select` show the same `selection.Listing`. `--select` does not hold the
worktree lock while the user decides. Afterwards it plans again under the lock and compares each
selected file (state, server hash, local hash) with what was shown; if one differs, it asks again.
`pull PATH...` resolves its patterns again on every re-plan.

## Pull journal

Downloads are pinned to the planned revision, staged and verified (size + SHA-256). Then:

1. Ignore and tracked status and path safety are re-checked, and current local bytes are
   re-hashed. Any change aborts before any write.
2. Exact pre-write bytes of every target are copied to `recovery/<op>/files/`. The journal is
   written with fsync: target, expected base, pre-write hash, planned hash, backup location,
   temp name, and applied flag.
3. Each file is written atomically: temp file in the same directory, fsync, re-hash of the
   target, `os.replace` relative to the parent dirfd, fsync of the directory. The journal is
   updated after each file.
4. State is saved, the journal is marked complete, and the recovery directory is removed, unless
   it holds `--prefer-remote` displaced bytes, which are kept.

On a crash, the next mutating command recovers by inspecting actual bytes. Planned bytes on
disk advance the base. Pre-write bytes mean not applied. Anything else is left untouched,
reported, and the copies are kept. offgit never "rolls back" over a file someone edited since.

`sync` stages its downloads (pinned at revision N) **before** committing uploads with
`expected_revision = N`, then applies them. If the commit succeeds but local writes fail, the
result is exit 5 with an accurate report. Distributed atomicity between server and laptop is
impossible, but nothing claims success.

## Unknown outcomes (pending + settle)

Before sending a mutation, the client writes `pending.json`: request id, operation, epoch,
expected revision, and the bases to apply on commit. Payloads are not stored. If the transport
fails after sending:

1. The client immediately sends `settle_request(target_request_id)`. In one `BEGIN IMMEDIATE`
   transaction the server either returns the stored response (**committed**) or inserts an
   *abandoned* marker under that id (**abandoned**). The original request can then never commit
   later, because its id now has a different digest.
2. If settling also fails, the command exits 5 and keeps `pending.json`. The next mutating
   command (any of push/pull/sync/add/remove/restore) settles it first. `status` only reports it.

So a failure never means "definitely not committed" unless the server said so, and changed local
bytes are never resubmitted under an old request id.

## Locks

| Lock | Holder | Mode |
|---|---|---|
| `.git/offgit/lock` | every mutating client command | exclusive, non-blocking (second command fails fast) |
| `locks/backup.lock` | backup, forget/check, backup-init, restore | exclusive |
| `locks/maintenance.lock` | every RPC, snapshot creation | shared |
| `locks/maintenance.lock` | restore, migrate | exclusive (waits for in-flight RPCs, blocks new ones) |
| `locks/blobs.lock` | mutations, uploads, downloads, backup staging, export | shared |
| `locks/blobs.lock` | deleting blob files (pruning, `offgitd gc`) | exclusive |
| SQLite `BEGIN IMMEDIATE` | every mutation | serializes writers, CAS inside |

Lock order is always `backup.lock`, then `maintenance.lock`, then `blobs.lock`, so there are
no cycles.
