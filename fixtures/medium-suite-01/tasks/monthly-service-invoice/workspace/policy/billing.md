# July usage billing

The invoice covers metered timestamps from 2027-07-01T00:00:00Z inclusive to 2027-08-01T00:00:00Z exclusive. All timestamps are UTC. Use the Northlake Books account in the roster. Select the greatest numeric revision for each event ID across the entire event table, before all other processing. Superseded records do not count as exclusions.

Assign each current event to the first matching exclusion, in this order:

1. `other_client` if its account is not the selected account.
2. `other_currency` if its currency differs from the roster currency.
3. `outside_period` if its timestamp is outside the invoice window.
4. `not_posted` if the event state differs from `posted`.
5. `no_rate` if the Rate Card has no exact row for its service code, the selected account's plan and invoice month. The rows are grouped by month beginning with April 2027. July rows are in rows 17–26.

Each included event goes in Invoice Detail in ascending event ID order. Keep the seven existing columns. The quantity in milli-units and the rate in cents per unit are both positive. A fee is a charge for the service `FEE` with 1,000 milli-units, priced using its Rate Card row. Calculate net cents as quantity multiplied by rate and divided by 1,000. Make the result negative for a credit. Round to integer cents, rounding a tie away from zero. For taxable services, calculate tax on the already rounded signed net, using the account's tax basis points (10,000 basis points = 100 percent). Apply the same rounding rule to tax. Non-taxable services have zero tax. A charge with a rounded net of zero is still included.

Write EventID, Service, UnitsMilli, RateCents, NetCents and TaxCents as literals. GrossCents in column G is the Excel sum of that row's net and tax using direct addition, for example `=E2+F2`. Put one formula with a stored numeric result in every included row. Preserve row 1 and retain the existing layout. Remove any stale records after the last included event.

On Invoice Totals, update only B2:B5. B2 and B3 are `SUM` formulas over columns E and F of Invoice Detail, each spanning exactly the populated detail rows. B4 is `=B2+B3`. B5 is `=IF(B4>0,"DUE","CREDIT")`. Write the stored results of all four formulas. Leave Rate Card, Audit Notes and the other XLSX package members intact. A text cell may use an inline string.

Write the summary JSON with exactly these top-level keys: `invoice_id`, `client_id`, `period` (YYYY-MM), `currency`, `included_events`, `excluded_by_reason`, `net_cents`, `tax_cents`, `gross_cents` and `status`. Use the exact ID in the account roster. Exclusions have the five keys above and nonnegative integer counts. Use integers for all amounts and counts. Use the workbook's totals and status.
