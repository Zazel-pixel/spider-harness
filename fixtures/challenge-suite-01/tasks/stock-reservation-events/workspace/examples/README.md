# Example feeds

- `basic.jsonl` places and releases a hold.
- `retry.jsonl` sends the same event twice.
- `transfer.jsonl` moves a hold to a second warehouse.
- `fulfillment.jsonl` turns a hold into shipped stock.
- `same-bin-revision.jsonl` changes a quantity without moving it.
- `late-arrival.jsonl` delivers an older revision after a newer hold.
- `contention.jsonl` attempts two holds that cannot both fit.
- `collision.jsonl` reuses a transmission ID for a different action.
- `zero-bin.jsonl` tries to reserve in a warehouse with zero stock, using `stocktake.csv`.
