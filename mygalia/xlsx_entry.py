"""Narrow spreadsheet commands for the worker sandbox."""

import argparse
import json
from pathlib import Path
import sys

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mygalia.workspace import Workspace
from mygalia.xlsx import apply_cells, apply_rows, fill_cells, read_sheet


_ROWS_INPUT_BYTES = 64 * 1024


def _unique_fields(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("Duplicate JSON field in XLSX row groups")
        fields[key] = value
    return fields


def _row_groups(argument):
    payload = sys.stdin.buffer.read(_ROWS_INPUT_BYTES + 1) if argument == "-" else argument.encode("utf-8")
    if len(payload) > _ROWS_INPUT_BYTES:
        raise ValueError("XLSX row group JSON must be at most 64 KiB")
    try:
        return json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_fields)
    except RecursionError as error:
        raise ValueError("XLSX row group JSON is nested too deeply") from error


def main(argv=None):
    parser = argparse.ArgumentParser(description="Inspect or fill an existing XLSX workbook")
    commands = parser.add_subparsers(dest="action", required=True)
    read = commands.add_parser("read")
    read.add_argument("path")
    read.add_argument("--sheet")
    read.add_argument("--start", type=int, default=1)
    read.add_argument("--cell", help="Read one exact A1 address from the selected sheet")
    fill = commands.add_parser("fill")
    fill.add_argument("path")
    fill.add_argument("sheet")
    fill.add_argument("cells", help='JSON array, e.g. [{"cell":"B2","value":12}]')
    apply = commands.add_parser("apply", help="Update and calculate a batch of cells across worksheets")
    apply.add_argument("path")
    apply.add_argument("cells", help='JSON array, e.g. [{"sheet":"Summary","cell":"B2","formula":"SUM(Data!A1:A3)"}]')
    rows = commands.add_parser("apply-rows", help="Update compact row groups across worksheets")
    rows.add_argument("path")
    rows.add_argument("groups", help='JSON groups: [{"sheet":"Plan","start":"B2","rows":[[5,{"formula":"B2+1"}]]}]. '
                      'Use null to clear a cell, or pass - to read the JSON from stdin.')
    args = parser.parse_args(argv)
    workspace = Workspace(Path.cwd().resolve())
    try:
        if args.action == "read":
            result = read_sheet(workspace, args.path, sheet=args.sheet, start=args.start, cell=args.cell)
        elif args.action == "fill":
            result = fill_cells(workspace, args.path, args.sheet, json.loads(args.cells))
        elif args.action == "apply-rows":
            result = apply_rows(workspace, args.path, _row_groups(args.groups))
        else:
            result = apply_cells(workspace, args.path, json.loads(args.cells))
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(2, f"{error}\n")
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
