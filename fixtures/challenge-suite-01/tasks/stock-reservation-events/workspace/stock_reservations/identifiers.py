import re

from .errors import StockError

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}\Z")


def identifier(value, caption):
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise StockError("invalid", f"{caption} must be a case-sensitive identifier")
    return value
