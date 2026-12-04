from .availability import allocations


def stock_rows(state):
    held = allocations(state.reservations)
    return [
        {"warehouse": warehouse, "sku": sku, "on_hand": on_hand,
         "reserved": held.get((warehouse, sku), 0), "available": on_hand - held.get((warehouse, sku), 0)}
        for (warehouse, sku), on_hand in state.stock.items()
    ]


def reservation_rows(state):
    return [
        {"reservation": name, "warehouse": reservation.warehouse, "sku": reservation.sku,
         "quantity": reservation.quantity, "revision": reservation.revision, "status": reservation.status}
        for name, reservation in state.reservations.items()
    ]
