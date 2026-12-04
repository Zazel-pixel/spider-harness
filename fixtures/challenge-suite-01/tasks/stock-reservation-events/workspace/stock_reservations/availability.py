from .reservations import ACTIVE


def allocations(reservations):
    by_location = {}
    for reservation in reservations.values():
        if reservation.status == ACTIVE:
            key = reservation.location
            by_location[key] = by_location.get(key, 0) + reservation.quantity
    return by_location


def remaining(stock, reservations, key):
    return stock[key] - allocations(reservations).get(key, 0)
