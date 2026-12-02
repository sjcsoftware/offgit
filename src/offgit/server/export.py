"""Read-only human-readable export: ``manifest.json`` + ``files/<path>``."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from offgit.identity import project_key
from offgit.paths import Root
from offgit.server.store import RpcError, Store


class ExportError(Exception):
    pass


def resolve_project(store: Store, project: str) -> tuple[str, str]:
    row = store.conn.execute(
        "SELECT id, canonical_remote FROM projects WHERE id=? OR canonical_remote=?",
        (project, project),
    ).fetchone()
    if row is None:
        raise ExportError(f"no such project: {project}")
    return row[0], row[1]


def export_project(
    store: Store, project: str, destination: Path, revision: int | None = None
) -> dict[str, Any]:
    pid, canonical = resolve_project(store, project)
    if project_key(canonical) != pid:
        raise ExportError("stored project id does not match identity")
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    if any(destination.iterdir()):
        raise ExportError(f"{destination} is not empty")
    store.conn.execute("BEGIN")
    try:
        head = store.conn.execute("SELECT revision FROM projects WHERE id=?", (pid,)).fetchone()[0]
        rev = revision or head
        if not 1 <= rev <= head:
            raise ExportError(f"revision {rev} does not exist (head {head})")
        entries = store._manifest(pid, rev)
        files_dir = destination / "files"
        files_dir.mkdir(mode=0o700)
        manifest_files = []
        with Root(str(files_dir)) as root:
            for path, e in sorted(entries.items()):
                manifest_files.append(
                    {"path": path, "sha256": e.sha256, "size": e.size, "registered": e.registered}
                )
                if not e.registered:
                    continue
                try:
                    data = store._blob(e.sha256)
                except RpcError as exc:
                    raise ExportError(f"{path}: {exc.message}") from exc
                root.atomic_write(path, data, expected_sha256=None, max_bytes=max(len(data), 1))
    finally:
        if store.conn.in_transaction:
            store.conn.execute("COMMIT")
    manifest = {
        "schema_version": 1,
        "canonical_remote": canonical,
        "project_id": pid,
        "revision": rev,
        "files": manifest_files,
    }
    mpath = destination / "manifest.json"
    fd = os.open(mpath, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    return manifest
