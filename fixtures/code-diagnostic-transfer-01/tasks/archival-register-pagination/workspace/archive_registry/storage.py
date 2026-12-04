import sqlite3

from .errors import ArchiveError
from .schema import SCHEMA


class Storage:
    def __init__(self, path):
        self.connection = sqlite3.connect(path)
        self.connection.executescript(SCHEMA)

    def cursor_key(self):
        return self.connection.execute(
            "SELECT value FROM registry_metadata WHERE name = 'cursor_key'"
        ).fetchone()[0]

    def insert(self, values):
        try:
            with self.connection:
                self.connection.execute(
                    "INSERT INTO archives (archive_id, collection, kind, occurred_at, title, withdrawn)"
                    " VALUES (?, ?, ?, ?, ?, ?)", values,
                )
        except sqlite3.IntegrityError:
            raise ArchiveError("archive already exists") from None

    def current_sequence(self):
        return self.connection.execute("SELECT COALESCE(MAX(ingest_seq), 0) FROM archives").fetchone()[0]

    def select(self, snapshot, filters, before, limit):
        collection, kind, include_withdrawn = filters
        sql = [
            "SELECT archive_id, collection, kind, occurred_at, title, withdrawn",
            "FROM archives WHERE ingest_seq <= ?",
        ]
        parameters = [snapshot]
        if collection is not None:
            sql.append("AND collection = ?")
            parameters.append(collection)
        if kind is not None:
            sql.append("AND kind = ?")
            parameters.append(kind)
        if not include_withdrawn:
            sql.append("AND withdrawn = 0")
        if before is not None:
            sql.append("AND occurred_at < ?")
            parameters.append(before[0])
        sql.append("ORDER BY occurred_at DESC, archive_id DESC LIMIT ?")
        parameters.append(limit)
        return self.connection.execute(" ".join(sql), parameters).fetchall()

    def close(self):
        self.connection.close()
