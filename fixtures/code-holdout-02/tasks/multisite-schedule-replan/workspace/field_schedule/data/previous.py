"""Read the previously published plan used for the change report."""

from ..cutoff import utc_stamp
from ..errors import ScheduleError
from ..model import Placement
from ..reports.plan import FIELDS
from ..schema import csv_number, identifier
from .csvio import records


def load_previous(path):
    previous = {}
    for item in records(path, FIELDS):
        job = identifier(item["job"], "job")
        start, end = utc_stamp(item["start_utc"]), utc_stamp(item["end_utc"])
        if job in previous or end <= start:
            raise ScheduleError("invalid", "invalid previous plan")
        previous[job] = Placement(job, csv_number(item["revision"], 1, 999999, "revision"),
                                  identifier(item["site"], "site"), start, end,
                                  csv_number(item["crew"], 1, 16, "crew"))
    return previous
