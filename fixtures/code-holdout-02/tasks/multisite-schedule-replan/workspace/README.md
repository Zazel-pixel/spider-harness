# Field Schedule

The dispatch team publishes a time-bounded plan for maintenance crews across independent workshops. The CLI reconciles a site catalog, a work-order event stream and the previous scheduled state. It publishes the new plan and a change report for the shift lead.

    mkdir -p /tmp/field-schedule-demo
    python3 -m field_schedule --sites examples/sites.csv --events examples/day-start.jsonl --previous examples/empty-plan.csv --as-of 2028-07-14T08:00:00Z --plan /tmp/field-schedule-demo/plan.csv --delta /tmp/field-schedule-demo/delta.json
    python3 -B -m unittest discover -s tests

The user-facing contract lives in [docs/planning-contract.md](docs/planning-contract.md). Import, clock, calendar, capacity, and report code live under [field_schedule](field_schedule/). The CLI needs Python 3.11 or newer and local IANA zone data.
