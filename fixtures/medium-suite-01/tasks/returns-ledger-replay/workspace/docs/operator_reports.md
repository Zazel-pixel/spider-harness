# Using the published snapshot

The warehouse view exposes physical handling by disposition and combines all SKUs within a warehouse. Use it for space planning rather than billing.

The order view combines current claimed units over all lines of an order. To reconcile a particular purchased line, inspect the raw claims rows.

The status view counts the effective receipt states including pending and cancelled returns. The sum of its counts is the number of return identifiers in the current snapshot.

```sh
python -m returns_ledger --orders examples/orders.csv --events examples/intake.jsonl > /tmp/returns-snapshot.json
python -m tools.dashboard /tmp/returns-snapshot.json
```
