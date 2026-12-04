"""Collapse stock rows into warehouse disposition totals."""

from collections import defaultdict


def warehouse_totals(snapshot):
    warehouses = defaultdict(lambda: {"restock": 0, "quarantine": 0})
    for row in snapshot["stock"]:
        warehouses[row["warehouse"]][row["disposition"]] += row["units"]
    return [{"warehouse": name, **totals} for name, totals in sorted(warehouses.items())]
