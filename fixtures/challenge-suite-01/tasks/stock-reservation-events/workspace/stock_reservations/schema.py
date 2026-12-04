from collections.abc import Mapping

from .errors import StockError


def require_fields(row, keys, caption):
    if not isinstance(row, Mapping) or row.keys() != frozenset(keys):
        raise StockError("invalid", f"{caption} has unexpected or missing fields")
