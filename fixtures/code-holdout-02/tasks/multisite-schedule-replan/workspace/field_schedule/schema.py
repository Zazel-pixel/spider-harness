"""Common field validators used by both snapshot input formats."""

import re

from .errors import ScheduleError


def identifier(value, label):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Z][A-Z0-9-]{0,23}", value):
        raise ScheduleError("invalid", f"invalid {label}")
    return value


def number(value, lower, upper, label):
    if type(value) is not int or not lower <= value <= upper:
        raise ScheduleError("invalid", f"invalid {label}")
    return value


def csv_number(value, lower, upper, label):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,6}", value):
        raise ScheduleError("invalid", f"invalid {label}")
    return number(int(value), lower, upper, label)


def expect_fields(value, fields, label):
    if not isinstance(value, dict) or set(value) != set(fields):
        raise ScheduleError("invalid", f"unexpected fields in {label}")


def unique_fields(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ScheduleError("invalid", "duplicate JSON key")
        data[key] = value
    return data
