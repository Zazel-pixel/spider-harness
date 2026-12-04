"""Check the operating calendar independently of job selection."""

from ..errors import ScheduleError


def check_calendar(placement, site):
    if placement.start_utc.astimezone(site.zone).date() in site.closed:
        raise ScheduleError("closed", f"{placement.job} is on a closed day at {site.key}")
