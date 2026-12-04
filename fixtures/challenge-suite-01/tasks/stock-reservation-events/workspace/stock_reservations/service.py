from .batch import replay
from .inventory import initial_inventory
from .report import snapshot
from .state import State


class ReservationBook:
    """In-memory reservation ledger initialized from opening stock."""

    def __init__(self, opening_stock):
        self._state = State(initial_inventory(opening_stock))

    def apply_batch(self, events):
        self._state, counts = replay(self._state, events)
        return counts

    def snapshot(self):
        return snapshot(self._state)
