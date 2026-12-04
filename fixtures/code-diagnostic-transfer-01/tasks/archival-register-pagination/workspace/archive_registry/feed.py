from .cursors import consume, issue
from .errors import ArchiveError
from .model import query_filters


FIELDS = ("archive_id", "collection", "kind", "occurred_at", "title", "withdrawn")


def page(storage, key, *, collection, kind, include_withdrawn, limit, cursor):
    filters = query_filters(collection, kind, include_withdrawn)
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ArchiveError("invalid page size")
    boundary = None if cursor is None else consume(key, cursor, filters)
    snapshot = storage.current_sequence()
    records = storage.select(snapshot, filters, boundary.position if boundary else None, limit + 1)
    continuation = None
    if len(records) > limit:
        last = records[limit - 1]
        continuation = issue(key, snapshot, (last[3], last[0]), filters)
    return {
        "records": [dict(zip(FIELDS, (*record[:-1], bool(record[-1])))) for record in records[:limit]],
        "next_cursor": continuation,
    }
