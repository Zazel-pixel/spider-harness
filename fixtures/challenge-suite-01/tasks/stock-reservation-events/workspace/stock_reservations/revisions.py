from .errors import StockError
from .reservations import ACTIVE


def is_stale(previous, event):
    if previous is None:
        return False
    if event.revision <= previous.revision:
        return True
    if previous.status != ACTIVE:
        raise StockError("closed", "the reservation is already closed")
    return False
