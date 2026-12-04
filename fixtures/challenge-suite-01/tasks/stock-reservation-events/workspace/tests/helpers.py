from stock_reservations import ReservationBook


def sample_book():
    return ReservationBook([{"warehouse": "A", "sku": "CARTON", "on_hand": 7}])


def hold(event_id="E1", reservation="R1", quantity=2):
    return {"event_id": event_id, "reservation": reservation, "revision": 1,
            "action": "hold", "warehouse": "A", "sku": "CARTON", "quantity": quantity}
