"""Check public reservation-contract invariants from the stock workspace root."""

from copy import deepcopy
from pathlib import Path
import sys


class FeedInterrupted(Exception):
    pass


def require(condition, label):
    if not condition:
        raise AssertionError(label)


def hold(event_id, revision, quantity):
    return {"event_id": event_id, "reservation": "hold-1", "revision": revision, "action": "hold",
            "warehouse": "east", "sku": "folio", "quantity": quantity}


def reordered(event):
    return dict(reversed(tuple(event.items())))


def require_counts(result, *, applied, duplicates, stale, label="batch_counters"):
    expected = {"applied": applied, "duplicates": duplicates, "stale": stale}
    require(type(result) is dict and result == expected and all(type(value) is int for value in result.values()),
            label)


def check_counters(book):
    empty = book.apply_batch(iter(()))
    require_counts(empty, applied=0, duplicates=0, stale=0)
    empty["applied"] = 99
    current = hold("accepted", 2, 3)
    stale = hold("late", 1, 1)
    mixed = book.apply_batch(iter((current, reordered(current), stale, reordered(stale))))
    require_counts(mixed, applied=1, duplicates=2, stale=1)
    require(mixed is not empty and empty["applied"] == 99, "batch_counter_freshness")
    require(book.snapshot()["event_count"] == 2, "batch_counters")

    repeated = book.apply_batch([reordered(stale)])
    require_counts(repeated, applied=0, duplicates=1, stale=0)
    require(repeated is not mixed and book.snapshot()["event_count"] == 2, "batch_counter_freshness")
    require_counts(mixed, applied=1, duplicates=2, stale=1, label="batch_counter_freshness")
    final_empty = book.apply_batch([])
    require_counts(final_empty, applied=0, duplicates=0, stale=0)
    require(all(final_empty is not prior for prior in (empty, mixed, repeated)), "batch_counter_freshness")


def check_failed_batch(book, stock_error, *, interrupted):
    require_counts(book.apply_batch([hold("active", 2, 3)]), applied=1, duplicates=0, stale=0)
    before = deepcopy(book.snapshot())
    fulfilled = {"event_id": "shipment", "reservation": "hold-1", "revision": 3, "action": "fulfill"}
    stale = hold("shipment-stale", 1, 1)
    invalid = {**fulfilled, "event_id": "invalid", "revision": True}
    interruption = FeedInterrupted()

    def failed_feed():
        yield fulfilled
        yield stale
        if interrupted:
            raise interruption
        yield invalid

    failure = "source_iterator_exception" if interrupted else "invalid_row"
    try:
        book.apply_batch(failed_feed())
    except FeedInterrupted as error:
        require(interrupted and error is interruption, failure)
    except stock_error as error:
        require(not interrupted and error.code == "invalid", failure)
    except Exception:
        raise AssertionError(failure) from None
    else:
        raise AssertionError(failure)

    require(book.snapshot() == before, "batch_atomicity")
    label = "retry_after_failure"
    require_counts(book.apply_batch([fulfilled, stale]), applied=1, duplicates=0, stale=1, label=label)
    live = book.snapshot()
    require(live == {
        "stock": [{"warehouse": "east", "sku": "folio", "on_hand": 9, "reserved": 0, "available": 9}],
        "reservations": [{"reservation": "hold-1", "warehouse": "east", "sku": "folio", "quantity": 3,
                          "revision": 3, "status": "fulfilled"}],
        "event_count": 3,
    }, label)
    require_counts(book.apply_batch([reordered(fulfilled), reordered(stale)]),
                   applied=0, duplicates=2, stale=0, label=label)
    require(book.snapshot() == live, label)

    expected = deepcopy(live)
    live["stock"][0]["on_hand"] = 0
    live["reservations"][0]["revision"] = 400
    live["reservations"].clear()
    live["event_count"] = 0
    require(book.snapshot() == expected, "snapshot_detachment")


def main():
    sys.path.insert(0, str(Path.cwd()))
    from stock_reservations import ReservationBook, StockError

    def opening_book():
        return ReservationBook([{"warehouse": "east", "sku": "folio", "on_hand": 12}])

    check_counters(opening_book())
    check_failed_batch(opening_book(), StockError, interrupted=False)
    check_failed_batch(opening_book(), StockError, interrupted=True)


if __name__ == "__main__":
    main()
