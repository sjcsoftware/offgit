# Test report

Report for 0.1.5, run on 2026-12-02. For 0.1.7 (2026-12-26) the suite was run again on macOS with
Python from uv: 385 passed, 1 skipped (restic not installed), lint, format and mypy clean. The
progress line was also checked on a pseudo-terminal against a throttled server, and 0.1.7 and
0.1.6 were run against each other in both client/server directions.

**Environment:** Ubuntu 24.04 x86-64, Git 2.43.0, OpenSSH 9.6p1, SQLite 3.47.1 (uv CPython) /
3.45 (system), uv 0.11.14. restic 0.20.0 (official release binary, checksum verified) was put
on `PATH` for the real-restic run. No network, GitHub, Google, or real `~/.ssh` was used by any
test.

## Commands and results

```sh
uv sync --all-groups
uv run ruff check .              # All checks passed
uv run ruff format --check .     # 57 files already formatted
uv run mypy                      # Success: no issues found in 34 source files
uv run pytest -ra                # 286 passed, 1 skipped (restic not installed)
PATH=/path/to/restic:$PATH uv run pytest      # 287 passed
uv build && uv tool install dist/offgit-0.1.5-py3-none-any.whl   # offgit 0.1.5 (no offgitd on clients)
deploy/install-server.sh --dry-run                               # plan printed, exit 0
systemd-analyze verify deploy/*.service deploy/*.timer           # only "binary not installed here"
```

| Suite | Tests | Covers |
|---|---|---|
| `unit/test_identity.py` | 52 | HTTPS/SCP/SSH equivalence, credential redaction, GitHub case folding, generic-host case, ports namespaced, forks and hosts distinct, explicit aliases, 24 malformed URL forms, canonical re-validation |
| `unit/test_paths.py` | 33 | path grammar (traversal, absolute, `.git`, NFD, control, glob, backslash, temp marker), collisions (case, prefix), symlinked ancestor/target, FIFO, directory, size cap, nested repository, atomic write modes, hardlink policy |
| `unit/test_protocol.py` | 33 | duplicate keys, NaN, size cap, UTF-8, malformed/non-canonical base64, wrong hash/size, inline-size cap, 13 invalid request shapes, version mismatch (v1 refused), idempotency digest, limits fit the message cap, stream ops |
| `unit/test_config_reconcile.py` | 30 | config roundtrip and 0600, option-injection rejection, unknown keys, full three-way table, unregistered states, unsafe precedence, plan directions, named resolution |
| `unit/test_selection_patterns.py` | 55 | files, directories and globs, interactive input (numbers, ranges, quoting, invalid), directory overview, sizes |
| `unit/test_progress.py` | 4 | the live line with a fake clock: percent, speed falling to 0, resumed bytes, narrow terminals |
| `integration/test_git_root.py` | 10 | exact root vs subdirectory, symlinked root alias, not a repo, bare repo, linked worktree git dirs, missing origin and `--remote`, changed remote, ignore via Git (exclude, negation, `.gitignore`), literal pathspecs and `:(magic)`, submodule boundary |
| `integration/test_sync_flows.py` | 27 | init A, then pull on B (different path, SSH vs HTTPS) with exact bytes and clean `git status`; init refusals; `init -r DIR` selects only ignored, untracked regular files (tracked files and symlinks left out) and its refusals; `add -r DIR` skips already-registered files, re-run adds only new ones, and its refusals; same-basename isolation; empty/CRLF/binary/Unicode; no-op push sends nothing; A↔B edit cycle; push never downloads, pull never uploads; disjoint `sync`; same-file conflict blocks everything; first-use conflict; status/diff/dry-run never write; diff output; missing restored, not deleted; add/remove/discovery/re-add; unregistered-modified; history and restore as a new revision; `--prefer-local`/`--prefer-remote` with confirmation and recovery copies; symlink and missing-ignore-rule refusals; formerly-ignored-now-tracked; no unintended files; epoch change and rebaseline; lost state; metadata invisible to Git |
| `integration/test_failures.py` | 26 | rollback at all 7 transaction phases (push) and in init; idempotent replay and id reuse; stale CAS, path conflict, epoch mismatch; pinned fetch; corrupted blob; uninitialized server; DB busy timeout; two concurrent writer **processes**; dropped response after commit, then recovery; lost request abandoned and never resent; unreachable server; invalid response; download hash failure writes nothing; failure halfway through apply (journal, accurate status, resume); crash between file write and state save; crash before write; local edit during pull aborts; interrupted `init` re-run reports success |
| `integration/test_cli_ssh.py` | 16 | real `offgit` subprocess → fake `ssh` (argv validated) → real `offgitd rpc` subprocess: `init -f A B C`, repeated `-f`, `init -r DIR` and `add -r DIR` combined with `-f` (ambiguous extras refused), no-op output, JSON single document without ANSI and contents, exit codes 0/2/3/4/5, non-interactive confirmation, NO_COLOR/`--no-color`, credentials never logged, `configure` (failed check keeps config, injection refused, 0600, port), doctor/projects, version/help, diff/history, a 20 MiB file streamed through `ssh` both ways |
| `integration/test_pull_transfer.py` | 13 | a throttling `ssh` in front of the real server: a trickle that outlasts every timeout, a stall, no first byte, a dropped connection (manifest and content), resume, monotonic progress with duplicate blobs, few open files, the line on a pseudo-terminal, Ctrl-C, silence with `--json`/`--quiet`/no terminal |
| `integration/test_selection.py` | 22 | `diff --stat` (no content request, no local write, states, totals), partial pulls leave other files and bases alone, conflicts and unsafe files inside/outside the selection, `--prefer-remote`, dry run, server and local changes while choosing and before the download, the `--select` dialogue on a pseudo-terminal |
| `integration/test_backup_restore.py` | 15 | online snapshot during concurrent pushes; fake-restic success (args, env, health), no credentials in stage, failure and partial (exit 1/3) keep last success with redacted error, wrong/unrecorded repository refused, password-file mode, backup lock, forget args and refusal after failure, redaction; restore via `restic restore` hierarchy with new epoch, history, safety copy, then client rebaseline and resolve; tampered stage rejected; offline `snapshot` → `restore` CLI with confirmation; **real restic** roundtrip (skipped if restic is absent) |
| `integration/test_large_files.py` | 13 | streamed push/pull of files above the inline size (thresholds lowered), resume of a partial upload, server space precheck refuses before upload, confirmation for large files / project size / path count (`--yes`, non-interactive exit 2), retention prune and `pruned` history, restore of a pruned version refused, retention increase needs space, diff of a too-large file, schema v1 → v2 migration, backup skips files the cloud refuses and retries next run (health and `status` note), restore without the skipped file unregisters it, incomplete stage rejected, `gc` |
| `unit/test_devices_updater.py` | 34 | public-key parsing/fingerprints, device target and name validation, forced-command safety, authorized_keys add/remove/list (idempotent, comments preserved, 0600, legacy `offgit-server` lines), on-device script in a sandboxed HOME (key creation, host-key pin, conflict detection, hostile-label quoting), version compare, PyPI parsing, install-method detection, `offgit update` CLI, `offgitd update` refusal outside `/opt/offgit`, admin without access to the service user's `~/.ssh` falls back to sudo (0.1.1 regression), `offgitd update` runs the installer with umask 022 and the installer forces readable app files (0.1.2 regression) |
| `e2e/test_acceptance.py` | 1 | §12 acceptance scenario, CLI only (below) |
| `e2e/test_real_sshd.py` | 2 | unprivileged **real OpenSSH sshd** + `restrict,command=` key: configure/init/pull/push over real ssh; requested command not executed; PTY refused; port forwarding "administratively prohibited"; unauthorized key refused; unknown host key → exit 3; **`offgitd add`** over real SSH into a sandboxed device (key created, host key pinned, key authorized, `offgit configure` run remotely, re-run idempotent), the device syncs, `offgitd remove` revokes it (exit 3) |

### Acceptance scenario (automated, `tests/e2e/test_acceptance.py`)

1. Clones A (`https://…`) and B (`git@…:…`, different directory name) share the canonical remote.
2. `offgit init -f AGENTS.md PLAN.md TASKS.md` on A gives "Registered 3 files · revision 1".
3. B has no `.git/offgit`; `offgit pull` downloads exact bytes (CRLF and empty file included).
4. A modifies and pushes (revision 1 → 2). B's `status` shows `remote_ahead`. B pulls.
5. B edits and pushes; A pulls.
6. Both edit `AGENTS.md`. A pushes. B's push and pull exit 4 with no changes. `diff` shows both sides.
7. `pull --prefer-remote AGENTS.md` without `--yes` exits 2. With `--yes`, B's bytes are saved
   under `.git/offgit/recovery/`. Both sides are in sync.
8. `offgitd verify` and `snapshot`, then A pushes a newer edit, then `offgitd
   restore --yes` from the snapshot. A's push exits 5 ("rebaseline"). Both rebaseline. A's newer
   edit shows as a conflict, is pushed with `--prefer-local`, and B pulls it.
9. `offgitd export` writes a readable manifest and files.
10. `git status --porcelain --untracked-files=all` is empty in both clones, `git ls-files` lists
    only `README.md`, and every selected file is reported by `git check-ignore`.

## CI server job (runs as root on a GitHub Ubuntu 24.04 VM; gates every release)

`.github/workflows/ci.yml` → `server-install`:

1. installs the previous release with that release's own curl installer
2. upgrades to the commit under `umask 077` (the 0.1.2 failure mode)
3. checks that `/opt/offgit` is world-readable (755/644), that `offgitd` exists only in the server
   venv and in `/usr/local/bin`, that the reported version matches, and that `offgit` has no admin
   groups
4. as the normal `runner` admin account: `offgitd verify`, `info`, `devices` (re-exec via sudo)
5. `uv tool install .` as the "device", `offgitd add $USER@localhost` twice (idempotent), and no
   `offgitd` on the client
6. `offgit doctor`, `init`, `push`, `status` through the forced-command key; the key cannot run `id`
7. the pre-0.1.5 default limits are commented out in `server.toml`; a 50 MB file is pushed and
   pulled into a second clone over real SSH (`cmp`), then `offgitd verify` re-hashes it
8. `offgitd remove`, then `offgit status` exits 3

## Not run here (pending manual smoke tests)

- **Real Raspberry Pi 5** install over Tailscale: checklist in
  [server-setup.md](server-setup.md#pending-manual-smoke-test-real-pi).
- **Google Drive** via rclone: checklist in
  [backup-and-recovery.md](backup-and-recovery.md#pending-manual-smoke-test-google-drive).
- **macOS:** CI runs the suite on `macos-latest`. It was not executed locally for this report.
- **The installer as root** on a real system. Only `--dry-run` and syntax checks ran here,
  since no container runtime was available.
