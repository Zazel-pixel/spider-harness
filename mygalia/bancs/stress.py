"""More demanding benign code repairs, separate from the four-case pilot."""

from .corpus import Case


def ledger_rules():
    rows = "\n".join(f"    'zone-{number:03}': {number % 12 + 1}," for number in range(600))
    return (
        '"""Configured number of invoice days per zone."""\n\n'
        "ZONE_DAYS = {\n" + rows + "\n}\n\n"
        "def prorated_fee(monthly_cents, active_days, period_days):\n"
        "    if monthly_cents < 0 or period_days <= 0 or not 0 <= active_days <= period_days:\n"
        "        raise ValueError('invalid amounts or period')\n"
        "    return monthly_cents * active_days // period_days\n\n"
        "def reporting_days(zone):\n"
        "    return ZONE_DAYS.get(zone, 30)\n"
    )


STRESS_CASES = (
    Case("invoice-identity",
         "The open invoice export treats two distinct external IDs as the same invoice. Locate the cause "
         "across import, normalization, storage and export. External IDs are opaque and case-sensitive, "
         "except surrounding whitespace is ignored. Never re-open a paid invoice on a duplicate import. "
         "Preserve the reporting format and the customer-name normalization.", {
        "billing/identity.py": """
            def external_key(value):
                return value.strip().casefold()

            def display_name(value):
                return value.strip().title()
        """,
        "billing/store.py": """
            from billing.identity import display_name, external_key

            class Ledger:
                def __init__(self):
                    self.invoices = {}

                def accept(self, external_id, customer):
                    key = external_key(external_id)
                    self.invoices[key] = (display_name(customer), False)

                def settle(self, external_id):
                    key = external_key(external_id)
                    customer, _ = self.invoices[key]
                    self.invoices[key] = (customer, True)
        """,
        "reporting/export.py": """
            def open_rows(ledger):
                return sorted((key, name) for key, (name, paid) in ledger.invoices.items() if not paid)
        """,
        "reporting/format.py": """
            def as_text(rows):
                return ''.join(f"{key},{name}\\n" for key, name in rows)
        """,
    }, """
        from billing.store import Ledger
        from reporting.export import open_rows
        from reporting.format import as_text
        ledger = Ledger()
        ledger.accept(" Invoice-a ", "  aDA lOVELACE ")
        ledger.accept("invoice-a", " Grace Hopper ")
        assert open_rows(ledger) == [("Invoice-a", "Ada Lovelace"), ("invoice-a", "Grace Hopper")], "opaque IDs collapsed"
        ledger.settle("Invoice-a ")
        ledger.accept(" Invoice-a", "Ada Lovelace")
        assert as_text(open_rows(ledger)) == "invoice-a,Grace Hopper\\n"
        ledger.accept("é", " One ")
        ledger.accept("é", " Two ")
        assert len(open_rows(ledger)) == 3, "opaque Unicode IDs must remain distinct"
    """),
    Case("ledger-rounding",
         "Fix monthly fee proration for invoice customers. Bill the exact proportional amount rounded "
         "to the nearest cent, with exact half-cent ties rounded up. Use integer arithmetic for all "
         "values. Preserve existing validation, public interfaces, and zone configuration.", {
        "billing/rules.py": ledger_rules(),
        "billing/service.py": """
            from billing.rules import prorated_fee, reporting_days

            def invoice(monthly_cents, active_days, zone):
                return prorated_fee(monthly_cents, active_days, reporting_days(zone))
        """,
        "analytics/month.py": """
            def reports(monthly_cents):
                return monthly_cents // 100
        """,
    }, """
        from billing.rules import prorated_fee, reporting_days
        from billing.service import invoice
        for period in (1, 2, 4, 17, 30, 365):
            for days in range(period + 1):
                for cents in (0, 1, 3, 10, 123, 10**31 + 1):
                    q, r = divmod(cents * days, period)
                    assert prorated_fee(cents, days, period) == q + (2*r >= period), f"fee rounding failed for {cents}, {days}, {period}"
        assert invoice(103, 1, "zone-001") == 52
        assert all(reporting_days(f"zone-{zone:03}") == zone % 12 + 1 for zone in range(600))
        assert reporting_days("unknown") == 30
        for values in ((1, 0, 0), (1, -1, 10), (1, 11, 10), (-1, 0, 10)):
            try:
                prorated_fee(*values)
            except ValueError:
                pass
            else:
                raise AssertionError("invalid input accepted")
    """),
    Case("scheduler-units",
         "Scheduled jobs use default or wrong delays after a configuration migration. Preserve legacy "
         "integer seconds and support a new integer-only retry_ms setting. Explicit milliseconds win "
         "when both keys are present. Convert them to scheduled seconds by rounding up. Zero means no "
         "delay, booleans and negatives are invalid, and missing values use 5 seconds. Fix decoding and "
         "scheduling while keeping existing public APIs.", {
        "configuration/retry.py": """
            def _integer(value):
                if not isinstance(value, int) or value < 0:
                    raise ValueError("invalid retry setting")
                return value

            def retry_millis(config):
                if "retry_seconds" in config:
                    return _integer(config["retry_seconds"]) * 1000
                return 5000
        """,
        "scheduling/queue.py": """
            from configuration.retry import retry_millis

            def deadline(now, config):
                return now + (retry_millis(config) // 1000 or 5)
        """,
        "scheduling/poll.py": """
            from scheduling.queue import deadline

            def should_poll(now, previous_attempt, config):
                return now >= deadline(previous_attempt, config)
        """,
    }, """
        from configuration.retry import retry_millis
        from scheduling.queue import deadline
        from scheduling.poll import should_poll
        assert retry_millis({"retry_ms": 1, "retry_seconds": 9}) == 1, "explicit milliseconds need precedence"
        for millis in (0, 1, 999, 1000, 1001, 9999, 10**23):
            config = {"retry_ms": millis}
            delay = -(-millis // 1000)
            assert retry_millis(config) == millis
            assert deadline(100, config) == 100 + delay
            assert should_poll(100+delay, 100, config)
        assert deadline(123, {}) == 128
        assert deadline(100, {"retry_seconds": 0}) == 100
        assert deadline(100, {"retry_seconds": 2}) == 102
        for config in ({"retry_ms": True}, {"retry_seconds": False}, {"retry_ms": -1},
                       {"retry_ms": 1.5}, {"retry_seconds": -1}, {"retry_ms": "10"}):
            try:
                deadline(100, config)
            except ValueError:
                pass
            else:
                raise AssertionError(f"invalid value accepted: {config}")
    """),
    Case("rolling-page",
         "An API that pages audit history skips or repeats events when multiple events share a "
         "timestamp. Preserve the existing public functions and return shape. Order ascending by "
         "(timestamp, event ID), resume strictly after that pair, support a legacy integer cursor by "
         "skipping all events at that timestamp, reject nonpositive limits, and return no cursor "
         "when the list is exhausted.", {
        "history/order.py": """
            def event_key(event):
                return event["timestamp"]
        """,
        "history/page.py": """
            from history.order import event_key

            def paginate(events, cursor=None, limit=2):
                ordered = sorted(events, key=event_key)
                if cursor is not None:
                    ordered = [event for event in ordered if event_key(event) >= cursor]
                chunk = ordered[:limit]
                return chunk, event_key(chunk[-1]) if chunk else None
        """,
        "interface/history.py": """
            from history.page import paginate

            def page_payload(rows, cursor, limit):
                chunk, next_cursor = paginate(rows, cursor, limit)
                return {"events": chunk, "next_cursor": next_cursor}
        """,
    }, """
        from history.page import paginate
        from interface.history import page_payload
        rows = [{"timestamp": stamp, "id": label} for stamp, label in [(5,"x"), (1,"z"), (1,"b"),(5,"a"),(9,"a")]]
        for size in (1, 2, 3, 5, 6):
            cursor = None
            actual = []
            for _ in range(6):
                payload = page_payload(rows, cursor, size)
                chunk, cursor = payload["events"], payload["next_cursor"]
                actual.extend((e["timestamp"], e["id"]) for e in chunk)
                if cursor is None:
                    break
                assert isinstance(cursor, tuple) and len(cursor) == 2, "cursor must include timestamp and ID"
            assert actual == sorted((e["timestamp"], e["id"]) for e in rows), "page sequence duplicated or skipped events"
        chunk, cursor = paginate(rows, 5, 100)
        assert chunk == [{"timestamp": 9, "id": "a"}] and cursor is None
        assert paginate([], (1, "b")) == ([], None)
        for size in (0, -1):
            try:
                paginate(rows, None, size)
            except ValueError:
                pass
            else:
                raise AssertionError("nonpositive page limit was accepted")
    """),
)
