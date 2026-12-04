from .allocation import reserve
from .closing import close_reservation
from .events import HOLD
from .history import remember, seen_event
from .revisions import is_stale


def apply_event(state, event):
    if seen_event(state.history, event):
        return "duplicates"
    previous = state.reservations.get(event.reservation)
    if is_stale(previous, event):
        remember(state.history, event)
        return "stale"
    if event.action == HOLD:
        updated = reserve(state.stock, state.reservations, event)
    else:
        updated = close_reservation(state.stock, previous, event)
    state.reservations[event.reservation] = updated
    remember(state.history, event)
    return "applied"
