# Intake operator runbook

1. Export an order catalog for all lines covered by this run.
2. Keep the unmodified exports ordered by warehouse feed arrival. Supply repeated `--events` options in that order. Each file commits as its own batch.
3. Save the command's report only after exit code zero. The CLI writes diagnostics to stderr and exits 2 on validation or file errors.
4. For a syntax issue, run `python -m tools.intake_counts PATH` on the offending file. For a conflict, use `python -m tools.receipt_history PATH RETURN_ID` and compare the earlier exports for that identifier.
5. The CLI holds state in memory. A new process starts with an empty ledger; archive the ordered inputs if you need to reconstruct an earlier snapshot.
