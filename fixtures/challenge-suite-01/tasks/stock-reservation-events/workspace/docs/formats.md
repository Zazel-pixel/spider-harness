# File formats

The opening file is UTF-8 CSV with header `warehouse,sku,on_hand`. The replay file is UTF-8 JSON Lines, one event object per nonblank line. The interface writes one JSON document with `counts` and `snapshot` on success. Input errors go to standard error and use exit status 2.

The library itself takes iterables of mappings, so producers can stream decoded rows directly rather than writing these files.
