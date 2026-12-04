# Internal queue rules

Take the snapshot at 2028-04-15. All `known_on` dates equal to or earlier than the snapshot count. Ignore later rows before selecting revisions. In each source, collapse exact duplicates (identical whole records). Do not choose arbitrarily between conflicting records at the selected revision.

One output row per case with a known notice. Choose the highest numeric notice revision. The age is the number of calendar days since the earliest known notice for the case. A conflicting notice still has this age and selected revision. For the selected notice's policy, consider known terms with `effective_from <= incident_on`. Choose the most recent `effective_from`, then the highest numeric revision at that date.

Use the first applicable rule:

1. Conflicting selected notices: REVIEW / CONFLICTING_NOTICE.
2. Withdrawn notice: CLOSED / WITHDRAWN.
3. No known terms for the policy ID: REVIEW / POLICY_UNAVAILABLE.
4. No terms effective by the incident date: CLOSED / OUT_OF_TERM.
5. Conflicting selected terms: REVIEW / CONFLICTING_TERMS.
6. Incident on or after the selected term's `end_before`: CLOSED / OUT_OF_TERM.
7. Type absent from `covered_types`: CLOSED / EXCLUDED_TYPE.
8. Notice currency differs from term currency: REVIEW / CURRENCY_MISMATCH.
9. A required document has conflicting records at its highest known numeric revision: REVIEW / CONFLICTING_EVIDENCE.
10. A required document has no known record or its selected revision is not `accepted`: HOLD / DOCUMENTS_MISSING.
11. Estimate at or above the selected term's manual threshold: REVIEW / LARGE_LOSS.
12. Otherwise: READY / ELIGIBLE.

Select evidence separately for each case and required document type. An extra document never affects triage. For READY only, subtract the deductible from the estimate and floor at zero, multiply by `share_bps / 10000`, round to cents (ties upward), then cap at the term's limit. Use a numeric zero when a ready case has no provisional amount. For all other cases leave the amount empty. Leave term revision empty for conflicting or withdrawn notices and when terms are missing or tied. Otherwise report the selected term revision, even if the outcome is OUT_OF_TERM.

Priority is P1 for REVIEW, P2 for HOLD aged at least 10 days, P3 for remaining HOLD, P4 for READY and P5 for CLOSED. Sort by priority ascending, age descending and case ID ascending. Keep the starter CSV column order.

The summary JSON uses exactly `snapshot_on`, `known_cases`, `counts_by_disposition` (REVIEW, HOLD, READY, CLOSED), `provisional_cents_by_currency` (one key per currency represented by READY cases) and `priority_top3` (first three case IDs in queue order). All counts and amounts are integers.
