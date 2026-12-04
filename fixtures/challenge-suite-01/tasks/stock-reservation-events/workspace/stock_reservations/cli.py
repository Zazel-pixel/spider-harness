import argparse
import sys
from pathlib import Path

from .errors import StockError
from .formats.csv_stock import read_stock
from .formats.jsonl import read_events
from .formats.serialization import write_result
from .service import ReservationBook


def main(argv=None):
    parser = argparse.ArgumentParser(description="Replay a stock reservation batch")
    parser.add_argument("opening", type=Path)
    parser.add_argument("events", type=Path)
    args = parser.parse_args(argv)
    try:
        with args.opening.open(encoding="utf-8", newline="") as stock:
            book = ReservationBook(read_stock(stock))
        with args.events.open(encoding="utf-8") as events:
            counts = book.apply_batch(read_events(events))
    except (OSError, StockError) as error:
        print(f"Replay rejected: {error}", file=sys.stderr)
        return 2
    write_result(sys.stdout, counts, book.snapshot())
    return 0
