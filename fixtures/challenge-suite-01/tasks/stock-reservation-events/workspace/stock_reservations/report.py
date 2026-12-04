from .views import reservation_rows, stock_rows


def snapshot(state):
    return {"stock": stock_rows(state), "reservations": reservation_rows(state), "event_count": len(state.history)}
