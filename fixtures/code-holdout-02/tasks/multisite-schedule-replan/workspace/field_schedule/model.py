"""Records shared by input loading, planning and report generation."""

from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Site:
    key: str
    zone: ZoneInfo
    capacity: int
    closed: frozenset[date]


@dataclass(frozen=True)
class Event:
    job: str
    revision: int
    known_at: datetime
    status: str
    site: str
    local_start: datetime
    fold: int
    minutes: int
    crew: int


@dataclass(frozen=True)
class Placement:
    job: str
    revision: int
    site: str
    start_utc: datetime
    end_utc: datetime
    crew: int
