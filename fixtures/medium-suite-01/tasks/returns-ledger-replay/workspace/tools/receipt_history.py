"""Print the source-order intake history for one return identifier."""

import argparse
import json
from pathlib import Path

from returns_ledger.interface.receipt_jsonl import read_receipts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("intake", type=Path)
    parser.add_argument("return_id")
    options = parser.parse_args()
    with options.intake.open(encoding="utf-8") as stream:
        for record in read_receipts(stream):
            if record["return_id"] == options.return_id:
                print(json.dumps(record, sort_keys=True))


if __name__ == "__main__":
    main()
