"""Editable state and a cheap transaction checkpoint."""

from dataclasses import dataclass, field


@dataclass
class LedgerState:
    latest: dict = field(default_factory=dict)
    claims: dict = field(default_factory=dict)
    stock: dict = field(default_factory=dict)

    def fork(self):
        return LedgerState(self.latest.copy(), self.claims.copy(), self.stock.copy())
