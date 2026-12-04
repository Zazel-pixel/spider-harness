"""Summarize claimed units over all lines of each order."""

from collections import Counter


def order_totals(snapshot):
    totals = Counter()
    for claim in snapshot["claims"]:
        totals[claim["order_id"]] += claim["units"]
    return [{"order_id": key, "units": units} for key, units in sorted(totals.items())]
