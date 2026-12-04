"""Stable CSV output for scheduling and the next day's input."""

import csv
from io import StringIO

from ..cutoff import format_utc


FIELDS = ("job", "revision", "site", "start_utc", "end_utc", "crew")


def render_plan(placements):
    buffer = StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(FIELDS)
    for row in sorted(placements, key=lambda row: row.job):
        writer.writerow((row.job, row.revision, row.site, format_utc(row.start_utc), format_utc(row.end_utc), row.crew))
    return buffer.getvalue()
