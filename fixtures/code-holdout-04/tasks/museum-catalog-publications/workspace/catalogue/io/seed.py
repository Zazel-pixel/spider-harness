"""Validate the immutable accession register."""

from ..errors import CatalogError
from ..model import SeedObject
from ..schema import OBJECT_CODE, SLUG
from .jsonio import decode, text_at


def load_seed(path):
    rows = decode(text_at(path), "seed file")
    if not isinstance(rows, list):
        raise CatalogError("seed must contain an object list")
    result = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"code", "collection"}:
            raise CatalogError("invalid seed fields")
        code, collection = row["code"], row["collection"]
        if not isinstance(code, str) or OBJECT_CODE.fullmatch(code) is None or code in result:
            raise CatalogError("invalid or duplicate object code")
        if not isinstance(collection, str) or SLUG.fullmatch(collection) is None:
            raise CatalogError("invalid collection slug")
        result[code] = SeedObject(code, collection)
    return result
