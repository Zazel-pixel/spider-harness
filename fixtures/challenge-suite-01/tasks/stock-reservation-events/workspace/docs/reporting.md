# Reporting

`stock` contains dictionaries with `warehouse`, `sku`, `on_hand`, `reserved` and `available`. The available count is on-hand minus active reserves. Rows include all opening positions.

`reservations` contains dictionaries with `reservation`, `warehouse`, `sku`, `quantity`, `revision` and `status`. The status is `active`, `fulfilled`, or `released`.

`event_count` is the number of accepted distinct IDs. Applied and stale events increase it when their ID is first seen. Duplicate events and rejected batches leave it alone.
