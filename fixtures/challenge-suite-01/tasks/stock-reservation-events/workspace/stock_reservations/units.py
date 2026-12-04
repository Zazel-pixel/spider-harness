from .errors import StockError

MAX_UNITS = 1_000_000


def units(value, caption, *, minimum=0):
    if type(value) is not int or not minimum <= value <= MAX_UNITS:
        raise StockError("invalid", f"{caption} must be an integer from {minimum} to {MAX_UNITS}")
    return value


def revision(value):
    if type(value) is not int or value < 1:
        raise StockError("invalid", "revision must be a positive integer")
    return value
