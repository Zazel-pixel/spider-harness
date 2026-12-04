"""Read a stream without sorting it or discarding failure positions."""

import json

from ..core.errors import InputError


def read_receipts(stream):
    for line_number, line in enumerate(stream, 1):
        if line.strip():
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                raise InputError(f"Invalid JSON at receipt line {line_number}") from None
            yield raw
