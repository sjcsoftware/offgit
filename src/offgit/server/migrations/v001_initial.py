"""Initial schema (store schema version 1)."""

SQL = """
CREATE TABLE server_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
) STRICT;

CREATE TABLE projects (
    id               TEXT PRIMARY KEY CHECK (length(id) = 64),
    canonical_remote TEXT NOT NULL UNIQUE,
    revision         INTEGER NOT NULL CHECK (revision >= 1),
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
) STRICT;

CREATE TABLE blobs (
    sha256     TEXT PRIMARY KEY CHECK (length(sha256) = 64),
    size       INTEGER NOT NULL CHECK (size >= 0),
    data       BLOB NOT NULL,
    created_at TEXT NOT NULL,
    CHECK (length(data) = size)
) STRICT;

CREATE TABLE revisions (
    project_id    TEXT NOT NULL REFERENCES projects(id),
    revision      INTEGER NOT NULL CHECK (revision >= 1),
    timestamp_utc TEXT NOT NULL,
    device        TEXT,
    operation     TEXT NOT NULL,
    request_id    TEXT NOT NULL,
    PRIMARY KEY (project_id, revision)
) STRICT;

CREATE TABLE revision_files (
    project_id       TEXT NOT NULL,
    revision         INTEGER NOT NULL,
    path             TEXT NOT NULL,
    blob_sha256      TEXT NOT NULL REFERENCES blobs(sha256),
    registered       INTEGER NOT NULL CHECK (registered IN (0, 1)),
    changed_revision INTEGER NOT NULL,
    PRIMARY KEY (project_id, revision, path),
    FOREIGN KEY (project_id, revision) REFERENCES revisions(project_id, revision),
    CHECK (changed_revision >= 1 AND changed_revision <= revision)
) STRICT;

CREATE TABLE requests (
    request_id      TEXT PRIMARY KEY,
    project_id      TEXT NOT NULL,
    operation       TEXT NOT NULL,
    request_digest  TEXT NOT NULL,
    response_json   TEXT NOT NULL,
    created_at      TEXT NOT NULL
) STRICT;

CREATE INDEX requests_created ON requests(created_at);
"""
