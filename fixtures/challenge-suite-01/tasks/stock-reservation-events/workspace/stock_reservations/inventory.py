from .errors import StockError
from .locations import location
from .schema import require_fields
from .units import units


def initial_inventory(rows):
    inventory = {}
    for row in rows:
        require_fields(row, ("warehouse", "sku", "on_hand"), "stock row")
        key = location(row["warehouse"], row["sku"])
        if key in inventory:
            raise StockError("invalid", "duplicate opening stock location")
        inventory[key] = units(row["on_hand"], "on_hand")
    return inventory
