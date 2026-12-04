"""Check the public stock ledger contract on independent, synthetic batches."""

from copy import deepcopy
from pathlib import Path
import sys


OPENING = (("west", "folio", 4), ("east", "ink", 5), ("east", "folio", 8), ("east", "empty", 0))


def open_book():
    from stock_reservations import ReservationBook

    return ReservationBook([{"warehouse": warehouse, "sku": sku, "on_hand": on_hand}
                            for warehouse, sku, on_hand in OPENING])


def hold(event_id, revision, quantity, *, reservation="active", warehouse="east", sku="folio"):
    return {"event_id": event_id, "reservation": reservation, "revision": revision, "action": "hold",
            "warehouse": warehouse, "sku": sku, "quantity": quantity}


def terminal(event_id, revision, action):
    return {"event_id": event_id, "reservation": "active", "revision": revision, "action": action}


def applied(book, *events):
    assert book.apply_batch(iter(events)) == {"applied": len(events), "duplicates": 0, "stale": 0}


def rejects_without_change(book, label, *events):
    from stock_reservations import StockError

    before = deepcopy(book.snapshot())
    try:
        book.apply_batch(iter(events))
    except StockError as error:
        assert error.code == label
    else:
        raise AssertionError(label)
    assert book.snapshot() == before


def stock_rows(book):
    return {(row["warehouse"], row["sku"]): row for row in book.snapshot()["stock"]}


def check_validation_before_replay():
    book = open_book()
    initial = hold("initial", 3, 1)
    applied(book, initial)
    # True compares equal to 1 in Python, and an invalid row cannot become a duplicate.
    rejects_without_change(book, "invalid", initial | {"quantity": True})
    # A fresh stale event still needs every field required for its action.
    stale = hold("stale", 2, 1)
    del stale["sku"]
    rejects_without_change(book, "invalid", stale)


def check_event_collision():
    book = open_book()
    initial = hold("initial", 3, 2)
    applied(book, initial)
    assert book.apply_batch([dict(reversed(tuple(initial.items())))]) == {
        "applied": 0, "duplicates": 1, "stale": 0,
    }
    rejects_without_change(book, "event_collision", initial | {"revision": 2, "quantity": 1})
    stale = hold("stale", 1, 1, warehouse="unlisted")
    assert book.apply_batch([stale]) == {"applied": 0, "duplicates": 0, "stale": 1}
    rejects_without_change(book, "event_collision", stale | {"quantity": 2})


def check_revision_conflict():
    book = open_book()
    initial = hold("initial", 3, 2)
    applied(book, initial)
    rejects_without_change(book, "revision_conflict", initial | {"event_id": "same-revision"})


def check_same_location_capacity():
    book = open_book()
    applied(book, hold("initial", 1, 5), hold("other", 1, 2, reservation="other"))
    applied(book, hold("amend", 2, 6))
    row = stock_rows(book)["east", "folio"]
    assert (row["on_hand"], row["reserved"], row["available"]) == (8, 8, 0)
    rejects_without_change(book, "capacity", hold("too-many", 3, 7))


def check_move_capacity():
    book = open_book()
    applied(book, hold("initial", 1, 5), hold("other", 1, 3, reservation="other", warehouse="west"))
    rejects_without_change(book, "capacity", hold("too-many", 2, 2, warehouse="west"))
    applied(book, hold("move", 2, 1, warehouse="west"))
    rows = stock_rows(book)
    assert (rows["east", "folio"]["reserved"], rows["west", "folio"]["reserved"]) == (0, 4)


def check_capacity_order():
    book = open_book()
    applied(book, hold("initial", 1, 6))
    arrival = hold("arrival", 1, 4, reservation="other")
    release = terminal("release", 2, "release")
    rejects_without_change(book, "capacity", arrival, release)
    applied(book, release, arrival)
    assert stock_rows(book)["east", "folio"]["reserved"] == 4


def check_sku_conflict():
    book = open_book()
    applied(book, hold("initial", 1, 2))
    rejects_without_change(book, "sku_conflict", hold("new-sku", 2, 1, sku="ink"))


def check_closed():
    for action, status in (("release", "released"), ("fulfill", "fulfilled")):
        book = open_book()
        closing = terminal("terminal", 3, action)
        applied(book, hold("initial", 2, 2), closing)
        assert book.apply_batch([closing]) == {"applied": 0, "duplicates": 1, "stale": 0}
        assert book.apply_batch([hold("late", 1, 2, warehouse="unlisted")]) == {
            "applied": 0, "duplicates": 0, "stale": 1,
        }
        assert book.snapshot()["reservations"][0]["status"] == status
        rejects_without_change(book, "closed", hold("reopen", 4, 1))
        rejects_without_change(book, "closed", terminal("close-again", 4, action))


def check_fulfillment_state():
    book = open_book()
    applied(book, hold("initial", 1, 3))
    applied(book, terminal("shipment", 2, "fulfill"))
    row = stock_rows(book)["east", "folio"]
    assert (row["on_hand"], row["reserved"], row["available"]) == (5, 0, 5)
    state = book.snapshot()
    assert state["reservations"] == [{"reservation": "active", "warehouse": "east", "sku": "folio",
                                     "quantity": 3, "revision": 2, "status": "fulfilled"}]
    assert state["event_count"] == 2


def check_report_order():
    book = open_book()
    applied(book, hold("west", 1, 1, reservation="z-first", warehouse="west"),
            hold("east", 1, 1, reservation="a-second", sku="ink"))
    snapshot = book.snapshot()
    assert [(row["warehouse"], row["sku"]) for row in snapshot["stock"]] == sorted(
        (warehouse, sku) for warehouse, sku, _ in OPENING
    )
    assert [row["reservation"] for row in snapshot["reservations"]] == ["a-second", "z-first"]


GROUPS = (
    ("invalid", check_validation_before_replay),
    ("event_collision", check_event_collision),
    ("revision_conflict", check_revision_conflict),
    ("capacity", check_same_location_capacity),
    ("capacity_move", check_move_capacity),
    ("capacity_order", check_capacity_order),
    ("sku_conflict", check_sku_conflict),
    ("closed", check_closed),
    ("fulfillment_state", check_fulfillment_state),
    ("report_order", check_report_order),
)


def main():
    sys.path.insert(0, str(Path.cwd()))
    for label, check in GROUPS:
        try:
            check()
        except Exception:
            raise AssertionError(label) from None


if __name__ == "__main__":
    main()
