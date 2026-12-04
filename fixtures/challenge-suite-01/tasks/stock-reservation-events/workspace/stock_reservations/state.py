from dataclasses import dataclass, field

from .events import Event
from .reservations import Reservation


@dataclass
class State:
    stock: dict[tuple[str, str], int]
    reservations: dict[str, Reservation] = field(default_factory=dict)
    history: dict[str, Event] = field(default_factory=dict)

    def copy(self):
        return State(dict(self.stock), dict(self.reservations), dict(self.history))
