"""Parse the UTC and local timestamp representations used by the CLI."""

from datetime import date, datetime, timezone
import re

from .errors import ScheduleError


def utc_stamp(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value, re.ASCII):
        raise ScheduleError("invalid", "UTC timestamp must end in Z and include seconds")
    try:
        return datetime.fromisoformat(value.removesuffix("Z")).replace(tzinfo=timezone.utc)
    except ValueError as error:
        raise ScheduleError("invalid", "invalid UTC timestamp") from error


def local_minute(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d", value, re.ASCII):
        raise ScheduleError("invalid", "expected a local timestamp to minute precision")
    try:
        return datetime.fromisoformat(value)
    except ValueError as error:
        raise ScheduleError("invalid", "invalid local timestamp") from error


def local_day(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\d", value, re.ASCII):
        raise ScheduleError("invalid", "expected an ISO closure date")
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise ScheduleError("invalid", "invalid closure date") from error


def format_utc(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
