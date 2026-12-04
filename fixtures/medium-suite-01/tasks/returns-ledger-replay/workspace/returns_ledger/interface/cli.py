"""Replay one or more intake files, then emit the resulting snapshot."""

import argparse
from pathlib import Path
import sys

from ..core.errors import LedgerError
from ..runtime.service import ReturnLedger
from .catalog_csv import read_order_lines
from .output import write_report
from .receipt_jsonl import read_receipts


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--orders", type=Path, required=True)
    parser.add_argument("--events", type=Path, action="append", required=True, help="One batch per file")
    parser.add_argument("--compact", action="store_true")
    options = parser.parse_args(argv)
    try:
        with options.orders.open(encoding="utf-8", newline="") as orders:
            ledger = ReturnLedger(read_order_lines(orders))
        for filename in options.events:
            with filename.open(encoding="utf-8") as events:
                ledger.replay(read_receipts(events))
        write_report(ledger.snapshot(), sys.stdout, compact=options.compact)
    except (OSError, LedgerError, UnicodeError) as error:
        print(f"returns-ledger: {error}", file=sys.stderr)
        return 2
    return 0
