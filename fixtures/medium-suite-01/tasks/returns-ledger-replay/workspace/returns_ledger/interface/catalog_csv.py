"""Translate a CSV catalog into order line mappings."""

import csv

from ..core.errors import InputError

_HEADER = {"order_id", "line_id", "sku", "units"}


def read_order_lines(stream):
    reader = csv.DictReader(stream)
    columns = reader.fieldnames or []
    if len(columns) != len(_HEADER) or set(columns) != _HEADER:
        raise InputError("CSV order header must include order_id, line_id, sku and units")
    for row in reader:
        if None in row or any(value is None for value in row.values()):
            raise InputError(f"CSV order line {reader.line_num} has a missing or extra field")
        try:
            yield {**row, "units": int(row["units"])}
        except ValueError:
            raise InputError(f"CSV order line {reader.line_num} contains invalid units") from None
