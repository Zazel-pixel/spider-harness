from dataclasses import dataclass

from .errors import StockError
from .identifiers import identifier
from .locations import location
from .schema import require_fields
from .units import revision, units

HOLD = "hold"
TERMINAL_ACTIONS = ("fulfill", "release")
COMMON = ("event_id", "reservation", "revision", "action")


@dataclass(frozen=True)
class Event:
    event_id: str
    reservation: str
    revision: int
    action: str
    warehouse: str | None = None
    sku: str | None = None
    quantity: int | None = None


def event_from_row(row):
    action = row.get("action") if hasattr(row, "get") else None
    if action == HOLD:
        require_fields(row, (*COMMON, "warehouse", "sku", "quantity"), "hold event")
        warehouse, sku = location(row["warehouse"], row["sku"])
        quantity = units(row["quantity"], "quantity", minimum=1)
    elif action in TERMINAL_ACTIONS:
        require_fields(row, COMMON, "terminal event")
        warehouse, sku, quantity = None, None, None
    else:
        raise StockError("invalid", "unknown reservation action")
    return Event(identifier(row["event_id"], "event_id"), identifier(row["reservation"], "reservation"),
                 revision(row["revision"]), action, warehouse, sku, quantity)
