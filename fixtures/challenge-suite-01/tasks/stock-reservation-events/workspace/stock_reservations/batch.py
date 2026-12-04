from .engine import apply_event
from .events import event_from_row


def replay(state, rows):
    counts = {"applied": 0, "duplicates": 0, "stale": 0}
    for row in rows:
        counts[apply_event(state, event_from_row(row))] += 1
    return state, counts
