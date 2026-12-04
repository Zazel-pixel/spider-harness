# Editorial workflow

The seed registers object codes and immutable collection slugs. Objects initially have no draft, approval or public entry. Replay events in their supplied order.

## Drafts and publication

- `submit` is a complete descriptive draft with a positive revision. A greater revision replaces the draft and clears its approval. A lower one is ignored with audit status `stale`. The same revision with identical normalized metadata leaves state unchanged with audit status `unchanged`. The same revision with different normalized metadata is an error.
- `approve` must name the current draft revision. `publish` must name that same revision and it must be approved. A publication freezes that revision's metadata. A later draft or approval does not change the public entry until a valid `publish` replaces it.
- `withdraw` must name the currently published revision. Draft and approval stay as they are, including an approval for a later draft. A withdrawn approved draft can be published again by a new event.
- An unknown object or nonexistent required revision is an error. For any event that changes state or explicitly approves the current draft, audit status is `applied`.

## Event identity and atomicity

Event IDs are opaque and case-sensitive. An existing ID replayed with identical normalized operation, object, revision and metadata is a no-op, with no second audit row. Reusing an ID for a different payload is an error. Classify a repeated ID before applying revision rules. All unique valid events, including `stale` and `unchanged`, create one audit row in the order they were processed.

`Catalog.apply(events)` applies the entire iterable as one batch. If any event fails, the catalogue, drafts, approval, audit and seen IDs stay as they were before the call. A successful `Catalog.snapshot()` returns independent data, so callers may change the returned lists and dictionaries without affecting the catalogue.

The CLI validates and applies a batch before publishing its output. Successful exports replace the destination atomically. An input or business error exits with status 2 and a `catalog error:` message on stderr, leaving a previous export byte-for-byte intact or leaving a previously absent destination absent.
