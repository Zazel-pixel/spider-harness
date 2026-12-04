"""Compute and validate the claimed total for one purchased line."""

from ..core.errors import CapacityExceeded


def validate_capacity(order, quantity):
    if quantity > order.units:
        raise CapacityExceeded(
            f"{order.order_id}/{order.line_id} claims {quantity} of {order.units} purchased units"
        )
