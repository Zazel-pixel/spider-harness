"""Read-only CSV and JSON chronology commands for the worker sandbox."""

import argparse
from pathlib import Path
import sys

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mygalia.records import _dump, parse_query, select_records
from mygalia.workspace import Workspace


def main(argv=None):
    parser = argparse.ArgumentParser(description="Select explicit revisions from a bounded records file")
    commands = parser.add_subparsers(dest="action", required=True)
    select = commands.add_parser("select")
    select.add_argument("file", help="Project-relative CSV file or JSON array of records")
    select.add_argument("query", help='JSON query, e.g. {"group_by":["id"],"rank":[["revision","int"]]}. '
                        "Optional pre filters come before rank. min, offset and limit control evidence and paging.")
    args = parser.parse_args(argv)
    try:
        report = select_records(Workspace(Path.cwd().resolve()), args.file, parse_query(args.query))
    except (OSError, ValueError) as error:
        parser.exit(2, f"{error}\n")
    print(_dump(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
