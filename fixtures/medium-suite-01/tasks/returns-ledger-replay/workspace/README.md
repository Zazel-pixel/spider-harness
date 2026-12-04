# Returns Ledger

A small warehouse returns ledger. Replay each intake export in receipt order against a CSV order catalog, then archive the resulting JSON snapshot.

```sh
python -m returns_ledger --orders examples/orders.csv --events examples/intake.jsonl
python -m unittest discover -s tests
```

[Ledger contract](docs/ledger_contract.md) · [Input schema](docs/schema.md) · [Operations](docs/operations.md) · [Code map](docs/code_map.md)
