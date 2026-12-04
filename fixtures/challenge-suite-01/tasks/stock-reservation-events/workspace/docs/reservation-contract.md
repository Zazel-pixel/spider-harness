# Reservation contract

## Opening stock and events

`ReservationBook(opening_stock)` accepts opening rows with exactly `warehouse`, `sku`, and `on_hand`. Each location/SKU pair occurs once. Quantities must be integers between 0 and 1,000,000 inclusive; a hold quantity is at least 1. Identifiers are case-sensitive strings of 1–40 ASCII letters, digits, underscores or hyphens, beginning with a letter or digit. Booleans are not integers for quantities or revisions.

All events have `event_id`, `reservation`, `revision` (positive integer), and `action`. A `hold` additionally has exactly `warehouse`, `sku`, and `quantity`. `fulfill` and `release` have only the four common fields. Reject malformed events with `StockError.code == "invalid"` before considering revision or replay. A well-formed stale event does not need a known warehouse/SKU.

## Replay and revisions

Each `apply_batch` processes its iterable in order. An already accepted `event_id` with identical event fields is a duplicate regardless of the order of object keys. Reusing the ID with different valid fields raises `event_collision`, including if its revision is stale. Applied and stale events both reserve their IDs. An event with a smaller revision than the current reservation is stale. A fresh event ID with the current revision raises `revision_conflict`, even if the remaining fields match. A duplicate or stale event does not change stock or reservations.

`hold` creates a reservation, or amends its most recent active hold. A hold may change warehouse or quantity; it may not change SKU (`sku_conflict`). The chosen warehouse/SKU must be in opening stock (`unknown_location`). A terminal action for an unknown reservation raises `unknown_reservation`. A strictly newer event for an already released or fulfilled reservation raises `closed`. Lower revisions and exact duplicates retain the replay behavior above after closure.

## Capacity and closure

Only active holds reserve stock. An amendment replaces the previous active hold: evaluate the capacity of a same-location amendment after reclaiming that reservation’s old quantity, and evaluate a move against the free capacity at the destination. Reject insufficient capacity with `capacity`. Validate each event in order, even if a later release would create space. Release frees the held units. Fulfilment removes exactly the active quantity from on-hand stock and the reservation stops holding it. A terminal record retains the previous warehouse, SKU, and quantity along with the terminal revision and status.

## Commit and report

Commit all applied events and accepted event IDs only after the entire batch succeeds. If any row fails, or the iterable raises, stock, reservations and event history must stay at the prior committed state. Propagate a source-iterator exception. `apply_batch` returns a fresh dictionary with counts `applied`, `duplicates`, `stale`. Empty batches return zeros.

`snapshot()` returns the existing shape described in [Reporting](reporting.md). Stock rows sort by `(warehouse, sku)` and reservation rows by reservation ID. An opening stock row remains visible even when on-hand reaches zero. Other locations never appear because of stale events. Return detached values.
