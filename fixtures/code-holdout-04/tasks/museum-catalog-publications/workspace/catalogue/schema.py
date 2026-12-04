"""Shared identifiers and event vocabulary."""

import re

OBJECT_CODE = re.compile(r"[A-Z]{2,5}-[0-9]{3,5}")
SLUG = re.compile(r"[a-z](?:[a-z0-9-]{0,38}[a-z0-9])?")
OPERATIONS = frozenset({"submit", "approve", "publish", "withdraw"})
EVENT_FIELDS = frozenset({"id", "op", "code", "revision"})
METADATA_FIELDS = frozenset({"title", "year", "tags"})
