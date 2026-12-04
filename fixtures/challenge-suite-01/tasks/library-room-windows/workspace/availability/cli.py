import argparse
import json

from .planner import build_report
from .reader import read_bookings, read_rooms
from .writer import write_windows


def main(argv=None):
    parser = argparse.ArgumentParser(description="Publish room availability.")
    parser.add_argument("bookings")
    parser.add_argument("rooms")
    parser.add_argument("output")
    parser.add_argument("--cutoff", type=int, required=True)
    parser.add_argument("--minimum", type=int, required=True)
    options = parser.parse_args(argv)
    try:
        rows = read_bookings(options.bookings)
        rooms = read_rooms(options.rooms)
        write_windows(options.output, ())
        windows, conflicts = build_report(rows, rooms, options.cutoff, options.minimum)
        write_windows(options.output, windows)
    except (OSError, ValueError, KeyError) as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps({"conflicts": conflicts, "windows": len(windows)}))
    return 0
