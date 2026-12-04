# Example input batches

`intake.jsonl` contains two accepted receipts for items from the order catalog. Start there for a smoke run.

Subsequent example exports are separate files. The correction moves one receipt into quarantine. The cancel export removes its effect. The stale export arrives late, after the correction. The conflict file reuses the correction's revision with different content. The over-capacity file starts with a valid record and ends with a record that would oversubscribe a purchased line after intake.

The two error cases are useful for checking the CLI exit status and diagnostics. Open `docs/ledger_contract.md` for the expected state transitions when replaying these batches through the Python service.
