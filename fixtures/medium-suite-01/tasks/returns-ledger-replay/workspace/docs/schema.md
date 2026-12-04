# Intake formats

Order catalogs are UTF-8 CSV files with a header. Each row has `order_id`, `line_id`, `sku`, and `units`. The catalog identifies a purchased line by both identifiers. SKUs may repeat across lines and orders.

Return exports are UTF-8 JSON Lines. Blank lines are permitted. Every nonblank line contains exactly these eight fields:

| Field | Type |
| --- | --- |
| return_id | Receipt identifier |
| order_id and line_id | Identifiers for the purchased line |
| revision | Positive integer |
| status | accepted, pending, or cancelled |
| units | Positive integer |
| warehouse | Warehouse identifier |
| disposition | restock or quarantine |

Identifiers start with an ASCII letter or digit. They may also contain dots, hyphens and underscores after the first character and are at most 64 characters. Identifiers are case-sensitive. Boolean and decimal values do not qualify as integers in JSON records.

Each snapshot uses three lists. Their row fields are `return_id, revision, status` for latest, `order_id, line_id, units` for claims, and `warehouse, sku, disposition, units` for stock.
