"""Immutable records shared by replay and projection."""

from dataclasses import dataclass


@dataclass(frozen=True)
class OrderLine:
    order_id: str
    line_id: str
    sku: str
    units: int

    @property
    def key(self):
        return self.order_id, self.line_id


@dataclass(frozen=True)
class Receipt:
    return_id: str
    order_id: str
    line_id: str
    revision: int
    status: str
    units: int
    warehouse: str
    disposition: str

    @property
    def order_key(self):
        return self.order_id, self.line_id
