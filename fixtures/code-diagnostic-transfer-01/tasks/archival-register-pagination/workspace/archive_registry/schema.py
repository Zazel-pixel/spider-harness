SCHEMA = """
CREATE TABLE IF NOT EXISTS archives (
    ingest_seq INTEGER PRIMARY KEY AUTOINCREMENT,
    archive_id TEXT COLLATE BINARY NOT NULL UNIQUE,
    collection TEXT NOT NULL,
    kind TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    title TEXT NOT NULL,
    withdrawn INTEGER NOT NULL CHECK(withdrawn IN (0, 1))
);
CREATE INDEX IF NOT EXISTS feed_order ON archives (occurred_at DESC, archive_id DESC);
CREATE TABLE IF NOT EXISTS registry_metadata (
    name TEXT PRIMARY KEY,
    value BLOB NOT NULL
);
INSERT OR IGNORE INTO registry_metadata (name, value) VALUES ('cursor_key', randomblob(32));
"""
