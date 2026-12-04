"""Behavioral acceptance checks; run with the candidate workspace as cwd."""

import json
from pathlib import Path
import random
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path.cwd()))

from returns_ledger import (
    CapacityExceeded, IdentityConflict, InputError, LedgerError, ReturnLedger,
    RevisionConflict, UnknownOrderLine,
)


def order(code, line, sku, capacity):
    return {"order_id": code, "line_id": line, "sku": sku, "units": capacity}


def event(code, order_id, line_id, revision, units, *, status="accepted",
          warehouse="NORTH", disposition="restock"):
    return {
        "return_id": code, "order_id": order_id, "line_id": line_id,
        "revision": revision, "units": units, "status": status, "warehouse": warehouse,
        "disposition": disposition,
    }


def latest(*rows):
    return [{"return_id": code, "revision": revision, "status": status}
            for code, revision, status in sorted(rows)]


def claims(*rows):
    return [{"order_id": a, "line_id": b, "units": n} for a, b, n in sorted(rows)]


def stock(*rows):
    return [{"warehouse": w, "sku": s, "disposition": d, "units": n} for w, s, d, n in sorted(rows)]


def raises_exact(expected, call):
    try:
        call()
    except expected as error:
        assert type(error) is expected
    else:
        raise AssertionError(f"Expected {expected.__name__}")


def revision_replacement(rng):
    capacity = rng.randrange(3, 35)
    reduced = rng.randrange(1, capacity)
    code = "X" + str(rng.randrange(100_000))
    product = "P" + str(rng.randrange(100_000))
    ledger = ReturnLedger([order(code, "B", product, capacity)])
    first = event("R", code, "B", 3, capacity)
    moved = event("R", code, "B", 6, reduced, warehouse="SOUTH", disposition="quarantine")

    ledger.replay([first, moved, first, dict(reversed(list(moved.items())))])
    assert ledger.snapshot() == {
        "latest": latest(("R", 6, "accepted")),
        "claims": claims((code, "B", reduced)),
        "stock": stock(("SOUTH", product, "quarantine", reduced)),
    }

    wait = {**moved, "revision": 7, "status": "pending", "units": capacity + 2}
    ledger.replay([wait])
    assert ledger.snapshot() == {"latest": latest(("R", 7, "pending")), "claims": [], "stock": []}

    restored = {**first, "revision": 14}
    ledger.replay([restored])
    assert ledger.snapshot()["claims"] == claims((code, "B", capacity))
    ledger.replay([{**restored, "revision": 15, "status": "cancelled"}])
    assert ledger.snapshot() == {"latest": latest(("R", 15, "cancelled")), "claims": [], "stock": []}


def revision_conflict(rng):
    n = rng.randrange(2, 20)
    ledger = ReturnLedger([order("X", "A", "P", n)])
    current = event("R", "X", "A", 8, n)
    ledger.replay([current])
    previous = ledger.snapshot()
    stale = {**current, "revision": 2, "order_id": "unregistered", "line_id": "other", "units": n + 4}
    ledger.replay([stale, current])
    assert ledger.snapshot() == previous
    for field, value in (("warehouse", "OTHER"), ("units", n - 1), ("status", "pending"),
                         ("order_id", "unregistered"), ("disposition", "quarantine")):
        raises_exact(RevisionConflict, lambda: ledger.replay([{**current, field: value}]))
        assert ledger.snapshot() == previous
    for invalid in ({**stale, "units": True}, {**stale, "status": "lost"},
                    {key: value for key, value in stale.items() if key != "warehouse"}):
        raises_exact(InputError, lambda: ledger.replay([invalid]))
        assert ledger.snapshot() == previous


def order_identity(rng):
    cap = rng.randrange(2, 20)
    ledger = ReturnLedger([order("X", "A", "P", cap), order("X", "B", "P", cap)])
    state = rng.choice(("pending", "cancelled"))
    initial = event("R", "X", "A", 1, cap, status=state)
    ledger.replay([initial])
    earlier = ledger.snapshot()
    for change in ({"line_id": "B"}, {"order_id": "missing"}):
        raises_exact(IdentityConflict, lambda: ledger.replay([{**initial, "revision": 2, **change}]))
        assert ledger.snapshot() == earlier
    new_missing = event("S", "X", "missing", 1, 1, status="pending")
    raises_exact(UnknownOrderLine, lambda: ledger.replay([new_missing]))
    assert ledger.snapshot() == earlier


def capacity_and_rollback(rng):
    n = rng.randrange(3, 40)
    ledger = ReturnLedger([order("X", "A", "P", n), order("X", "B", "P", n)])
    first = event("R", "X", "A", 1, n - 1)
    other = event("Z", "X", "B", 1, n)
    over = event("T", "X", "A", 1, 2, warehouse="WEST", disposition="quarantine")
    cancelled = {**first, "revision": 2, "status": "cancelled"}
    ledger.replay([first])
    previous = ledger.snapshot()

    raises_exact(CapacityExceeded, lambda: ledger.replay([other, over, cancelled]))
    assert ledger.snapshot() == previous
    raise_on_late_bad_schema = [other, {**over, "revision": 0}]
    raises_exact(InputError, lambda: ledger.replay(iter(raise_on_late_bad_schema)))
    assert ledger.snapshot() == previous
    raises_exact(RevisionConflict, lambda: ledger.replay([other, {**first, "units": n}]))
    assert ledger.snapshot() == previous

    ledger.replay([cancelled, over, other])
    expected = {
        "latest": latest(("R", 2, "cancelled"), ("T", 1, "accepted"), ("Z", 1, "accepted")),
        "claims": claims(("X", "A", 2), ("X", "B", n)),
        "stock": stock(("NORTH", "P", "restock", n), ("WEST", "P", "quarantine", 2)),
    }
    assert ledger.snapshot() == expected
    ledger.replay([])
    ledger.replay(iter([cancelled, over, other]))
    assert ledger.snapshot() == expected


def iterator_rollback(rng):
    qty = rng.randrange(3, 40)
    ledger = ReturnLedger([order("X", "A", "P", qty)])
    first = event("R", "X", "A", 1, qty)
    ledger.replay([first])
    earlier = ledger.snapshot()
    cancelled = {**first, "revision": 2, "status": "cancelled"}

    class InterruptedStream(Exception):
        pass

    def broken():
        yield cancelled
        raise InterruptedStream("truncated during transfer")

    raises_exact(InterruptedStream, lambda: ledger.replay(broken()))
    assert ledger.snapshot() == earlier
    ledger.replay([cancelled])
    assert ledger.snapshot() == {"latest": latest(("R", 2, "cancelled")), "claims": [], "stock": []}


def snapshot_order(rng):
    sizes = [rng.randrange(2, 25) for _ in range(3)]
    rows = [order("B", "1", "same", sizes[0]), order("A", "2", "same", sizes[1]),
            order("A", "1", "other", sizes[2])]
    receipts = [
        event("Z", "B", "1", 1, sizes[0]),
        event("A", "A", "2", 4, sizes[1]),
        event("M", "A", "1", 2, sizes[2], warehouse="EAST", disposition="quarantine"),
    ]
    expected = {
        "latest": latest(("A", 4, "accepted"), ("M", 2, "accepted"), ("Z", 1, "accepted")),
        "claims": claims(("B", "1", sizes[0]), ("A", "2", sizes[1]), ("A", "1", sizes[2])),
        "stock": stock(("NORTH", "same", "restock", sum(sizes[:2])),
                       ("EAST", "other", "quarantine", sizes[2])),
    }
    for _ in range(3):
        rng.shuffle(rows)
        rng.shuffle(receipts)
        ledger = ReturnLedger(rows)
        ledger.replay(iter(receipts))
        report = ledger.snapshot()
        assert report == expected
        report["latest"][0]["revision"] = -1
        report["claims"].clear()
        report["stock"][0]["units"] = -1
        assert ledger.snapshot() == expected


def cli_smoke():
    with tempfile.TemporaryDirectory(prefix="return-check-") as directory:
        root = Path(directory)
        orders_file = root / "orders.csv"
        orders_file.write_text("order_id,line_id,sku,units\nX,A,P,6\n")
        first, update = root / "first.jsonl", root / "update.jsonl"
        original = event("v", "X", "A", 1, 6)
        replacement = {**original, "revision": 2, "warehouse": "WEST", "disposition": "quarantine"}
        first.write_text(json.dumps(original) + "\n")
        update.write_text(json.dumps(replacement) + "\n" + json.dumps(original) + "\n")
        command = [
            sys.executable, "-B", "-m", "returns_ledger", "--orders", str(orders_file),
            "--events", str(first), "--events", str(update), "--compact",
        ]
        run = subprocess.run(command, capture_output=True, text=True, timeout=5)
        assert run.returncode == 0
        assert json.loads(run.stdout) == {
            "latest": latest(("v", 2, "accepted")), "claims": claims(("X", "A", 6)),
            "stock": stock(("WEST", "P", "quarantine", 6)),
        }


def main():
    checks = [
        ("revision replacement", revision_replacement),
        ("revision conflict and stale input", revision_conflict),
        ("order-line identity", order_identity),
        ("capacity and batch rollback", capacity_and_rollback),
        ("interrupted input rollback", iterator_rollback),
        ("snapshot grouping and isolation", snapshot_order),
    ]
    failures = []
    for index, (label, check) in enumerate(checks):
        try:
            for seed in range(18):
                check(random.Random(12701 + index * 101 + seed))
        except (AssertionError, LedgerError):
            failures.append(label)
    try:
        cli_smoke()
    except (AssertionError, LedgerError):
        failures.append("ordered CLI replay")
    assert not failures, "Replay contract failed: " + "; ".join(failures)


if __name__ == "__main__":
    main()
