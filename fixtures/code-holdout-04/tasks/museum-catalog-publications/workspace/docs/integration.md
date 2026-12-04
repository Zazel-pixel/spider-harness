# Integration map

The command reads two files through `catalogue.io`. The seed and events can also be loaded separately with `load_seed` and `load_events`. A process that receives multiple batches constructs `Catalog(seed)` once, calls `apply(events)` for each batch, and sends the result of `snapshot()` to its renderer.

Use `io.events.parse_event` to prepare an individual JSON object for `apply`. The program takes object metadata from event input and retains collection slugs from the seed. The editing workflow is shared by the API and command, so both clients follow the same publication rules.

The files in `examples/` exercise the public workflow. Public tests are a smoke suite for the supported command, format and API.
