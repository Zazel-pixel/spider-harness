"""Read a ledger snapshot and report order, warehouse and status totals."""

import argparse
import json
from pathlib import Path

from returns_ledger.reporting.orders import order_totals
from returns_ledger.reporting.status import status_totals
from returns_ledger.reporting.warehouse import warehouse_totals


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    options = parser.parse_args()
    with options.snapshot.open(encoding="utf-8") as stream:
        snapshot = json.load(stream)
    print(json.dumps({
        "orders": order_totals(snapshot),
        "status": status_totals(snapshot),
        "warehouses": warehouse_totals(snapshot),
    }, sort_keys=True))


if __name__ == "__main__":
    main()
