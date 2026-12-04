from .errors import StockError


def close_reservation(stock, previous, event):
    if previous is None:
        raise StockError("unknown_reservation", "a terminal action needs a prior hold")
    return previous.close(event)
