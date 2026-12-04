"""Read the site capacity, local zone, and planned closure calendar."""

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..cutoff import local_day
from ..errors import ScheduleError
from ..model import Site
from ..schema import csv_number, identifier
from .csvio import records


FIELDS = ("site", "timezone", "capacity", "closed_dates")


def load_sites(path):
    sites = {}
    for item in records(path, FIELDS, limit=128):
        key = identifier(item["site"], "site")
        if key in sites:
            raise ScheduleError("invalid", "duplicate site")
        try:
            zone = ZoneInfo(item["timezone"])
        except (ValueError, ZoneInfoNotFoundError) as error:
            raise ScheduleError("invalid", "unknown site timezone") from error
        days = frozenset(local_day(day) for day in item["closed_dates"].split("|")) if item["closed_dates"] else frozenset()
        sites[key] = Site(key, zone, csv_number(item["capacity"], 1, 16, "capacity"), days)
    if not sites:
        raise ScheduleError("invalid", "empty site catalog")
    return sites
