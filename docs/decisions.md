# Design decisions and deviations from the original specification

Priority order used for every choice: data integrity > safety > simplicity > developer
experience > performance.

## Deviations

1. **Pending mutations are settled, not resent.** The spec allowed "retry identical request ID
   and payload if safe, or query authoritative state". offgit stores only a minimal pending
   record (request id, operation, epoch, expected revision, the bases to apply), never the
   payload. Recovery uses a dedicated `settle_request` operation. In one `BEGIN IMMEDIATE`
   transaction it returns the committed response, or writes an *abandoned* marker under that
   request id, so a delayed original can never commit afterwards. This removes any chance of
   resubmitting stale bytes, avoids storing document copies in the pending record, and makes
   recovery a read-mostly operation.
2. **Glob metacharacters are rejected in paths** (`* ? [ ]`). Testing showed `git check-ignore`
   applies pathspec glob semantics in some situations (a tracked file matching a literal `*`
   name), and it refuses `GIT_LITERAL_PATHSPECS`. Rejecting these rare names is more predictable
   than approximating Git. Leading `:` (pathspec magic) is neutralized with a `./` prefix and
   tested.
3. **`--user` is optional** in `offgit configure`. That lets `--host` be an `~/.ssh/config` alias
   that already sets `User`. The spec listed `--user USER` in the signature, and it is still
   supported and documented.
4. **Restore clears idempotency records.** A restored database gets a new epoch, and its request
   history belongs to the old timeline. Clearing it guarantees that no old request id can be
   "replayed" against restored state.
5. **Backup stage lifetime.** The stage directory (`/var/lib/offgit/backup-stage`) is created,
   uploaded, and then removed in every run, including failures. The path stays stable for restic
   parent-snapshot detection, and no stale stage is ever left behind for a later run to mistake
   for fresh data.
6. **Unregistered-but-modified files don't block other work.** Removing a path on one device while
   another device has unpushed edits to it shows as `unregistered_modified` (red) on every
   push/pull/status, until the user re-registers it (`offgit add`) or acknowledges the removal
   (`offgit remove FILE` on that device). It is not a whole-operation conflict, because nothing
   offgit could do to that file would be destructive. The local bytes are always kept.
7. **Retention unit combines forget/prune/check.** One opt-in daily timer runs `forget`, and on
   Sundays also `--prune` and `check`. Neither timer is enabled by the installer.
8. **Server install via `curl … | sudo bash`.** The spec said to avoid `curl | sh`. The project
   owner chose a one-line installer anyway. Mitigations: it is fetched over HTTPS from this
   repository only; the whole script is wrapped in `main` so a truncated download runs nothing;
   it refuses non-bash shells; `--version` refs are validated; `--dry-run` works without root;
   and the documented alternative is to download, read, then run it. The hardened system layout
   (dedicated user, root-owned `/opt/offgit`) is unchanged.
9. **`offgitd add` runs from the server.** The server already has SSH access to the owner's
   devices, so onboarding goes server → device: the device key is generated *on the device*
   (the private key never moves), only its public key is read back, and the server's own host
   key is pinned on the device. The admin's SSH setup is used as-is (prompts allowed). The
   single privileged write goes through `sudo -u offgit offgitd keys add`, which re-validates
   the key and refuses any forced command other than `… rpc`.
10. **Self-update.** `offgit update` reinstalls through whatever installed it (uv tool, pipx,
    venv pip) and refuses system-Python installs. `offgitd update` downloads the release's own
    installer over HTTPS and runs it as root. The installer takes a store snapshot before
    touching the application.
11. **One package, server entry point created by the installer.** `offgit` on PyPI only
    installs the client command. `offgitd` is written into `/opt/offgit/venv/bin` by
    `install-server.sh`, so laptops never get a server command that cannot work there.
12. **Release gate.** `release.yml` runs the whole CI workflow (unit/integration/e2e on Linux and
    macOS, plus a real root install/upgrade/admin/SSH job on Ubuntu 24.04) and publishes only
    if all of it passes.
13. **No size caps; disk space is the limit** (0.1.5). Until 0.1.4 every byte travelled as
    base64 inside one JSON message and lived in SQLite, so files were capped at 8 MiB and
    projects at 32 MiB / 256 paths.
    - Files over 8 MiB are now streamed raw and resumably, and stored as content-addressed files
      next to the database.
    - Uploads are refused up front when the server lacks the space.
    - The client asks before a file goes over 1 GiB, a project over 5 GiB, or 512 files.
    - Old versions of files over 1 GiB are pruned beyond a per-project retention (default: the
      current version plus 1 previous one), so a frequently changed 20 GiB file cannot fill the
      disk.
    - Paths stay capped at 10,000 per project, because a manifest must still fit one 64 MiB
      JSON message.
    - The administrator can set lower `[limits]`.

## Notable choices within the spec

- **Hatchling** build backend, `src/` layout, `uv` for development; runtime dependencies are only
  Typer and Rich.
- **`init -f A B C`** is implemented by treating extra positional arguments after `-f` as more
  files. Repeated `-f` also works. Tested through the real CLI.
- **`init -r DIR`** expands a directory with `git ls-files --others --ignored --exclude-standard`,
  so Git alone decides what is ignored. Tracked files are left out; symlinks, other non-regular
  files and nested repositories are skipped with a warning. Each file is still re-checked like an
  explicit `-f` path. Extra positional arguments go to `-r` when only `-r` is given; with both
  flags they are refused as ambiguous.
- **`add -r DIR`** expands directories the same way. Files under the directory that are already
  registered are skipped rather than refused, so re-running it only registers new files; an
  explicitly named file that is already registered is still refused. Bare arguments to `add` are
  files, except when only `-r` is given, matching `init`.
- **`pull` streams everything** instead of reading small files from an inline `fetch` response.
  One path gives exact byte counts, resume for every size and no base64 overhead, at the cost of
  one extra short request that checks the revision. `diff` keeps the inline path because it must
  not write to disk for ordinary files.
- **A stalled download is not retried automatically**, a dropped connection is. Waiting through
  further silent periods would look like the hang the limit exists to prevent.
- **Globs in `pull` and `diff --stat`** follow the shell (`*` stays within one directory, `**`
  crosses them), except that `*` also matches dotfiles, which are common here. A glob that names
  a directory takes everything below it. Registered paths never contain glob characters.
- **Every mutating command settles pending requests and recovers journals first.** Read-only
  commands (`status`, `diff`, `list`, `history`, dry runs) only report them and never write.
- **Full manifest per revision** (simple at ≤ 10,000 paths) rather than deltas. Tombstones keep the
  last blob hash, so history and restores never lose content.
- **Server epoch check before anything else** on mutating client commands. A restored server can
  never be written to by a client whose bases describe the old timeline.
- **No `--force`.** Conflict resolution is per named path and per direction only.
- **Branches share a registry** (keyed by remote identity), as specified.
