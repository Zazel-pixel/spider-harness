# Input files

The catalog is UTF-8 CSV with the exact header site,timezone,capacity,closed_dates. Site identifiers and job identifiers start with an uppercase ASCII letter and contain up to 24 uppercase letters, digits or hyphens. Closed local dates are ISO dates separated by a pipe. An empty field lists no closures. Capacity is 1–16 crew units.

The work-order stream is UTF-8 JSON Lines. Its fields appear in schemas/event.schema.json. UTC knowledge dates include seconds and a literal Z. Local starts contain minutes and omit all offset information. All times refer to the specific event or site rather than the machine clock. Parse and validate every row structurally even when its knowledge timestamp is after the cutoff.

The previous plan uses the existing report CSV schema. Jobs are unique there. All three inputs remain read-only during a run.
