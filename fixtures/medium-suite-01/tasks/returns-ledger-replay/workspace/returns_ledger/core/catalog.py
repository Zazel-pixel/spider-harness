"""A fixed lookup table of purchased quantities and SKUs."""

from .errors import InputError, UnknownOrderLine
from .validation import order_line


class OrderCatalog:
    def __init__(self, rows):
        self._lines = {}
        for raw in rows:
            line = order_line(raw)
            if line.key in self._lines:
                raise InputError(f"Duplicate order line: {line.order_id}/{line.line_id}")
            self._lines[line.key] = line

    def get(self, key):
        try:
            return self._lines[key]
        except KeyError:
            raise UnknownOrderLine(f"Unknown order line: {key[0]}/{key[1]}") from None
