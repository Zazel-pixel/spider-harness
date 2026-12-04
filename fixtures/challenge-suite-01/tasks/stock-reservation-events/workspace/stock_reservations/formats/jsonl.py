import json

from ..errors import StockError


def read_events(stream):
    for line_number, line in enumerate(stream, 1):
        if not line.strip():
            continue
        try:
            yield json.loads(line)
        except ValueError:
            raise StockError("invalid", f"invalid event JSON on line {line_number}") from None
