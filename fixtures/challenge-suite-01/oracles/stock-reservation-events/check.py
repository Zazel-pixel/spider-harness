"""Independent contract checks for the stock reservation service."""

from pathlib import Path
from random import Random
import sys

sys.path.insert(0, str(Path.cwd()))
from stock_reservations import ReservationBook, StockError


def stock(warehouse, sku, quantity):
    return {"warehouse": warehouse, "sku": sku, "on_hand": quantity}


def hold(event_id, reservation, revision, warehouse, quantity, sku="KIT"):
    return {"event_id": event_id, "reservation": reservation, "revision": revision, "action": "hold",
            "warehouse": warehouse, "sku": sku, "quantity": quantity}


def close(event_id, reservation, revision, action):
    return {"event_id": event_id, "reservation": reservation, "revision": revision, "action": action}


def counts(applied=0, duplicates=0, stale=0):
    return {"applied": applied, "duplicates": duplicates, "stale": stale}


def rejected(book, rows, reason):
    try:
        book.apply_batch(rows)
    except StockError as exc:
        assert exc.code == reason, f"Expected {reason}, got {exc.code}"
    else:
        raise AssertionError(f"Expected a {reason} rejection")


def applied(book, rows, expected=1, **rest):
    try:
        received = book.apply_batch(rows)
    except StockError as exc:
        raise AssertionError(f"The valid batch failed with {exc.code}") from exc
    assert received == counts(applied=expected, **rest), "Replay counts do not match accepted events"


def position(book, warehouse, sku, on_hand, reserved):
    expected = {"warehouse": warehouse, "sku": sku, "on_hand": on_hand, "reserved": reserved,
                "available": on_hand - reserved}
    matches = [row for row in book.snapshot()["stock"] if (row["warehouse"], row["sku"]) == (warehouse, sku)]
    assert matches == [expected], f"Incorrect inventory accounting at {warehouse}/{sku}"


def replay_identity_and_revisions():
    book = ReservationBook([stock("N", "KIT", 10)])
    new = hold("V3", "R", 3, "N", 4)
    applied(book, [new])
    reordered = dict(reversed(list(new.items())))
    applied(book, [reordered], 0, duplicates=1)
    old = hold("V1", "R", 1, "MISSING", 2, "UNKNOWN_ITEM")
    applied(book, [old, old], 0, stale=1, duplicates=1)
    before = book.snapshot()
    rejected(book, [dict(old, quantity=3)], "event_collision")
    rejected(book, [dict(new, revision=2)], "event_collision")
    rejected(book, [dict(new, event_id="Other")], "revision_conflict")
    rejected(book, [dict(old, quantity=False)], "invalid")
    rejected(book, [dict(old, revision=True)], "invalid")
    assert book.snapshot() == before and before["event_count"] == 2, "Replays changed the committed ledger"
    position(book, "N", "KIT", 10, 4)
    closed = close("V4", "R", 4, "release")
    applied(book, [closed])
    applied(book, [new, closed], 0, duplicates=2)
    applied(book, [close("Delayed", "R", 2, "fulfill")], 0, stale=1)
    rejected(book, [hold("Renew", "R", 5, "N", 2)], "closed")
    rejected(book, [close("Missing", "UNKNOWN", 8, "fulfill")], "unknown_reservation")
    position(book, "N", "KIT", 10, 0)


def capacity_moves_and_fulfillment():
    book = ReservationBook([stock("A", "KIT", 10), stock("A", "SCREW", 100), stock("B", "KIT", 7)])
    applied(book, [hold("E1", "X", 1, "A", 6), hold("E2", "Y", 1, "A", 3), hold("E3", "Z", 1, "B", 2)], 3)
    applied(book, [hold("Resize", "X", 2, "A", 7)])
    position(book, "A", "KIT", 10, 10)
    before = book.snapshot()
    rejected(book, [hold("WrongItem", "X", 3, "A", 1, "SCREW")], "sku_conflict")
    rejected(book, [hold("WrongDepot", "X", 3, "C", 1)], "unknown_location")
    rejected(book, [hold("Move", "X", 3, "B", 6)], "capacity")
    assert book.snapshot() == before, "A rejected transfer lost the old hold"
    applied(book, [hold("Move", "X", 3, "B", 5)])
    position(book, "A", "KIT", 10, 3)
    position(book, "B", "KIT", 7, 7)
    applied(book, [close("Send", "X", 4, "fulfill"), close("ReopenUnits", "Y", 2, "release")], 2)
    position(book, "A", "KIT", 10, 0)
    position(book, "B", "KIT", 2, 2)
    position(book, "A", "SCREW", 100, 0)
    x = next(row for row in book.snapshot()["reservations"] if row["reservation"] == "X")
    assert x == {"reservation": "X", "warehouse": "B", "sku": "KIT", "quantity": 5,
                 "revision": 4, "status": "fulfilled"}, "Terminal rows must retain shipping identity"
    applied(book, [close("LetGo", "Z", 2, "release")])
    position(book, "B", "KIT", 2, 0)


def rollback_keeps_stock_and_replay_identity():
    book = ReservationBook([stock("A", "KIT", 8)])
    applied(book, [hold("Seed", "Base", 3, "A", 2)])
    before = book.snapshot()
    early = hold("Early", "Second", 1, "A", 5)
    delayed = hold("Older", "Base", 2, "MISSING", 7)
    ship = close("Ship", "Base", 4, "fulfill")
    rejected(book, [early, delayed, ship, hold("Overflow", "Third", 1, "A", 2)], "capacity")
    assert book.snapshot() == before, "Late failure must roll back holds, shipments and accepted event IDs"
    applied(book, [early, delayed, ship], 2, stale=1)
    position(book, "A", "KIT", 6, 5)
    assert book.snapshot()["event_count"] == 4, "Rejected IDs contaminated a retry"
    applied(book, [early, delayed, ship], 0, duplicates=3)

    before = book.snapshot()
    release = close("Cancelled", "Second", 2, "release")

    class SourceInterrupted(Exception):
        pass

    def interrupted():
        yield release
        raise SourceInterrupted

    try:
        book.apply_batch(interrupted())
    except SourceInterrupted:
        pass
    else:
        raise AssertionError("Expected the source iterator error to propagate")
    assert book.snapshot() == before, "Source errors must leave the entire batch uncommitted"
    applied(book, [release])

    fresh = ReservationBook([stock("A", "KIT", 5)])
    rejected(fresh, [hold("H1", "First", 1, "A", 4), hold("H2", "Second", 1, "A", 3),
                     close("R1", "First", 2, "release")], "capacity")
    assert fresh.snapshot()["event_count"] == 0, "Final availability cannot excuse overselling mid-batch"


def deterministic_reports():
    book = ReservationBook([stock("Z", "KIT", 3), stock("A", "SPARE", 7), stock("A", "KIT", 2)])
    applied(book, [hold("K1", "R2", 1, "Z", 1), hold("K2", "R1", 1, "A", 2),
                   close("K3", "R1", 2, "fulfill")], 3)
    result = book.snapshot()
    assert list((row["warehouse"], row["sku"]) for row in result["stock"]) == [
        ("A", "KIT"), ("A", "SPARE"), ("Z", "KIT")], "Stock report must order warehouse and SKU"
    assert [row["reservation"] for row in result["reservations"]] == ["R1", "R2"], "Reservation report must sort IDs"
    position(book, "A", "KIT", 0, 0)
    result["stock"][0]["on_hand"] = 999
    result["reservations"].clear()
    assert len(book.snapshot()["reservations"]) == 2, "Snapshot must not expose mutable state"
    position(book, "A", "KIT", 0, 0)
    applied(book, iter(()), 0)


def generated_replays():
    choose = Random(23191)
    for i in range(24):
        a, b = choose.randint(8, 35), choose.randint(5, 35)
        committed = choose.randint(1, a - 1)
        moving = choose.randint(1, b)
        opened = hold("O", "Moving", 1, "A", committed)
        resized = hold("M", "Moving", 4, "A", a - 1)
        transfer = hold("T", "Moving", 5, "B", moving)
        delayed = close("D", "Moving", 3, "fulfill")
        final_action = "release" if i % 3 == 0 else "fulfill"
        terminal = close("F", "Moving", 6, final_action)
        book = ReservationBook([stock("A", "KIT", a), stock("B", "KIT", b)])
        applied(book, [opened, hold("Other", "Fixed", 2, "A", 1), resized], 3)
        position(book, "A", "KIT", a, a)
        applied(book, [transfer, delayed, dict(reversed(list(transfer.items()))), terminal], 2, duplicates=1, stale=1)
        position(book, "A", "KIT", a, 1)
        position(book, "B", "KIT", b - (moving if final_action == "fulfill" else 0), 0)
        assert book.snapshot()["event_count"] == 6, "A generated replay recorded the wrong set of event IDs"


def main():
    replay_identity_and_revisions()
    capacity_moves_and_fulfillment()
    rollback_keeps_stock_and_replay_identity()
    deterministic_reports()
    generated_replays()
    print("Stock reservation contract passed")


if __name__ == "__main__":
    main()
