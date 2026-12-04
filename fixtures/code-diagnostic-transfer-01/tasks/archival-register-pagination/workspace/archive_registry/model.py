from datetime import datetime
import re

from .errors import ArchiveError


KINDS = {"scan", "film", "audio"}
ARCHIVE_ID = re.compile(r"arc-[A-Za-z0-9][A-Za-z0-9-]{0,39}")
COLLECTION = re.compile(r"[a-z][a-z0-9-]{0,19}")
OCCURRED = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


def valid_position(occurred_at, archive_id):
    if (not isinstance(archive_id, str) or not ARCHIVE_ID.fullmatch(archive_id)
            or not isinstance(occurred_at, str) or not OCCURRED.fullmatch(occurred_at)):
        return False
    try:
        datetime.fromisoformat(occurred_at.removesuffix("Z"))
    except ValueError:
        return False
    return True


def query_filters(collection, kind, include_withdrawn):
    if collection is not None and (not isinstance(collection, str) or not COLLECTION.fullmatch(collection)):
        raise ArchiveError("invalid collection")
    if kind is not None and (not isinstance(kind, str) or kind not in KINDS):
        raise ArchiveError("invalid kind")
    if type(include_withdrawn) is not bool:
        raise ArchiveError("invalid withdrawn flag")
    return collection, kind, include_withdrawn


def archive_values(archive_id, collection, kind, occurred_at, title, withdrawn):
    query_filters(collection, kind, withdrawn)
    if collection is None or kind is None or not valid_position(occurred_at, archive_id):
        raise ArchiveError("invalid archive")
    if not isinstance(title, str) or not title.strip() or len(title) > 180:
        raise ArchiveError("invalid title")
    return archive_id, collection, kind, occurred_at, title, withdrawn
