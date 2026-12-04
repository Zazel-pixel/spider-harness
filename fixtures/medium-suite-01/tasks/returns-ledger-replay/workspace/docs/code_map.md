# Modules and extension points

The CLI constructs the catalog once, then streams decoded mappings to `ReturnLedger`. The same service accepts mappings from other callers, so line and receipt validation lives under `core`.

`runtime/replay.py` projects one receipt into the state. `projection` contains pure calculations and formatting for claims, stock and snapshots. Keep JSON serialization at the interface boundary. The standalone dashboard tools consume published snapshots; they do not need an in-memory ledger.

Tests in this project exercise stable input, output and reporting contracts. The examples describe operational situations with separate input files, so they can be replayed in different combinations.
