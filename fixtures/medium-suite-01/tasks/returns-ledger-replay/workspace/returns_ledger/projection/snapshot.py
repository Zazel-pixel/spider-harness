"""Convert internal counters and receipts to stable JSON-ready rows."""


def build_snapshot(state):
    return {
        "latest": [
            {"return_id": key, "revision": record.revision, "status": record.status}
            for key, record in sorted(state.latest.items())
        ],
        "claims": [
            {"order_id": order, "line_id": line, "units": units}
            for (order, line), units in sorted(state.claims.items()) if units
        ],
        "stock": [
            {"warehouse": warehouse, "sku": sku, "disposition": disposition, "units": units}
            for (warehouse, sku, disposition), units in sorted(state.stock.items()) if units
        ],
    }
