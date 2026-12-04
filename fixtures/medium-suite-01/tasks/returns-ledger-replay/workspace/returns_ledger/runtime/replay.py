"""Resolve and project a validated receipt into a working state."""

from ..core.resolution import should_apply
from ..projection.claims import validate_capacity
from ..projection.counters import add
from ..projection.stock import stock_effect


def apply_receipt(state, catalog, incoming):
    previous = state.latest.get(incoming.return_id)
    if not should_apply(previous, incoming):
        return
    order = catalog.get(incoming.order_key)
    effect = stock_effect(incoming, order)
    if effect is not None:
        key, units = effect
        validate_capacity(order, state.claims.get(order.key, 0) + units)
        add(state.claims, order.key, units)
        add(state.stock, key, units)
    state.latest[incoming.return_id] = incoming
