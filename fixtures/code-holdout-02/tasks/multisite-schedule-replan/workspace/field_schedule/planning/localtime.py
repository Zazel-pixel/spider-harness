"""Convert a technician's site-local start to an elapsed UTC interval."""

from datetime import timedelta, timezone

from ..model import Placement


def place(event, site):
    local = event.local_start.replace(tzinfo=site.zone)
    start = local.astimezone(timezone.utc)
    end = (local + timedelta(minutes=event.minutes)).astimezone(timezone.utc)
    return Placement(event.job, event.revision, event.site, start, end, event.crew)
