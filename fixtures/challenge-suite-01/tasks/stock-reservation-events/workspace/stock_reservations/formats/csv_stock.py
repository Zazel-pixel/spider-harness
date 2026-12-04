import csv

from ..errors import StockError


def read_stock(stream):
    rows = csv.DictReader(stream)
    if rows.fieldnames != ["warehouse", "sku", "on_hand"]:
        raise StockError("invalid", "unexpected opening stock CSV header")
    for row in rows:
        if set(row) != {"warehouse", "sku", "on_hand"} or None in row.values():
            raise StockError("invalid", "invalid opening stock CSV row")
        try:
            on_hand = int(row["on_hand"])
        except ValueError:
            raise StockError("invalid", "opening stock quantity is not an integer") from None
        yield dict(row, on_hand=on_hand)
