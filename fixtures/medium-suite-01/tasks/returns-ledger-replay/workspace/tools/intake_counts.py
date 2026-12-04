"""List syntactically valid receipt counts by input status."""

import argparse
from collections import Counter
import json
from pathlib import Path

from returns_ledger.core.validation import receipt
from returns_ledger.interface.receipt_jsonl import read_receipts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("intake", type=Path)
    options = parser.parse_args()
    with options.intake.open(encoding="utf-8") as stream:
        counts = Counter(receipt(row).status for row in read_receipts(stream))
    print(json.dumps(counts, sort_keys=True))


if __name__ == "__main__":
    main()
