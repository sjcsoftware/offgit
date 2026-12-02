# Security and threat model

## Assets and assumptions

- **Assets:** the selected documents (assumed non-sensitive project notes, but still private by
  default), their history on the Pi, and the backup credentials (restic password, rclone OAuth
  token).
- **Trust:** one owner, several devices. Every authorized device key can read and modify every
  project on the server. There are no per-project ACLs in v1. Device labels are advisory, not
  authentication.
- **Network:** the Pi is reachable only over Tailscale/SSH according to your tailnet ACLs. There
  is no HTTP API, no listening service of offgit's own, and no plaintext transport.
- **Not claimed:** multi-tenant isolation, protection from a compromised client account (it holds
  an authorized key and the files), protection from root on the Pi, or secret scanning. offgit
  uploads only files you explicitly list, but it does not inspect their contents.

## Controls

| Threat | Control |
|---|---|
| Uploading unintended files (`.env`, caches, weights) | Exact allowlist only; no globs or directories; each file must be untracked and ignored according to Git itself; offgit never enumerates ignored files |
| A remote or local path escaping the project | Strict path grammar (no absolute paths, `..`, `.git`, backslash, control characters, non-NFC); dirfd walk with `O_NOFOLLOW`/`O_DIRECTORY`; symlinks at the target or in any ancestor refused; nested repository boundaries refused |
| Malicious or corrupted server response | Strict JSON (duplicate keys, unknown fields, types), size caps, canonical base64, SHA-256 + size verified before any write, manifest paths re-validated on the client |
| Malicious client request | Same validation server-side, fixed operation allowlist, parameterized SQL, no caller-supplied filesystem paths, commands or credentials, and no filenames derived from request paths |
| Shell injection | `ssh` and `git` run with argv lists; the remote command is a fixed string; host, user, port, identity and binary path are validated (no leading `-`, restricted charset) |
| Arbitrary command execution via the RPC key | `restrict,command="... offgit-server rpc"`: verified that a requested `id` does not run, PTY is refused, and port forwarding is "administratively prohibited" (`tests/e2e/test_real_sshd.py`) |
| MITM / impostor server | `StrictHostKeyChecking=yes`, `BatchMode=yes`; the host key is enrolled out-of-band after a fingerprint check |
| Credential leakage | Remote URL userinfo is stripped before storing or printing; the client config holds no secrets; restic gets its password via a 0600 file, never in argv or env values; restic/rclone stderr is redacted and truncated; file contents never appear in logs (only `diff` prints content, on request) |
| Lost updates / races between devices | Server-side CAS on the project revision inside `BEGIN IMMEDIATE`, per-path expected hashes, bounded re-planning, idempotency keys |
| Ambiguous outcome after a disconnect | Durable pending record + atomic `settle_request` (committed or permanently abandoned) |
| Rollback / restored server | Server epoch rotates on restore; clients refuse to operate until `rebaseline` |
| Cloud provider compromise | restic client-side encryption; only the Pi holds the password and token |
| Destroying the only good backup | Versioned snapshots, retention refused after a failed backup, no automatic prune unless opted in, no automatic `unlock` |
| Privilege on the Pi | Dedicated `offgit` user without sudo, data 0700/0600, `UMask=0077`, root-owned application, sandboxed backup unit |

## Residual risks (by design or out of scope)

- **TOCTOU with a hostile local process** running as the same user. offgit walks directories
  through file descriptors, refuses symlinks with `O_NOFOLLOW`, and re-hashes the destination
  right before `os.replace`. A same-user process that swaps a directory or writes the file in the
  instant between that final re-hash and the rename can still win the race. Without a filesystem
  transaction this cannot be fully closed. Such a process already has full access to your files.
- **Concurrent editors.** Editors don't honor offgit's lock. offgit protects unsaved editor
  writes only to the extent that the bytes reached disk before the final re-hash. If a pull
  replaces a file your editor has open, the editor may warn about an external change. The exact
  pre-write bytes are kept only for `--prefer-remote` and for interrupted pulls.
- **Temp files.** A crash mid-write can leave `.<name>.offgit-tmp-<hex>` beside the file, and it
  may appear in `git status`. Journaled temps are removed on recovery. The `.offgit-tmp-` marker
  is reserved and can never be registered.
- **Hardlinks.** Replacing a hardlinked target creates a new inode. The other links keep the old
  content and are never modified.
- **Permissions.** New files are created 0600. Existing ordinary permission bits are preserved,
  setuid, setgid and sticky bits are dropped, and executable bits are never synced.
- **macOS Unicode.** Registry paths must be NFC. A file created with an NFD name (some macOS
  tools, older HFS+ volumes) is rejected with a rename hint. Paths that differ only by case or
  normalization are rejected as collisions, to stay safe on case-insensitive APFS.
- **SSD deletion.** Backup stages and temporary copies are removed after use, but secure deletion
  cannot be guaranteed on flash storage. Rely on full-disk encryption if that matters.
- **Shared registry across branches/worktrees** of the same remote is deliberate. Branch-specific
  documents are out of scope.
- **Server `root`, Google account takeover, or losing the restic password** are outside what
  offgit can mitigate. Keep account recovery and the password off the Pi.

## Reporting

Please report vulnerabilities privately via GitHub security advisories on
`sjcsoftware/offgit`, not in public issues.
