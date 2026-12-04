"""Convert imported descriptions to the editorial representation."""

from ..errors import CatalogError
from ..model import Metadata
from ..schema import METADATA_FIELDS, SLUG


def parse_metadata(value):
    if not isinstance(value, dict) or set(value) != METADATA_FIELDS:
        raise CatalogError("invalid metadata fields")
    title, year, tags = value["title"], value["year"], value["tags"]
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= 160:
        raise CatalogError("invalid title")
    if not isinstance(year, int) or not 1 <= year <= 2200:
        raise CatalogError("invalid year")
    if not isinstance(tags, list) or len(tags) > 12:
        raise CatalogError("invalid tags")
    cleaned = []
    for tag in tags:
        if not isinstance(tag, str) or SLUG.fullmatch(tag.strip().lower()) is None:
            raise CatalogError("invalid tag")
        cleaned.append(tag.strip().lower())
    return Metadata(title.strip(), year, tuple(cleaned))
