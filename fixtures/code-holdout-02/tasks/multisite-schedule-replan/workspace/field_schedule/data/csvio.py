"""Strict, bounded CSV loading for catalogs and prior plans."""

import csv

from ..errors import ScheduleError


def records(path, fields, limit=2000):
    try:
        with path.open(encoding="utf-8", newline="") as stream:
            reader = csv.reader(stream, strict=True)
            if tuple(next(reader, [])) != tuple(fields):
                raise ScheduleError("invalid", f"invalid header for {path.name}")
            for index, row in enumerate(reader):
                if index >= limit or len(row) != len(fields):
                    raise ScheduleError("invalid", f"invalid CSV row in {path.name}")
                yield dict(zip(fields, row, strict=True))
    except (csv.Error, UnicodeError) as error:
        raise ScheduleError("invalid", f"invalid CSV {path.name}") from error
