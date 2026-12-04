"""Count the most recent receipt states for operator dashboards."""


def status_totals(snapshot):
    totals = {status: 0 for status in ("accepted", "pending", "cancelled")}
    for row in snapshot["latest"]:
        totals[row["status"]] += 1
    return totals
