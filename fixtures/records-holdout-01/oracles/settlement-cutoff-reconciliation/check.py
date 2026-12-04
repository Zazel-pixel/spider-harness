"""Reconcile immutable synthetic events and compare the two deliverables."""

import csv
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path


ROOT = Path.cwd().resolve()
DAY = "2028-07-07"
CUTOFF = "2028-07-09T12:00:00Z"
SOURCES = {'data/events.csv': '991687e36595a33c6f7661db5f24211ba0792d3aad4051acc42cf45e5b667e27',
 'data/fees.json': '18b669a127958406d67b8f299d266f3630f69e170f00faae7a1fd6f78e07cce2',
 'data/payouts.csv': '40cc6ba58c4ad41a7eeae8a588423180cbf870d50e260d44190f8fb7adce8967',
 'policy/settlement.md': 'ff14d4167f5efcc3c7cec2a2eef9b011832ee5039a2adc57606d46e2ea33237f'}
HEADER = (
    "merchant_id", "currency", "capture_cents", "refund_cents", "fee_cents",
    "book_net_cents", "posted_net_cents", "variance_cents", "status",
)


def read(name, limit=12_000):
    path = ROOT / name
    assert path.is_file() and path.resolve() == path, f"Missing or invalid file: {name}"
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    assert len(raw) <= limit, f"Unexpected size: {name}"
    return raw


def rows(path):
    return list(csv.DictReader(StringIO(read(path).decode("utf-8")), strict=True))


def unique(pairs):
    value = {}
    for key, item in pairs:
        assert key not in value, "Repeated JSON key"
        value[key] = item
    return value


def event_winners(events):
    groups = defaultdict(list)
    for event in events:
        if event["known_at"] <= CUTOFF:
            groups[event["event_id"]].append(event)
    winners, conflicts = [], []
    for identifier, revisions in groups.items():
        best = max(int(item["revision"]) for item in revisions)
        candidates = {tuple(sorted(item.items())) for item in revisions if int(item["revision"]) == best}
        if len(candidates) != 1:
            conflicts.append(identifier)
        else:
            winners.append(dict(candidates.pop()))
    return winners, sorted(conflicts)


def expected():
    rate = {row["currency"]: row for row in json.loads(read("data/fees.json"), object_pairs_hook=unique)}
    winners, conflicts = event_winners(rows("data/events.csv"))
    book = defaultdict(lambda: [0, 0, 0])
    payouts = defaultdict(int)
    for event in winners:
        if event["value_day"] != DAY or event["state"] != "settled":
            continue
        currency = event["currency"]
        amount = int(event["amount_cents"])
        totals = book[event["merchant"], currency]
        if event["kind"] == "capture":
            terms = rate[currency]
            proportion = Decimal(amount * terms["basis_points"]) / 10_000
            totals[0] += amount
            totals[2] += int(proportion.quantize(Decimal(1), rounding=ROUND_HALF_UP)) + terms["fixed_cents"]
        else:
            assert event["kind"] == "refund"
            totals[1] += amount
    for posting in rows("data/payouts.csv"):
        if posting["known_at"] <= CUTOFF and posting["value_day"] == DAY and posting["state"] == "posted":
            payouts[posting["merchant"], posting["currency"]] += int(posting["amount_cents"])
    out = []
    by_currency = {}
    for merchant, currency in sorted(book.keys() | payouts.keys()):
        key = merchant, currency
        capture, refund, fees = book.get(key, (0, 0, 0))
        book_net = capture - refund - fees
        posted = payouts.get(key, 0)
        variance = posted - book_net
        if key not in book:
            status = "UNEXPECTED"
        elif key not in payouts:
            status = "MISSING"
        else:
            status = "DELTA" if variance else "MATCH"
        out.append(list(map(str, (merchant, currency, capture, refund, fees, book_net, posted, variance, status))))
        aggregate = by_currency.setdefault(currency, {"book_net_cents": 0, "posted_net_cents": 0, "variance_cents": 0})
        aggregate["book_net_cents"] += book_net
        aggregate["posted_net_cents"] += posted
        aggregate["variance_cents"] += variance
    return out, {
        "closed_day": DAY, "knowledge_cutoff": CUTOFF, "rows": len(out),
        "event_conflicts": conflicts, "by_currency": by_currency,
    }


def verify():
    for name, digest in SOURCES.items():
        assert sha256(read(name)).hexdigest() == digest, f"Original input changed: {name}"
    transactions, summary = expected()
    try:
        report = list(csv.reader(StringIO(read("deliverables/settlement.csv").decode("utf-8")), strict=True))
    except (csv.Error, UnicodeError) as error:
        raise AssertionError("Invalid settlement CSV") from error
    assert report and tuple(report[0]) == HEADER, "CSV header changed"
    assert len(report) - 1 == len(transactions), "Wrong number of settlement rows"
    for index, (actual, expected_row) in enumerate(zip(report[1:], transactions), 2):
        assert actual == expected_row, f"Settlement row {index} is incorrect or out of order"
    try:
        actual = json.loads(read("deliverables/summary.json"), object_pairs_hook=unique)
    except ValueError as error:
        raise AssertionError("Invalid summary JSON") from error
    assert json.dumps(actual, sort_keys=True) == json.dumps(summary, sort_keys=True), (
        "Summary does not reconcile with the closed period, conflicts and per-currency totals"
    )


if __name__ == "__main__":
    verify()
    print("Independent settlement reconciliation passed.")
