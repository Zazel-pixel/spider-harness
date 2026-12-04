# Exchange format

The UTF-8 seed JSON file is a list of objects with exactly `code` and `collection`. Codes match `[A-Z]{2,5}-[0-9]{3,5}` and must be unique. Collection slugs consist of lowercase ASCII letters, digits and interior hyphens, beginning with a letter. Their length is 1–40.

Each nonblank line of the UTF-8 JSONL event file is an object with exactly `id`, `op`, `code` and `revision`, plus `metadata` only when `op` is `submit`. Available operations are `submit`, `approve`, `publish` and `withdraw`. `id` is a nonempty string of up to 100 characters, preserved exactly. Revisions and years are JSON integers. Booleans are invalid for numeric fields. Duplicate JSON object keys and nonfinite numbers are invalid throughout both input formats.

`metadata` has exactly `title`, `year` and `tags`.

- Normalize titles to Unicode NFC and collapse whitespace runs to one ASCII space, trimming both ends. The result must contain 1–160 characters.
- Years range from 1 to 2200 inclusive.
- Tags are a list of at most 12 nonempty strings. Strip whitespace and fold ASCII case to lowercase, then validate each as a 1–40-character slug using the collection slug rules. Sort and deduplicate the tags. The empty list is permitted.

The export is one JSON object with `catalog` and `audit` arrays. Catalogue rows have `code`, `collection`, `revision`, `title`, `year` and `tags`. Include only public entries and order them by object code. Audit rows have `id`, `op`, `code`, `revision` and `status` in event order. Object key order and insignificant JSON whitespace have no semantic meaning. Repeated exports of the same input are byte-identical.
