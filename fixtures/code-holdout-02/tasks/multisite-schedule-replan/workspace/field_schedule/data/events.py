"""Read normalised job events from a bounded JSON Lines stream."""

import json

from ..cutoff import local_minute, utc_stamp
from ..errors import ScheduleError
from ..model import Event
from ..schema import expect_fields, identifier, number, unique_fields


FIELDS = ("job", "revision", "known_at", "status", "site", "local_start", "fold", "duration_minutes", "crew")


def read_event(item, sites):
    expect_fields(item, FIELDS, "event")
    job = identifier(item["job"], "job")
    site = identifier(item["site"], "site")
    if site not in sites or item["status"] not in ("booked", "cancelled"):
        raise ScheduleError("invalid", f"unknown site or status for {job}")
    return Event(
        job, number(item["revision"], 1, 999999, "revision"), utc_stamp(item["known_at"]),
        item["status"], site, local_minute(item["local_start"]), number(item["fold"], 0, 1, "fold"),
        number(item["duration_minutes"], 1, 480, "duration_minutes"), number(item["crew"], 1, 16, "crew"),
    )


def load_events(path, sites):
    try:
        with path.open(encoding="utf-8") as handle:
            for index, line in enumerate(handle):
                if index >= 2000 or len(line.encode()) > 8192:
                    raise ScheduleError("invalid", "event stream exceeds its limits")
                yield read_event(json.loads(line, object_pairs_hook=unique_fields), sites)
    except (ValueError, UnicodeError) as error:
        raise ScheduleError("invalid", "invalid JSON Lines event stream") from error
