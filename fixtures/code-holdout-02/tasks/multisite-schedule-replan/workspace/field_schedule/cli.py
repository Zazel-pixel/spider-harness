"""Public CLI used by the dispatcher and its shell integration."""

import argparse
from pathlib import Path
import sys

from .cutoff import utc_stamp
from .data.events import load_events
from .data.previous import load_previous
from .data.sites import load_sites
from .errors import ScheduleError
from .planning.service import reconcile
from .reports.delta import render_delta
from .reports.output import publish
from .reports.plan import render_plan


def parser():
    command = argparse.ArgumentParser(prog="field_schedule", description=__doc__)
    for name in ("sites", "events", "previous", "plan", "delta"):
        command.add_argument("--" + name, required=True, type=Path)
    command.add_argument("--as-of", required=True, metavar="UTC")
    return command


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        cutoff = utc_stamp(args.as_of)
        sites = load_sites(args.sites)
        events = tuple(load_events(args.events, sites))
        previous = load_previous(args.previous)
        placements, peaks = reconcile(sites, events, cutoff)
        publish(args.plan, args.delta, render_plan(placements), render_delta(previous, placements, cutoff, peaks),
                inputs=(args.sites, args.events, args.previous))
    except ScheduleError as error:
        print(f"[{error.category}] {error}", file=sys.stderr)
        return 2
    except OSError as error:
        print(f"[io] {error.strerror or 'operation failed'}", file=sys.stderr)
        return 2
    return 0
