"""JSON helpers shared between the two input formats."""

import json

from ..errors import CatalogError


def decode(text, label):
    try:
        return json.loads(text)
    except ValueError as error:
        raise CatalogError(f"invalid JSON in {label}") from error


def text_at(path):
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise CatalogError(f"cannot read {path.name}") from error
