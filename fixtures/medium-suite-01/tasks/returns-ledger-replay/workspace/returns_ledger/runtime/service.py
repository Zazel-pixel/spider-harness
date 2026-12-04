"""Public stateful API for a return intake session."""

from ..core.catalog import OrderCatalog
from ..core.validation import receipt
from ..projection.snapshot import build_snapshot
from .replay import apply_receipt
from .state import LedgerState


class ReturnLedger:
    def __init__(self, order_lines):
        self._catalog = OrderCatalog(order_lines)
        self._state = LedgerState()

    def replay(self, records):
        for raw in records:
            apply_receipt(self._state, self._catalog, receipt(raw))

    def snapshot(self):
        return build_snapshot(self._state)
