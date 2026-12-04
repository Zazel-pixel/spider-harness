from .availability import remaining
from .errors import StockError
from .reservations import Reservation


def reserve(stock, reservations, event):
    key = event.warehouse, event.sku
    if key not in stock:
        raise StockError("unknown_location", "no opening stock row for warehouse and SKU")
    if event.quantity > remaining(stock, reservations, key):
        raise StockError("capacity", "insufficient available stock")
    return Reservation(event.warehouse, event.sku, event.quantity, event.revision)
