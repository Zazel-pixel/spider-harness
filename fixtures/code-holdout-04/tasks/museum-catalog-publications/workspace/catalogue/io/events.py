"""Read a JSONL batch or build an event for the public Python API."""

from ..errors import CatalogError
from ..model import Event
from ..schema import EVENT_FIELDS, OBJECT_CODE, OPERATIONS
from .jsonio import decode, text_at
from .metadata import parse_metadata


def parse_event(row):
    if not isinstance(row, dict) or not EVENT_FIELDS <= row.keys():
        raise CatalogError("missing event fields")
    identifier, op, code, revision = (row[field] for field in ("id", "op", "code", "revision"))
    if not isinstance(identifier, str) or not 1 <= len(identifier) <= 100:
        raise CatalogError("invalid event ID")
    if not isinstance(op, str) or op not in OPERATIONS:
        raise CatalogError("invalid operation")
    if not isinstance(code, str) or OBJECT_CODE.fullmatch(code) is None:
        raise CatalogError("invalid event object code")
    if not isinstance(revision, int) or revision < 1:
        raise CatalogError("invalid revision")
    metadata = parse_metadata(row.get("metadata")) if op == "submit" else None
    return Event(identifier, op, code, revision, metadata)


def load_events(path):
    return [parse_event(decode(line, f"event line {number}"))
            for number, line in enumerate(text_at(path).splitlines(), 1) if line.strip()]
